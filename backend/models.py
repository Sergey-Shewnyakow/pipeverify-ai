"""Typed intermediate representation; no engine or LLM objects belong here."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


Name = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
DataType = Literal["integer", "text", "decimal", "date", "datetime"]


class Column(StrictModel):
    name: Name
    type: DataType
    nullable: bool = False


class Schema(StrictModel):
    columns: list[Column] = Field(min_length=1)
    grain: list[Name] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_names(self) -> Schema:
        names = [column.name for column in self.columns]
        if len(names) != len(set(names)):
            raise ValueError("duplicate schema column")
        if len(self.grain) != len(set(self.grain)) or not set(self.grain) <= set(names):
            raise ValueError("grain must contain distinct existing columns")
        if any(self.by_name()[name].nullable for name in self.grain):
            raise ValueError("grain columns must be non-null")
        return self

    def by_name(self) -> dict[str, Column]:
        return {column.name: column for column in self.columns}


class Source(StrictModel):
    id: Name
    kind: Literal["csv", "table"] = "csv"
    file: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*\.csv$")] | None = None
    connection_id: Name | None = None
    namespace: Name | None = None
    table: Name | None = None
    input_schema: Schema

    @model_validator(mode="after")
    def valid_location(self) -> Source:
        if self.kind == "csv":
            if self.file is None or any(value is not None for value in
                                         (self.connection_id, self.namespace, self.table)):
                raise ValueError("CSV source requires only file location")
        elif self.file is not None or any(value is None for value in
                                           (self.connection_id, self.namespace, self.table)):
            raise ValueError("table source requires connection_id, namespace and table")
        return self


class Requirement(StrictModel):
    id: Name
    text: str = Field(min_length=1)


class Dependency(StrictModel):
    upstream: Name
    downstream: Name
    position: int = Field(ge=0)


class Target(StrictModel):
    id: Name
    operation_id: Name
    output_schema: Schema


class OperationBase(StrictModel):
    id: Name
    inputs: list[Name] = Field(min_length=1, max_length=1)
    output_schema: Schema
    requirement_ids: list[Name] = Field(default_factory=list)


class Read(OperationBase):
    kind: Literal["read"] = "read"


class Select(OperationBase):
    kind: Literal["select"] = "select"
    columns: list[Name] = Field(min_length=1)


class Projection(StrictModel):
    column: Name
    alias: Name


class Project(OperationBase):
    kind: Literal["project"] = "project"
    columns: list[Projection] = Field(min_length=1, max_length=100)


class Distinct(OperationBase):
    kind: Literal["distinct"] = "distinct"


class Filter(OperationBase):
    kind: Literal["filter"] = "filter"
    column: Name
    equals: str | int


class ResultThreshold(StrictModel):
    operator: Literal["gt", "gte", "lt", "lte"]
    value: Decimal = Field(allow_inf_nan=False, max_digits=38, decimal_places=10)

    @property
    def canonical_value(self) -> str:
        value = format(self.value, "f")
        return (value.rstrip("0").rstrip(".") if "." in value else value) if self.value else "0"


class Compare(OperationBase):
    """Numeric comparison, with no executable expression supplied by the caller."""
    kind: Literal["compare"] = "compare"
    column: Name
    operator: Literal["eq", "gt", "gte", "lt", "lte"]
    value: Decimal = Field(allow_inf_nan=False, max_digits=38, decimal_places=10)


class Join(OperationBase):
    kind: Literal["join"] = "join"
    inputs: list[Name] = Field(min_length=2, max_length=2)
    how: Literal["inner", "left"]
    left_on: Name
    right_on: Name


class Derive(OperationBase):
    kind: Literal["calculate"] = "calculate"
    name: Name
    multiply: tuple[Name, Name] | None = None
    subtract: tuple[Name, Name] | None = None
    null_as_zero: bool = False

    @model_validator(mode="after")
    def one_expression(self) -> Derive:
        if (self.multiply is None) == (self.subtract is None):
            raise ValueError("calculate requires exactly one typed expression")
        if self.null_as_zero and self.subtract is None:
            raise ValueError("null_as_zero only applies to subtraction")
        return self


class Aggregate(StrictModel):
    function: Literal["sum", "count", "avg"]
    column: Name | None = None
    alias: Name

    @model_validator(mode="after")
    def require_column(self) -> Aggregate:
        if self.function != "count" and self.column is None:
            raise ValueError("SUM and AVG require a column")
        return self


class Group(OperationBase):
    kind: Literal["aggregate"] = "aggregate"
    by: list[Name]
    aggregates: list[Aggregate] = Field(min_length=1)


class Cast(OperationBase):
    kind: Literal["cast"] = "cast"
    column: Name
    name: Name
    to_type: DataType
    on_error: Literal["reject", "null"] = "reject"


Operation = Annotated[Read | Select | Project | Distinct | Filter | Compare | Join | Derive | Group | Cast,
                      Field(discriminator="kind")]


class ReviewedApproval(StrictModel):
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    scope_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ContractProvenance(StrictModel):
    origin: Literal["user", "dataset", "analyst", "llm"]
    evidence: str = Field(min_length=1)
    status: Literal["proposed", "confirmed", "rejected"]
    confirmed_by: Literal["user", "dataset", "analyst"] | None = None

    approval: ReviewedApproval | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def llm_confirmation(self) -> ContractProvenance:
        if self.approval and self.confirmed_by != "user":
            raise ValueError("a reviewed approval requires user confirmation")
        if self.origin == "llm" and self.status == "confirmed" and self.confirmed_by is None:
            raise ValueError("LLM proposal needs independent confirmation")
        if self.status != "confirmed" and self.confirmed_by is not None:
            raise ValueError("only confirmed rules can have confirmed_by")
        return self

    @property
    def confirmed(self) -> bool:
        return self.status == "confirmed"


class Precondition(StrictModel):
    kind: Literal["always", "non_empty"]
    node_id: Name | None = None

    @model_validator(mode="after")
    def valid_node(self) -> Precondition:
        if (self.kind == "non_empty") != (self.node_id is not None):
            raise ValueError("non_empty needs a node; always has none")
        return self


class RevenueRelation(StrictModel):
    """Declared bindings for the two built-in revenue checks."""

    orders_source: Name
    items_source: Name
    order_key: Name
    customer_column: Name
    status_column: Name
    paid_status: str
    cancelled_status: str
    quantity_column: Name
    unit_price_column: Name
    result_customer_column: Name
    result_revenue_column: Name
    item_label_column: Name
    line_amount_column: Name
    probe_label: str
    probe_quantity: int = Field(gt=0)
    probe_unit_price: Decimal = Field(ge=0)


class CustomerMetricRelation(RevenueRelation):
    """A customer metric; averages use per-order sums, never per-item averages."""
    metric: Literal["revenue", "order_count", "average_order"]
    order_amount_column: Name = "order_total"
    threshold: ResultThreshold | None = None


class StockRelation(StrictModel):
    """Bindings for independent stock balances and movement probes."""

    products_source: Name
    movements_source: Name
    product_key: Name
    movement_key: Name
    type_column: Name
    receipt_value: str = Field(min_length=1)
    shipment_value: str = Field(min_length=1)
    quantity_column: Name
    receipt_total_column: Name
    shipment_total_column: Name
    result_product_column: Name
    result_balance_column: Name
    probe_quantity: int = Field(gt=0)

    @model_validator(mode="after")
    def distinct_types(self) -> StockRelation:
        if self.receipt_value == self.shipment_value:
            raise ValueError("receipt and shipment values must differ")
        return self


class QueryRef(StrictModel):
    """A qualified source column, or a previously declared calculated/aggregate alias."""
    source: Name | None = None
    column: Name


class QueryJoin(StrictModel):
    source: Name
    how: Literal["inner", "left"]
    left: QueryRef
    right_column: Name


class QueryPredicate(StrictModel):
    column: QueryRef
    operator: Literal["eq", "gt", "gte", "lt", "lte"]
    value: str | int | Annotated[Decimal, Field(allow_inf_nan=False, max_digits=38, decimal_places=10)]

    @model_validator(mode="before")
    @classmethod
    def reject_boolean(cls, value):
        if isinstance(value, dict) and isinstance(value.get("value"), bool):
            raise ValueError("a query literal cannot be boolean")
        return value


class QueryCalculation(StrictModel):
    alias: Name
    operator: Literal["multiply", "subtract"]
    left: QueryRef
    right: QueryRef
    null_as_zero: bool = False


class QueryAggregate(StrictModel):
    function: Literal["sum", "count", "avg"]
    column: QueryRef | None = None
    alias: Name


class QueryOutput(StrictModel):
    column: QueryRef
    alias: Name


class QueryRelation(StrictModel):
    """Confirmed desired result, independent of the architect's execution DAG."""
    source: Name
    joins: list[QueryJoin] = Field(default_factory=list, max_length=4)
    calculations: list[QueryCalculation] = Field(default_factory=list, max_length=16)
    filters: list[QueryPredicate] = Field(default_factory=list, max_length=30)
    group_by: list[QueryRef] = Field(default_factory=list, max_length=16)
    aggregates: list[QueryAggregate] = Field(default_factory=list, max_length=16)
    having: list[QueryPredicate] = Field(default_factory=list, max_length=16)
    columns: list[QueryOutput] = Field(min_length=1, max_length=32)
    distinct: bool


