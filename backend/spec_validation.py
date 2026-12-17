"""Graph, type, NULL and grain rules for PipelineSpec v1.0."""

from __future__ import annotations

from .models import (
    Cast,
    Column,
    Compare,
    CustomerMetricRelation,
    CrossStageContract,
    Dependency,
    Derive,
    Filter,
    Group,
    Join,
    LocalContract,
    PipelineSpec,
    Read,
    Schema,
    Select,
    Project, Distinct, QueryRelation,
    StockRelation,
)


class SpecValidationError(ValueError):
    """A semantic IR error with a node and field for agent diagnostics."""

    def __init__(self, message: str, *, node_id: str | None = None, field: str = ""):
        super().__init__(message)
        self.node_id = node_id
        self.field = field


def _column(schema: Schema, name: str, context: str, field: str = "") -> Column:
    try:
        return schema.by_name()[name]
    except KeyError as error:
        raise SpecValidationError(f"{context}: unknown column {name}", node_id=context, field=field) from error


def topological_operations(spec: PipelineSpec) -> list:
    """Return an order independent of the JSON array order; reject directed cycles."""
    operations = {operation.id: operation for operation in spec.operations}
    state: dict[str, int] = {}
    ordered = []

    def visit(op_id: str) -> None:
        if state.get(op_id) == 1:
            raise SpecValidationError(f"cycle detected at {op_id}", node_id=op_id, field="inputs")
        if state.get(op_id) == 2:
            return
        state[op_id] = 1
        operation = operations[op_id]
        for upstream in operation.inputs:
            if upstream in operations:
                visit(upstream)
        state[op_id] = 2
        ordered.append(operation)

    for operation in spec.operations:
        visit(operation.id)
    return ordered


def _infer(operation, inputs: list[Schema]) -> Schema:
    context = operation.id
    source = inputs[0]
    if isinstance(operation, Read):
        return source
    if isinstance(operation, Select):
        if len(set(operation.columns)) != len(operation.columns):
            raise ValueError(f"{context}: duplicate selected column")
        columns = [_column(source, name, context) for name in operation.columns]
        grain = source.grain if set(source.grain) <= set(operation.columns) else []
        return Schema(columns=columns, grain=grain)
    if isinstance(operation, Project):
        if len({item.alias for item in operation.columns}) != len(operation.columns):
            raise ValueError(f"{context}: duplicate projection alias")
        columns = [_column(source, item.column, context).model_copy(update={"name": item.alias})
                   for item in operation.columns]
        names = {item.column: item.alias for item in operation.columns}
        grain = [names[name] for name in source.grain] if set(source.grain) <= names.keys() else []
        return Schema(columns=columns, grain=grain)
    if isinstance(operation, Distinct):
        grain = [column.name for column in source.columns] if all(not c.nullable for c in source.columns) else []
        return Schema(columns=source.columns, grain=grain)
    if isinstance(operation, Filter):
        field = _column(source, operation.column, context)
        if field.type in {"text", "date", "datetime"} and not isinstance(operation.equals, str):
            raise ValueError(f"{context}: filter type mismatch")
        if field.type == "integer" and (not isinstance(operation.equals, int)
                                        or isinstance(operation.equals, bool)):
            raise ValueError(f"{context}: filter type mismatch")
        if field.type == "decimal":
            raise ValueError(f"{context}: decimal equality filter is unsupported in v1.0")
        columns = [field.model_copy(update={"nullable": False})
                   if field.name == operation.column else field for field in source.columns]
        return Schema(columns=columns, grain=source.grain)
    if isinstance(operation, Compare):
        field = _column(source, operation.column, context)
        if field.type not in {"integer", "decimal"}:
            raise ValueError(f"{context}: comparison requires a numeric column")
        columns = [column.model_copy(update={"nullable": False})
                   if column.name == operation.column else column for column in source.columns]
        return Schema(columns=columns, grain=source.grain)
    if isinstance(operation, Join):
        right = inputs[1]
        left_key = _column(source, operation.left_on, context, "left_on")
        right_key = _column(right, operation.right_on, context, "right_on")
        if left_key.type != right_key.type:
            raise SpecValidationError(f"{context}: join key type mismatch", node_id=context, field="right_on")
        left_columns = [column.model_copy(update={"nullable": False})
                        if operation.how == "inner" and column.name == operation.left_on
                        else column for column in source.columns]
        extras = [column for column in right.columns if column.name not in source.by_name()]
        if operation.how == "left":
            extras = [column.model_copy(update={"nullable": True}) for column in extras]
        grain = source.grain if right.grain == [operation.right_on] else []
        return Schema(columns=left_columns + extras, grain=grain)
    if isinstance(operation, Derive):
        if operation.name in source.by_name():
            raise ValueError(f"{context}: calculated column already exists")
        operands = operation.multiply or operation.subtract
        assert operands is not None
        left = _column(source, operands[0], context)
        right = _column(source, operands[1], context)
        if left.type not in {"integer", "decimal"} or right.type not in {"integer", "decimal"}:
            raise ValueError(f"{context}: calculation requires numeric columns")
        result_type = "decimal" if "decimal" in (left.type, right.type) else "integer"
        new = Column(name=operation.name, type=result_type,
                     nullable=(left.nullable or right.nullable) and not operation.null_as_zero)
        return Schema(columns=source.columns + [new], grain=source.grain)
    if isinstance(operation, Group):
        if len(set(operation.by)) != len(operation.by):
            raise ValueError(f"{context}: duplicate group key")
        keys = [_column(source, name, context) for name in operation.by]
        if any(key.nullable for key in keys):
            raise ValueError(f"{context}: group keys must be non-null")
        columns = list(keys)
        for aggregate in operation.aggregates:
            if aggregate.alias in {column.name for column in columns}:
                raise ValueError(f"{context}: duplicate aggregate alias")
            if aggregate.function == "count":
                if aggregate.column is not None:
                    _column(source, aggregate.column, context)
                columns.append(Column(name=aggregate.alias, type="integer"))
            else:
                field = _column(source, aggregate.column or "", context)
                if field.type not in {"integer", "decimal"}:
                    raise ValueError(f"{context}: numeric aggregate requires numeric column")
                result_type = "decimal" if aggregate.function == "avg" else field.type
                columns.append(Column(name=aggregate.alias, type=result_type,
                                      nullable=field.nullable or not operation.by))
        return Schema(columns=columns, grain=operation.by)
    if isinstance(operation, Cast):
        field = _column(source, operation.column, context)
        if operation.name in source.by_name():
            raise ValueError(f"{context}: cast output column already exists")
        allowed = {
            "integer": {"decimal", "text"},
            "decimal": {"text", "integer"},
            "text": {"integer", "decimal"},
            "date": {"text"},
            "datetime": {"text"},
        }
        if operation.to_type not in allowed[field.type]:
            raise ValueError(f"{context}: unsupported cast {field.type} to {operation.to_type}")
        if operation.on_error == "null" and field.type != "text":
            raise ValueError(f"{context}: on_error=null only applies to text casts")
        new = Column(name=operation.name, type=operation.to_type,
                     nullable=field.nullable or operation.on_error == "null")
        return Schema(columns=source.columns + [new], grain=source.grain)
    raise ValueError(f"{context}: unknown operation")


