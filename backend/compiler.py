"""Deterministic SQL compiler for the small, typed operation vocabulary."""

from __future__ import annotations

from .models import Cast, Column, Compare, Derive, Distinct, Filter, Group, Join, Pipeline, Project, Read, Schema, Select
from .spec_validation import topological_operations


class CompilationError(ValueError):
    pass


def ident(value: str) -> str:
    # Names are also validated by Pydantic. Keep this guard at the SQL boundary.
    if not value.isascii() or not value.replace("_", "a").isalnum() or value[0].isdigit():
        raise CompilationError(f"unsafe identifier: {value!r}")
    return f'"{value}"'


def literal(value: str | int) -> str:
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    raise CompilationError("unsupported literal")


def _require(schema: Schema, name: str) -> Column:
    try:
        return schema.by_name()[name]
    except KeyError as error:
        raise CompilationError(f"missing column: {name}") from error


def _same(actual: list[Column], declared: Schema, op_id: str) -> None:
    if actual != declared.columns:
        raise CompilationError(f"output schema mismatch at {op_id}")


def _decimal_average(column: str) -> str:
    # DuckDB AVG(DECIMAL) returns DOUBLE. Divide the exact scaled coefficient
    # as HUGEINT instead, round half away from zero, then restore scale 10.
    # Every fragment is fixed compiler syntax; column has passed ident().
    total = (f"CAST(REPLACE(CAST(CAST(SUM({column}) AS DECIMAL(38,10)) "
             "AS VARCHAR), '.', '') AS HUGEINT)")
    count = f"NULLIF(COUNT({column}), 0)"
    rounded = (f"({total} // {count} + CASE WHEN ABS({total} % {count}) * 2 >= {count} "
               f"THEN SIGN({total}) ELSE 0 END)")
    return (f"CAST(CAST({rounded} AS DECIMAL(38,0)) * "
            "CAST('0.0000000001' AS DECIMAL(11,10)) AS DECIMAL(38,10))")