class ContractBase(StrictModel):
    id: Name
    target: Name
    related_nodes: list[Name] = Field(default_factory=list)
    requirement_ids: list[Name] = Field(min_length=1)
    provenance: ContractProvenance
    preconditions: list[Precondition] = Field(default_factory=lambda: [Precondition(kind="always")])
    tolerance: Decimal = Field(default=Decimal("0"), ge=0)


class LocalContract(ContractBase):
    scope: Literal["local"] = "local"
    rule: Literal["unique", "non_null", "allowed_values", "row_count"]
    column: Name | None = None
    values: list[str] = Field(default_factory=list)
    min_rows: int | None = Field(default=None, ge=0)
    max_rows: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def valid_parameters(self) -> LocalContract:
        if self.rule == "allowed_values" and not self.values:
            raise ValueError("allowed_values requires values")
        if self.rule != "allowed_values" and self.values:
            raise ValueError("values only apply to allowed_values")
        if self.rule == "row_count":
            if self.column is not None or (self.min_rows is None and self.max_rows is None):
                raise ValueError("row_count needs a bound and no column")
            if (self.min_rows is not None and self.max_rows is not None
                    and self.min_rows > self.max_rows):
                raise ValueError("row_count lower bound exceeds upper bound")
        elif self.column is None or self.min_rows is not None or self.max_rows is not None:
            raise ValueError("column rule needs a column and no row bounds")
        if self.tolerance != 0:
            raise ValueError("local contract tolerance must be zero")
        return self