def recompute_operation_schemas(spec: PipelineSpec) -> list:
    """Infer schemas after an allowlisted IR edit; final validation remains mandatory."""
    schemas = {source.id: source.input_schema for source in spec.sources}
    updated = {}
    for operation in validate_operation_graph(spec):
        inferred = _infer(operation, [schemas[node_id] for node_id in operation.inputs])
        updated[operation.id] = operation.model_copy(update={"output_schema": inferred})
        schemas[operation.id] = inferred
    return [updated[operation.id] for operation in spec.operations]


def _ancestors(node_id: str, operations: dict, source_ids: set[str]) -> set[str]:
    if node_id in source_ids:
        return {node_id}
    found = {node_id}
    for upstream in operations[node_id].inputs:
        found |= _ancestors(upstream, operations, source_ids)
    return found


def _validate_contract(contract, spec: PipelineSpec, schemas: dict[str, Schema],
                       ancestors: set[str], source_ids: set[str]) -> None:
    if contract.target not in schemas:
        raise ValueError(f"{contract.id}: unknown contract target")
    if not contract.related_nodes or not set(contract.related_nodes) <= ancestors:
        raise ValueError(f"{contract.id}: related_nodes must belong to target subgraph")
    if len(contract.related_nodes) != len(set(contract.related_nodes)):
        raise ValueError(f"{contract.id}: duplicate related node")
    for condition in contract.preconditions:
        if condition.node_id is not None and condition.node_id not in ancestors:
            raise ValueError(f"{contract.id}: precondition node outside target subgraph")
        if condition.node_id is not None and condition.node_id not in source_ids | {contract.target}:
            raise ValueError(f"{contract.id}: v1.0 preconditions support sources or target only")
    if isinstance(contract, LocalContract):
        if contract.rule == "row_count":
            return
        assert contract.column is not None
        field = _column(schemas[contract.target], contract.column, contract.id)
        if contract.rule == "unique" and field.nullable:
            raise ValueError(f"{contract.id}: unique column must be non-null")
        if contract.rule == "allowed_values":
            if field.type != "text" or len(contract.values) != len(set(contract.values)):
                raise ValueError(f"{contract.id}: allowed_values needs distinct text values")
        return
    if not isinstance(contract, CrossStageContract) or contract.target != spec.result:
        raise ValueError(f"{contract.id}: cross-stage target must be pipeline target")
    relation = contract.relation
    if isinstance(relation, QueryRelation):
        from .query_semantics import validate_query
        expected = validate_query(relation, spec.sources)
        used_sources = {relation.source} | {join.source for join in relation.joins}
        if not used_sources <= set(contract.related_nodes):
            raise ValueError(f"{contract.id}: query sources missing from related_nodes")
        if contract.tolerance != 0 or schemas[contract.target].columns != expected.columns:
            raise ValueError(f"{contract.id}: query result columns or tolerance differ from confirmed contract")
        return
    if isinstance(relation, CustomerMetricRelation):
        required_sources = {relation.orders_source}
        if relation.metric != "order_count":
            required_sources.add(relation.items_source)
        if not required_sources <= source_ids or not required_sources <= set(contract.related_nodes):
            raise ValueError(f"{contract.id}: metric sources missing")
        orders = schemas[relation.orders_source]
        result = schemas[contract.target]
        expected = [(orders, relation.order_key, "integer"),
                    (orders, relation.customer_column, "integer"),
                    (orders, relation.status_column, "text"),
                    (result, relation.result_customer_column, "integer"),
                    (result, relation.result_revenue_column,
                     "integer" if relation.metric == "order_count" else "decimal")]
        if relation.metric != "order_count":
            items = schemas[relation.items_source]
            expected += [(items, relation.order_key, "integer"),
                         (items, relation.quantity_column, "integer"),
                         (items, relation.unit_price_column, "decimal")]
        for schema, name, data_type in expected:
            field = _column(schema, name, contract.id)
            if field.type != data_type or field.nullable:
                raise ValueError(f"{contract.id}: metric binding {name} needs non-null {data_type}")
        if (orders.grain != [relation.order_key]
                or result.grain != [relation.result_customer_column]
                or relation.paid_status == relation.cancelled_status):
            raise ValueError(f"{contract.id}: invalid metric grain or statuses")
        if (len(result.columns) != 2 or relation.result_customer_column == relation.result_revenue_column
                or set(result.by_name()) != {relation.result_customer_column, relation.result_revenue_column}):
            raise ValueError(f"{contract.id}: metric result needs exactly customer and value")
        return
    if isinstance(relation, StockRelation):
        if {relation.products_source, relation.movements_source, contract.target} - set(contract.related_nodes):
            raise ValueError(f"{contract.id}: relation nodes missing from related_nodes")
        if relation.products_source not in source_ids or relation.movements_source not in source_ids:
            raise ValueError(f"{contract.id}: stock relation source not found")
        products = schemas[relation.products_source]
        movements = schemas[relation.movements_source]
        result = schemas[contract.target]
        expected = [
            (products, relation.product_key, "integer"),
            (movements, relation.product_key, "integer"),
            (movements, relation.movement_key, "integer"),
            (movements, relation.type_column, "text"),
            (movements, relation.quantity_column, "integer"),
            (result, relation.result_product_column, "integer"),
            (result, relation.result_balance_column, "integer"),
        ]
        for schema, name, data_type in expected:
            if _column(schema, name, contract.id).type != data_type:
                raise ValueError(f"{contract.id}: relation column {name} needs {data_type}")
        if products.grain != [relation.product_key] or movements.grain != [relation.movement_key]:
            raise ValueError(f"{contract.id}: stock sources need unique product/movement keys")
        if not any(relation.receipt_total_column in schemas[node].by_name()
                   and relation.shipment_total_column in schemas[node].by_name()
                   for node in ancestors if node in schemas):
            raise ValueError(f"{contract.id}: stock aggregate columns not found")
        if contract.scope == "metamorphic" and contract.tolerance != 0:
            raise ValueError(f"{contract.id}: metamorphic tolerance must be zero")
        return
    if relation.orders_source not in source_ids or relation.items_source not in source_ids:
        raise ValueError(f"{contract.id}: relation source not found")
    if not {relation.orders_source, relation.items_source, contract.target} <= set(contract.related_nodes):
        raise ValueError(f"{contract.id}: relation nodes missing from related_nodes")
    orders = schemas[relation.orders_source]
    items = schemas[relation.items_source]
    result = schemas[contract.target]
    expected = [
        (orders, relation.order_key, "integer"),
        (orders, relation.customer_column, "integer"),
        (orders, relation.status_column, "text"),
        (items, relation.order_key, "integer"),
        (items, relation.quantity_column, "integer"),
        (items, relation.unit_price_column, "decimal"),
        (items, relation.item_label_column, "text"),
        (result, relation.result_customer_column, "integer"),
        (result, relation.result_revenue_column, "decimal"),
    ]
    for schema, name, data_type in expected:
        if _column(schema, name, contract.id).type != data_type:
            raise ValueError(f"{contract.id}: relation column {name} needs {data_type}")
    if not any(relation.line_amount_column in schemas[node].by_name()
               and schemas[node].by_name()[relation.line_amount_column].type == "decimal"
               for node in ancestors if node in schemas):
        raise ValueError(f"{contract.id}: line amount stage not found")
    if orders.grain != [relation.order_key]:
        raise ValueError(f"{contract.id}: orders need unique order-key grain")
    if relation.paid_status == relation.cancelled_status:
        raise ValueError(f"{contract.id}: paid and cancelled statuses must differ")
    if contract.scope == "metamorphic" and contract.tolerance != 0:
        raise ValueError(f"{contract.id}: metamorphic tolerance must be zero")
    if contract.scope == "metamorphic":
        order_fields = {relation.order_key, relation.customer_column, relation.status_column}
        item_fields = {relation.order_key, relation.item_label_column,
                       relation.quantity_column, relation.unit_price_column}
        if set(orders.by_name()) != order_fields or set(items.by_name()) != item_fields:
            raise ValueError(f"{contract.id}: probe requires exact source columns")