def compile_pipeline(pipeline: Pipeline, result_id: str | None = None) -> str:
    pipeline = Pipeline.model_validate(pipeline.model_dump())
    schemas = {source.id: source.input_schema for source in pipeline.sources}
    ctes: list[str] = []
    for op in topological_operations(pipeline):
        inputs = [schemas[name] for name in op.inputs]
        table = ident(op.inputs[0])
        if isinstance(op, Read):
            _same(inputs[0].columns, op.output_schema, op.id)
            body = f"SELECT * FROM {table}"
        elif isinstance(op, Select):
            columns = [_require(inputs[0], name) for name in op.columns]
            if len(set(op.columns)) != len(op.columns):
                raise CompilationError("duplicate selected column")
            _same(columns, op.output_schema, op.id)
            body = f"SELECT {', '.join(ident(name) for name in op.columns)} FROM {table}"
        elif isinstance(op, Project):
            fields = [f"{ident(item.column)} AS {ident(item.alias)}" for item in op.columns]
            body = f"SELECT {', '.join(fields)} FROM {table}"
        elif isinstance(op, Distinct):
            body = f"SELECT DISTINCT * FROM {table}"
        elif isinstance(op, Filter):
            column = _require(inputs[0], op.column)
            if (column.type in {"text", "date", "datetime"}) != isinstance(op.equals, str):
                raise CompilationError("filter value type mismatch")
            filtered = [field.model_copy(update={"nullable": False})
                        if field.name == op.column else field for field in inputs[0].columns]
            _same(filtered, op.output_schema, op.id)
            body = f"SELECT * FROM {table} WHERE {ident(op.column)} = {literal(op.equals)}"
        elif isinstance(op, Compare):
            operator = {"eq": "=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op.operator]
            body = (f"SELECT * FROM {table} WHERE {ident(op.column)} {operator} "
                    f"CAST('{format(op.value, 'f')}' AS DECIMAL(38,10))")
        elif isinstance(op, Join):
            left, right = inputs
            left_key = _require(left, op.left_on)
            right_key = _require(right, op.right_on)
            if left_key.type != right_key.type:
                raise CompilationError("join key type mismatch")
            right_extra = [col for col in right.columns if col.name not in left.by_name()]
            left_columns = [field.model_copy(update={"nullable": False})
                            if op.how == "inner" and field.name == op.left_on else field
                            for field in left.columns]
            columns = left_columns + [
                col.model_copy(update={"nullable": True}) if op.how == "left" else col
                for col in right_extra
            ]
            _same(columns, op.output_schema, op.id)
            fields = [f"l.{ident(col.name)}" for col in left.columns]
            fields += [f"r.{ident(col.name)}" for col in right_extra]
            how = "INNER" if op.how == "inner" else "LEFT"
            body = (
                f"SELECT {', '.join(fields)} FROM {table} AS l {how} JOIN "
                f"{ident(op.inputs[1])} AS r ON l.{ident(op.left_on)} = r.{ident(op.right_on)}"
            )
        elif isinstance(op, Derive):
            if op.name in inputs[0].by_name():
                raise CompilationError("derived column already exists")
            operands = op.multiply or op.subtract
            assert operands is not None
            a, b = (_require(inputs[0], name) for name in operands)
            if a.type not in {"integer", "decimal"} or b.type not in {"integer", "decimal"}:
                raise CompilationError("calculation requires numbers")
            result_type = "decimal" if "decimal" in (a.type, b.type) else "integer"
            derived = Column(name=op.name, type=result_type,
                             nullable=(a.nullable or b.nullable) and not op.null_as_zero)
            _same(inputs[0].columns + [derived], op.output_schema, op.id)
            expression = [ident(name) for name in operands]
            if op.null_as_zero:
                expression = [f"COALESCE({name}, 0)" for name in expression]
            operator = "*" if op.multiply is not None else "-"
            sql_expression = f"{expression[0]} {operator} {expression[1]}"
            if result_type == "decimal":
                sql_expression = f"CAST({sql_expression} AS DECIMAL(38,10))"
            body = f"SELECT *, {sql_expression} AS {ident(op.name)} FROM {table}"
        elif isinstance(op, Cast):
            source = _require(inputs[0], op.column)
            new = Column(name=op.name, type=op.to_type,
                         nullable=source.nullable or op.on_error == "null")
            _same(inputs[0].columns + [new], op.output_schema, op.id)
            sql_type = {"integer": "BIGINT", "decimal": "DECIMAL(38,10)", "text": "VARCHAR",
                        "date": "DATE", "datetime": "TIMESTAMP"}[op.to_type]
            function = "TRY_CAST" if op.on_error == "null" else "CAST"
            body = (f"SELECT *, {function}({ident(op.column)} AS {sql_type}) "
                    f"AS {ident(op.name)} FROM {table}")
        elif isinstance(op, Group):
            keys = [_require(inputs[0], name) for name in op.by]
            if len(set(op.by)) != len(op.by):
                raise CompilationError("duplicate group key")
            output = list(keys)
            expressions = [ident(name) for name in op.by]
            for agg in op.aggregates:
                if agg.alias in {col.name for col in output}:
                    raise CompilationError("duplicate aggregate alias")
                if agg.function == "count":
                    expression = "COUNT(*)" if agg.column is None else f"COUNT({ident(_require(inputs[0], agg.column).name)})"
                    result_type = "integer"
                    nullable = False
                else:
                    source = _require(inputs[0], agg.column or "")
                    if source.type not in {"integer", "decimal"}:
                        raise CompilationError("numeric aggregate requires numeric column")
                    expression = f"{agg.function.upper()}({ident(source.name)})"
                    if agg.function == "avg":
                        expression = _decimal_average(ident(source.name))
                    result_type = "decimal" if agg.function == "avg" else source.type
                    nullable = source.nullable or not op.by
                output.append(Column(name=agg.alias, type=result_type, nullable=nullable))
                expressions.append(f"{expression} AS {ident(agg.alias)}")
            _same(output, op.output_schema, op.id)
            body = f"SELECT {', '.join(expressions)} FROM {table}"
            if op.by:
                body += f" GROUP BY {', '.join(ident(name) for name in op.by)}"
        else:
            raise CompilationError(f"unsupported operation: {op.id}")
        ctes.append(f"{ident(op.id)} AS ({body})")
        schemas[op.id] = op.output_schema
    selected = result_id or pipeline.result
    if selected not in {op.id for op in pipeline.operations}:
        raise CompilationError(f"unknown result operation: {selected}")
    return f"WITH {', '.join(ctes)} SELECT * FROM {ident(selected)}"