class CrossStageContract(ContractBase):
    scope: Literal["cross_stage", "metamorphic"]
    rule: Literal["paid_revenue", "cancelled_order_invariance", "stock_balance",
                  "receipt_increase", "shipment_decrease", "customer_metric", "query_result"]
    relation: CustomerMetricRelation | RevenueRelation | StockRelation | QueryRelation

    @model_validator(mode="after")
    def compatible_rule(self) -> CrossStageContract:
        if (self.scope, self.rule) not in {
            ("cross_stage", "paid_revenue"),
            ("metamorphic", "cancelled_order_invariance"),
            ("cross_stage", "stock_balance"),
            ("cross_stage", "customer_metric"),
            ("cross_stage", "query_result"),
            ("metamorphic", "receipt_increase"),
            ("metamorphic", "shipment_decrease"),
        }:
            raise ValueError("contract rule and scope are incompatible")
        stock_rule = self.rule in {"stock_balance", "receipt_increase", "shipment_decrease"}
        if stock_rule != isinstance(self.relation, StockRelation):
            raise ValueError("contract rule and relation type are incompatible")
        if (self.rule == "customer_metric") != isinstance(self.relation, CustomerMetricRelation):
            raise ValueError("customer metric needs its own typed relation")
        if (self.rule == "query_result") != isinstance(self.relation, QueryRelation):
            raise ValueError("query result needs its own typed relation")
        return self


Contract = Annotated[LocalContract | CrossStageContract, Field(discriminator="scope")]


class PipelineSpec(StrictModel):
    format_version: Literal["1.0"]
    id: Name
    sources: list[Source] = Field(min_length=1)
    operations: list[Operation] = Field(min_length=1)
    dependencies: list[Dependency] = Field(default_factory=list)
    target: Target
    requirements: list[Requirement] = Field(min_length=1)
    contracts: list[Contract] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_references(self) -> PipelineSpec:
        from .spec_validation import validate_pipeline_spec

        validate_pipeline_spec(self)
        return self

    @property
    def result(self) -> str:
        return self.target.operation_id

    @property
    def output_schema(self) -> Schema:
        return self.target.output_schema

    def to_json(self, *, indent: int | None = 2) -> str:
        return self.model_dump_json(indent=indent)

    @classmethod
    def from_json(cls, value: str | bytes) -> PipelineSpec:
        return cls.model_validate_json(value)


# Existing engine imports retain one source of truth for each domain entity.
ColumnSpec = Column
DataSchema = Schema
DataSource = Source
Calculate = Derive
AggregateOperation = Group
Pipeline = PipelineSpec