def validate_operation_graph(spec: PipelineSpec) -> list:
    """Validate identifiers and graph inputs before inferring any operation schema."""
    sources = {source.id: source for source in spec.sources}
    operations = {operation.id: operation for operation in spec.operations}
    requirements = {requirement.id for requirement in spec.requirements}
    ids = ([source.id for source in spec.sources] +
           [operation.id for operation in spec.operations] +
           [requirement.id for requirement in spec.requirements] +
           [contract.id for contract in spec.contracts] + [spec.target.id])
    if len(ids) != len(set(ids)):
        raise SpecValidationError("duplicate ID in specification", field="id")
    if spec.target.operation_id not in operations:
        raise SpecValidationError("target operation does not exist", field="target_operation_id")
    for operation in spec.operations:
        arity = 2 if isinstance(operation, Join) else 1
        if len(operation.inputs) != arity:
            raise SpecValidationError(f"{operation.id}: expected {arity} inputs", node_id=operation.id, field="inputs")
        if any(requirement not in requirements for requirement in operation.requirement_ids):
            raise SpecValidationError(f"{operation.id}: unknown requirement", node_id=operation.id, field="requirement_ids")
        allowed = sources if isinstance(operation, Read) else operations
        if any(node_id not in allowed for node_id in operation.inputs):
            raise SpecValidationError(f"{operation.id}: unknown or invalid input task", node_id=operation.id, field="inputs")
    expected = [Dependency(upstream=upstream, downstream=operation.id, position=position)
                for operation in spec.operations
                for position, upstream in enumerate(operation.inputs)]
    if spec.dependencies:
        actual = [(dep.upstream, dep.downstream, dep.position) for dep in spec.dependencies]
        wanted = [(dep.upstream, dep.downstream, dep.position) for dep in expected]
        if len(actual) != len(set(actual)) or sorted(actual) != sorted(wanted):
            raise ValueError("dependencies do not match operation inputs")
    else:
        spec.dependencies = expected
    return topological_operations(spec)


def validate_pipeline_spec(spec: PipelineSpec) -> None:
    ordered = validate_operation_graph(spec)
    sources = {source.id: source for source in spec.sources}
    operations = {operation.id: operation for operation in spec.operations}
    requirements = {requirement.id for requirement in spec.requirements}
    schemas = {source.id: source.input_schema for source in spec.sources}
    for operation in ordered:
        inferred = _infer(operation, [schemas[node_id] for node_id in operation.inputs])
        if inferred != operation.output_schema:
            raise ValueError(f"{operation.id}: output schema, NULL or grain mismatch")
        schemas[operation.id] = inferred
    if spec.target.output_schema != schemas[spec.target.operation_id]:
        raise ValueError("target output schema mismatch")
    for contract in spec.contracts:
        if any(requirement not in requirements for requirement in contract.requirement_ids):
            raise ValueError(f"{contract.id}: unknown requirement")
        if contract.target not in schemas:
            raise ValueError(f"{contract.id}: unknown target")
        ancestors = _ancestors(contract.target, operations, set(sources))
        _validate_contract(contract, spec, schemas, ancestors, set(sources))
