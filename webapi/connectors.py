"""Vendor adapters behind one small, typed source and sink interface.

These adapters belong to the web boundary. The formal IR, compiler and verifier
receive plain Python rows and never import a database driver.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


class ConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["postgresql", "clickhouse"]
    name: str = Field(min_length=2, max_length=80)
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65535)
    database: str = Field(min_length=1, max_length=63)
    username: str = Field(min_length=1, max_length=128)
    password: SecretStr
    secure: bool = False
    sslmode: Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"] = "prefer"

    @field_validator("host", "database", "username", "name")
    @classmethod
    def trim_values(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("value cannot be blank")
        if "\x00" in cleaned:
            raise ValueError("NUL is not allowed")
        return cleaned


class ConnectionPublic(BaseModel):
    id: str
    project_id: str
    kind: str
    name: str
    host: str
    port: int
    database: str
    username: str
    secure: bool
    has_password: bool = True
    created_at: str


class TableColumn(BaseModel):
    name: str
    type: Literal["integer", "decimal", "text", "date", "datetime"]
    nullable: bool


class TableInfo(BaseModel):
    namespace: str
    table: str
    columns: list[TableColumn]


class DatabaseConnector(Protocol):
    def test_connection(self) -> None: ...
    def list_tables(self, namespace: str = "public") -> list[str]: ...
    def describe_table(self, namespace: str, table: str) -> TableInfo: ...
    def preview(self, namespace: str, table: str, limit: int = 20) -> list[dict[str, Any]]: ...


def _identifier(value: str) -> str:
    if not IDENTIFIER.fullmatch(value):
        raise ValueError("table and schema names must be simple SQL identifiers")
    return value


def _to_ir_type(type_name: str) -> str:
    value = type_name.lower()
    if value in {"smallint", "integer", "bigint", "int2", "int4", "int8",
                 "int16", "int32", "int64", "uint8", "uint16", "uint32",
                 "uint64", "uint128", "uint256", "serial", "bigserial"}:
        return "integer"
    if value in {"numeric", "decimal"} or value.startswith("decimal("):
        return "decimal"
    if value in {"date", "date32"}:
        return "date"
    if value.startswith("timestamp") or value in {"datetime", "datetime64"}:
        return "datetime"
    if value in {"text", "character varying", "character", "varchar", "char", "string", "uuid", "name"}:
        return "text"
    raise ValueError(f"unsupported database column type: {type_name}")


def _normalize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, datetime) and value.tzinfo:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    if isinstance(value, (date, datetime, str, int)) or value is None:
        return value
    raise ValueError(f"unsupported database value type: {type(value).__name__}")


def _aes() -> AESGCM:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = os.getenv("PIPEVERIFY_ENCRYPTION_KEY") or os.getenv("APP_ENCRYPTION_KEY")
    if not raw:
        raise ValueError("PIPEVERIFY_ENCRYPTION_KEY must be set before saving database credentials")
    key = hashlib.sha256(raw.encode("utf-8")).digest()
    return AESGCM(key)


def encrypt_config(config: dict[str, Any], connection_id: str) -> str:
    nonce = os.urandom(12)
    data = json.dumps(config, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encrypted = _aes().encrypt(nonce, data, connection_id.encode())
    return base64.urlsafe_b64encode(nonce + encrypted).decode("ascii")


def decrypt_config(value: str, connection_id: str) -> dict[str, Any]:
    raw = base64.urlsafe_b64decode(value.encode("ascii"))
    data = _aes().decrypt(raw[:12], raw[12:], connection_id.encode())
    return json.loads(data)


def public_connection(row: dict[str, Any]) -> ConnectionPublic:
    config = json.loads(row["public_json"])
    config.pop("kind", None); config.pop("name", None); config.pop("sslmode", None)
    has_password = config.pop("has_password", True)
    return ConnectionPublic(id=row["id"], project_id=row["project_id"],
                            kind=row["kind"], name=row["name"], created_at=row["created_at"],
                            has_password=has_password, **config)


def make_connector(kind: str, config: dict[str, Any]) -> DatabaseConnector:
    if kind == "postgresql":
        return PostgreSQLConnector(config)
    if kind == "clickhouse":
        return ClickHouseConnector(config)
    raise ValueError("unsupported database connector")


class PostgreSQLConnector:
    def __init__(self, config: dict[str, Any]):
        self.config = config

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(
            host=self.config["host"], port=self.config["port"], dbname=self.config["database"],
            user=self.config["username"], password=self.config["password"],
            sslmode=self.config.get("sslmode", "prefer"), connect_timeout=5,
            options="-c default_transaction_read_only=on", row_factory=dict_row,
        )

    def test_connection(self) -> None:
        with self._connect() as con:
            con.execute("SELECT 1").fetchone()

    def list_tables(self, namespace: str = "public") -> list[str]:
        _identifier(namespace)
        with self._connect() as con:
            rows = con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema=%s AND table_type='BASE TABLE' ORDER BY table_name",
                (namespace,),
            ).fetchall()
        return [row["table_name"] for row in rows]

    def describe_table(self, namespace: str, table: str) -> TableInfo:
        _identifier(namespace); _identifier(table)
        with self._connect() as con:
            rows = con.execute(
                "SELECT column_name, data_type, udt_name, is_nullable "
                "FROM information_schema.columns WHERE table_schema=%s AND table_name=%s "
                "ORDER BY ordinal_position", (namespace, table),
            ).fetchall()
        if not rows:
            raise ValueError("table not found or not visible to the read-only user")
        columns = [TableColumn(name=row["column_name"],
                               type=_to_ir_type(row["udt_name"] if row["udt_name"] in {"int2", "int4", "int8"} else row["data_type"]),
                               nullable=row["is_nullable"] == "YES") for row in rows]
        return TableInfo(namespace=namespace, table=table, columns=columns)

    def _select(self, namespace: str, table: str, limit: int) -> list[dict[str, Any]]:
        _identifier(namespace); _identifier(table)
        if not 1 <= limit <= 10_001:
            raise ValueError("row limit must be between 1 and 10001")
        from psycopg import sql
        with self._connect() as con:
            query = sql.SQL("SELECT * FROM {}.{} LIMIT %s").format(
                sql.Identifier(namespace), sql.Identifier(table))
            rows = con.execute(query, (limit,)).fetchall()
        return [{key: _normalize_value(value) for key, value in row.items()} for row in rows]

    def preview(self, namespace: str, table: str, limit: int = 20) -> list[dict[str, Any]]:
        return self._select(namespace, table, min(max(limit, 1), 100))

    def read_table(self, namespace: str, table: str) -> list[dict[str, Any]]:
        rows = self._select(namespace, table, 10_001)
        if len(rows) > 10_000:
            raise ValueError("source row limit exceeded (10000)")
        return rows


class ClickHouseConnector:
    def __init__(self, config: dict[str, Any]):
        self.config = config

    def _client(self):
        import clickhouse_connect
        return clickhouse_connect.get_client(
            host=self.config["host"], port=self.config["port"],
            username=self.config["username"], password=self.config["password"],
            database=self.config["database"], secure=self.config.get("secure", False),
            connect_timeout=5, send_receive_timeout=15,
        )

    def test_connection(self) -> None:
        client = self._client()
        try:
            client.query("SELECT 1")
        finally:
            client.close()

    def list_tables(self, namespace: str = "") -> list[str]:
        database = _identifier(namespace or self.config["database"])
        client = self._client()
        try:
            result = client.query("SELECT name FROM system.tables WHERE database = {db:String} ORDER BY name",
                                 parameters={"db": database})
            return [row[0] for row in result.result_rows]
        finally:
            client.close()

    def describe_table(self, namespace: str, table: str) -> TableInfo:
        db, name = _identifier(namespace or self.config["database"]), _identifier(table)
        client = self._client()
        try:
            result = client.query(f"DESCRIBE TABLE `{db}`.`{name}`")
            columns = []
            for row in result.result_rows:
                ch_type = row[1]
                nullable = ch_type.startswith("Nullable(")
                while ch_type.startswith("Nullable("):
                    ch_type = ch_type[len("Nullable("):-1]
                columns.append(TableColumn(name=row[0], type=_to_ir_type(ch_type.split("(")[0]),
                                           nullable=nullable))
            return TableInfo(namespace=db, table=name, columns=columns)
        finally:
            client.close()

    def preview(self, namespace: str, table: str, limit: int = 20) -> list[dict[str, Any]]:
        db, name = _identifier(namespace or self.config["database"]), _identifier(table)
        limit = min(max(limit, 1), 100)
        client = self._client()
        try:
            engine = client.query("SELECT engine FROM system.tables WHERE database={db:String} AND name={table:String}",
                                  parameters={"db": db, "table": name}).result_rows
            final = " FINAL" if engine and engine[0][0].startswith("ReplacingMergeTree") else ""
            result = client.query(f"SELECT * FROM `{db}`.`{name}`{final} LIMIT {{n:UInt16}}",
                                  parameters={"n": limit})
            return [dict(zip(result.column_names, row)) for row in result.result_rows]
        finally:
            client.close()

    def write_revenue(self, project_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """Publish a new generation; reads expose only the newest logical snapshot."""
        pipeline_id = _identifier(project_id)
        db = _identifier(self.config["database"])
        table = f"`{db}`.`customer_revenue`"
        client = self._client()
        try:
            client.command(f"CREATE TABLE IF NOT EXISTS {table} ("
                           "pipeline_id String, customer_id Int64, revenue Decimal(38, 10), "
                           "generation UInt64) ENGINE=ReplacingMergeTree(generation) "
                           "ORDER BY (pipeline_id, customer_id)")
            current = client.query(f"SELECT ifNull(max(generation), 0) FROM {table} "
                                   "WHERE pipeline_id = {pid:String}",
                                   parameters={"pid": pipeline_id}).result_rows[0][0]
            generation = int(current) + 1
            if rows:
                client.insert("customer_revenue",
                              [[pipeline_id, int(row["customer_id"]), Decimal(row["revenue"]), generation]
                               for row in rows],
                              column_names=["pipeline_id", "customer_id", "revenue", "generation"])
            readback = client.query(
                f"SELECT customer_id, revenue FROM {table} FINAL "
                "WHERE pipeline_id = {pid:String} AND generation = {generation:UInt64} "
                "ORDER BY customer_id", parameters={"pid": pipeline_id, "generation": generation},
            ).result_rows
            saved = [{"customer_id": int(row[0]), "revenue": Decimal(row[1])} for row in readback]
            expected = sorted([{"customer_id": int(row["customer_id"]),
                                "revenue": Decimal(row["revenue"])} for row in rows],
                              key=lambda row: row["customer_id"])
            actual = sorted(saved, key=lambda row: row["customer_id"])
            total_expected = sum((row["revenue"] for row in expected), Decimal("0"))
            total_actual = sum((row["revenue"] for row in actual), Decimal("0"))
            if len(actual) != len(expected) or actual != expected or total_actual != total_expected:
                raise RuntimeError("ClickHouse read-back validation failed")
            return {"table": "customer_revenue", "generation": generation,
                    "written_rows": len(rows), "read_rows": len(actual),
                    "expected_total": str(total_expected), "observed_total": str(total_actual),
                    "rows": actual}
        finally:
            client.close()
