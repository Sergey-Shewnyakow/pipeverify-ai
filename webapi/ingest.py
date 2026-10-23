"""Bounded CSV ingestion and schema discovery for the local API."""

from __future__ import annotations

import csv
import io
import re
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

from backend.demo import demo_pipeline
from backend.stock_demo import stock_pipeline
from backend.models import Column, Schema, Source
from backend.verification import InputError, MAX_SOURCE_BYTES, MAX_SOURCE_ROWS, read_source


SAFE_FILE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.csv$")
SAFE_COLUMN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_COLUMNS = 100


class UploadError(ValueError):
    pass


def _data_type(values: list[str]) -> str:
    nonempty = [value for value in values if value != ""]
    if nonempty and all(re.fullmatch(r"[+-]?[0-9]+", value) for value in nonempty):
        return "integer"
    if nonempty:
        try:
            numbers = [Decimal(value) for value in nonempty]
            if all(number.is_finite() and number.as_tuple().exponent >= -2
                   for number in numbers):
                return "decimal"
        except InvalidOperation:
            pass
    return "text"


def inspect_csv(filename: str, content: bytes) -> tuple[Source, int]:
    if not SAFE_FILE.fullmatch(filename):
        raise UploadError("CSV filename must contain only letters, digits and underscores")
    if len(content) > MAX_SOURCE_BYTES:
        raise UploadError(f"CSV exceeds {MAX_SOURCE_BYTES} bytes")
    try:
        text = content.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text), strict=True)
        names = reader.fieldnames
        if (not names or len(names) > MAX_COLUMNS or len(names) != len(set(names))
                or any(not SAFE_COLUMN.fullmatch(name or "") for name in names)):
            raise UploadError("CSV needs distinct safe column names (maximum 100)")
        raw_rows = []
        for row in reader:
            if len(raw_rows) >= MAX_SOURCE_ROWS:
                raise UploadError(f"CSV exceeds {MAX_SOURCE_ROWS} rows")
            if None in row or any(value is None for value in row.values()):
                raise UploadError("CSV contains a malformed row")
            raw_rows.append(row)
    except (UnicodeError, csv.Error) as error:
        raise UploadError("CSV must be valid UTF-8 with consistent rows") from error

    canonical = next((source for source in demo_pipeline().sources + stock_pipeline().sources
                      if source.file == filename and
                      [col.name for col in source.input_schema.columns] == names), None)
    if canonical:
        source = canonical
    else:
        columns = [Column(name=name, type=_data_type([row[name] for row in raw_rows]),
                          nullable=any(row[name] == "" for row in raw_rows))
                   for name in names]
        source = Source(id=filename[:-4], file=filename, input_schema=Schema(columns=columns))

    # Reuse the same parser and type rules as VerificationEngine before storing a copy.
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / filename
        path.write_bytes(content)
        try:
            rows = read_source(source, Path(temporary))
        except InputError as error:
            raise UploadError(str(error)) from error
    return source, len(rows)
