"""Two model-backed roles; all output passes Pydantic and IR validation."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Annotated, Union, get_args

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, create_model, field_validator

from backend.models import (
    Column, Name, Operation, PipelineSpec, Read, Requirement, Schema, Source, Target,
)
from backend.spec_validation import SpecValidationError, recompute_operation_schemas

from .models import (
    AgentError, ArchitectureDecision, ArchitectureProposal, ConfirmedRequirements, ContractReview, RequirementsDraft,
    RequirementsSpec, AnalystAnswer,
)
from .provider import CompletionRequest, MeteredProvider, ProviderError
from .normalization import normalize_requirements, rule_candidates


def validation_details(error: ValidationError) -> list[dict[str, str]]:
    return [{"location": ".".join(str(part) for part in item["loc"]),
             "message": item["msg"], "type": item["type"]}
            for item in error.errors()[:12]]


# Reuse the core field definitions, including identifier and aggregate constraints.
# Output schemas are inferred locally after validating these compact variants.
_plan_variants = tuple(
    create_model(
        f"{operation.__name__}Plan", __config__=ConfigDict(extra="forbid"),
        **{name: (field.annotation, deepcopy(field))
           for name, field in operation.model_fields.items() if name != "output_schema"},
    )
    for operation in get_args(get_args(Operation)[0])
)
_PlanOperation = Annotated[Union[_plan_variants], Field(discriminator="kind")]


class _ArchitecturePlan(BaseModel):
    """Small model response; all operation variants and the final IR are validated below."""

    model_config = ConfigDict(extra="forbid")
    operations: list[_PlanOperation] = Field(min_length=1)
    target_operation_id: Name
    decisions: list[ArchitectureDecision] = Field(min_length=1)

    @field_validator("decisions", mode="before")
    @classmethod
    def omit_unattributed_notes(cls, value):
        # Advisory notes cannot supply requirements or executable operations.
        # Keep only attributable decisions, retaining the non-empty list rule.
        # Malformed objects still reach strict validation; the raw response is logged.
        if not isinstance(value, list):
            return value
        return [item for item in value if not (
            isinstance(item, dict) and set(item) == {"decision", "rationale", "requirement_ids"}
            and item["requirement_ids"] == []
            and isinstance(item["decision"], str) and item["decision"].strip()
            and isinstance(item["rationale"], str) and item["rationale"].strip())]

    @field_validator("operations", mode="before")
    @classmethod
    def normalize_single_group_key(cls, value):
        if not isinstance(value, list):
            return value
        return [{**item, "by": [item["by"]]}
                if isinstance(item, dict) and item.get("kind") == "aggregate"
                and isinstance(item.get("by"), str) else item for item in value]


_operation_adapter = TypeAdapter(Operation)


def _expand_plan(plan: _ArchitecturePlan,
                 confirmed: ConfirmedRequirements) -> ArchitectureProposal:
    placeholder = Schema(columns=[Column(name="_pending_schema", type="text")])
    operations = []
    for index, compact in enumerate(plan.operations):
        try:
            operations.append(_operation_adapter.validate_python({
                **compact.model_dump(mode="python"), "output_schema": placeholder,
            }))
        except ValidationError as error:
            raise ValidationError.from_exception_data("ArchitecturePlan", [
                {**item, "loc": ("operations", index, *item["loc"])}
                for item in error.errors(include_url=False)
            ]) from error
    operation_ids = [item.id for item in operations]
    duplicate_operations = sorted({item for item in operation_ids
                                   if operation_ids.count(item) > 1})
    if duplicate_operations:
        raise SpecValidationError(f"duplicate operation id: {', '.join(duplicate_operations)}",
                                  node_id=duplicate_operations[0], field="id")
    reserved_ids = {item.id for item in confirmed.specification.sources} | {
        item.id for item in confirmed.specification.requirements
    }
    conflicts = sorted(set(operation_ids) & reserved_ids)
    if conflicts:
        raise SpecValidationError(f"operation id conflicts with source or requirement id: {', '.join(conflicts)}",
                                  node_id=conflicts[0], field="id")
    readers = {}
    for operation in operations:
        if isinstance(operation, Read) and len(operation.inputs) == 1:
            readers.setdefault(operation.inputs[0], []).append(operation.id)
    source_ids = {source.id for source in confirmed.specification.sources}
    operations = [operation.model_copy(update={
        "inputs": [readers[node][0] if node in source_ids and len(readers.get(node, [])) == 1
                   else node for node in operation.inputs],
    }) if not isinstance(operation, Read) else operation for operation in operations]
    request_id = re.sub(r"[^A-Za-z0-9_]", "_", confirmed.specification.request_id)
    pipeline_id = f"pipeline_{request_id}"
    used_ids = {item.id for item in operations} | {
        item.id for item in confirmed.specification.sources
    } | {item.id for item in confirmed.specification.requirements}
    target_id = "pipeline_target"
    while target_id in used_ids:
        target_id += "_output"
    target = Target(id=target_id, operation_id=plan.target_operation_id,
                    output_schema=placeholder)
    requirements = [Requirement(id=item.id, text=item.text)
                    for item in confirmed.specification.requirements]
    provisional = PipelineSpec.model_construct(
        format_version="1.0", id=pipeline_id,
        sources=confirmed.specification.sources, operations=operations,
        dependencies=[], target=target, requirements=requirements, contracts=[],
    )
    updated = recompute_operation_schemas(provisional)
    schemas = {item.id: item.output_schema for item in updated}
    checked = PipelineSpec(
        format_version="1.0", id=pipeline_id,
        sources=confirmed.specification.sources, operations=updated,
        target=target.model_copy(update={"output_schema": schemas[plan.target_operation_id]}),
        requirements=requirements, contracts=[],
    )
    proposal = ArchitectureProposal(pipeline=checked, decisions=plan.decisions)
    proposal.validate_against(confirmed)
    return proposal


class RequirementsAnalyst:
    def __init__(self, provider: MeteredProvider):
        self.provider = provider

    def analyze(self, request_id: str, text: str,
                sources: list[Source], *, clarification_answers: list[AnalystAnswer] | None = None) -> RequirementsSpec:
        answers = [AnalystAnswer.model_validate(item) for item in (clarification_answers or [])]
        evidence_options = {
            f"quote_{index}": sentence.strip()
            for index, sentence in enumerate(re.split(r"(?<=[.!?])\s+", text.strip()), 1)
            if sentence.strip()
        }
        evidence_options.update({f"answer_{index}": item.answer for index, item in enumerate(answers, 1)})
        system = (
            "You are the Requirements Analyst. Return only one JSON object with keys "
            "requirements, clarifications, interpretations and optional query. "
            "When clarification_answers is present, interpret each short user answer in the context of its "
            "associated question and the original task. Keep all earlier requirements unless the user explicitly "
            "changes one. A question lists possibilities; only the user's answer establishes a business rule. "
            "For example 'только оплаченные' answering which orders to include means status paid; it does not "
            "replace a task about products and purchased units. Do not treat 'или' inside a question as a user OR "
            "condition. Cite the original task with quote_N and user answers with answer_N from evidence_options; "
            "question text is context, never user evidence. Ask again if an answer is still ambiguous. "
            "For NEW selections, joins or aggregations, use the generic query object from the schema. "
            "It describes the desired result, not an execution DAG. Use any validated source and column, "
            "any explicitly requested status/value. Do not force a revenue formula or customer grouping onto a list request. "
            "Users do not need SQL, function names or physical column names. Resolve everyday business words "
            "to unambiguous fields in the validated schemas. 'выведи товары и сколько купили' means one row per "
            "product with SUM of purchased unit quantity when the schema has an unambiguous product and quantity. "
            "It does not mean COUNT of item rows or COUNT of orders. 'сколько заказов' means COUNT of orders; "
            "'в среднем сколько единиц' means AVG of quantity. Never substitute one measure for another. "
            "For such a query, requirement.text must propose the meaning in plain user-language, e.g. "
            "'Показать каждый товар один раз и сложить количество купленных единиц по всем его позициям.' "
            "Keep evidence as the original quote key; do not rewrite or replace the original task. "
            "A proposed interpretation still needs human confirmation. If 'bought' leaves order-status inclusion "
            "ambiguous and order status exists, ask a concrete business question such as 'Учитывать только "
            "оплаченные заказы или все статусы?'. Do not silently add paid, a period, deduplication or other "
            "business conditions. If multiple quantity fields or join paths could mean the requested measure, "
            "offer concrete interpretations in a clarification; never ask the user to write SQL or name a function. "
            "query.source is the base source id. Joins have source, how, left={source,column}, right_column. "
            "Qualified refs {source,column} refer to source fields. Refs {source:null,column:alias} refer to an "
            "earlier calculation, or an aggregate alias after grouping. Calculations precede filters; "
            "filters apply AFTER joins and calculations; having applies AFTER aggregation. "
            "columns=[{column:{source,column},alias}] defines the exact output fields. "
            "distinct=true is for an explicitly unique list; false preserves each matching position. "
            "Make this choice visible in the requirement text, or ask if it matters and is ambiguous. "
            "Count rows with function=count,column=null. SUM/AVG need numeric column refs. "
            "Empty group_by with aggregates produces an overall total. Group keys must be non-null. "
            "Support only equality, numeric eq/gt/gte/lt/lte, inner/left joins, multiply/subtract, "
            "SUM/COUNT/AVG, projection and distinct. Ask about unsupported sorting, limits, OR, windows, "
            "discounts or missing data instead of silently omitting them. Include every user sentence "
            "in requirements and preserve all conditions. Return interpretations=[] when query is used. "
            "Example product list: query source=orders, join order_items on order_id, "
            "filter orders.status eq paid, columns order_items.product AS product. "
            "For the existing revenue, customer-average and stock-balance examples prefer the "
            "domain interpretations below (average order value requires two aggregation levels). "
            "Every requirement has id, text and evidence; "
            "evidence must be a key from evidence_options, such as quote_1. Trusted code "
            "replaces that key with the exact user-text sentence. Choose a sentence only "
            "when it directly supports the rule; otherwise ask a clarification. "
            "Extract only explicit "
            "business rules. Preserve the user's language. When a sentence already states "
            "the rule clearly, use its exact wording as the requirement text. "
            "If inclusion rules, formula, output grain or a necessary join "
            "key are genuinely ambiguous, ask a concrete clarification. A unique shared key "
            "in validated source metadata may establish a technical join; it cannot establish "
            "a business rule. For an ordinary-language requirement, add an interpretation "
            "with its requirement_id and one or more rule_ids from candidate_rules. "
            "The candidate parameters are proposed meanings for the HUMAN to confirm, not "
            "already approved facts. paid_only includes excluding unpaid and cancelled orders. "
            "customer_total means sum per customer; line_value means quantity times price. "
            "customer_order_count counts orders, never item rows. customer_average_order averages "
            "per-order totals, not individual item amounts; also select line_value when justified. "
            "metric_threshold supports gt/gte/lt/lte after customer aggregation. Supply threshold "
            "with operator and numeric value quoted from that requirement's evidence; otherwise "
            "omit the rule. Use customer_total for revenue, customer_order_count for counts, "
            "customer_average_order for averages; do not combine these three metric rules. "
            "Examples: 'средний чек по оплаченным заказам' selects BOTH paid_only and "
            "customer_average_order, never paid_only alone; 'количество оплаченных заказов' "
            "selects BOTH paid_only and customer_order_count. These phrases establish an "
            "aggregate as well as a status filter. "
            "A sentence can establish several rules. Preserve all extra conditions: list "
            "unsupported parts in unresolved and ask a clarification. Never silently omit a "
            "threshold, date, discount, different status, average or other constraint. "
            "Account for every sentence. Do not invent defaults. No table rows are provided. Schema: "
            + json.dumps(RequirementsDraft.model_json_schema(), ensure_ascii=False)
        )
        payload = {"request_id": request_id, "text": text,
                   "evidence_options": evidence_options,
                   "sources": [source.model_dump(mode="json") for source in sources],
                   "candidate_rules": rule_candidates(sources)}
        if answers:
            payload["clarification_answers"] = [item.model_dump(mode="json") for item in answers]
        local_attempts = 1 if self.provider.config.provider == "mock" else 2
        attempts = local_attempts + int(self.provider.config.fallback is not None)
        for attempt in range(attempts):
            response = self.provider.complete(CompletionRequest(
                agent="analyst", system_prompt=system, user_payload=payload,
            ))
            try:
                draft = RequirementsDraft.model_validate_json(response.content)
                requirements = [
                    item.model_copy(update={"evidence": evidence_options[item.evidence]})
                    if item.evidence in evidence_options else item
                    for item in draft.requirements
                ]
                if self.provider.config.provider != "mock":
                    # Preserve the complete supporting sentence even for older
                    # providers that return a quoted substring instead of quote_N.
                    expanded = []
                    for item in requirements:
                        matches = [quote for quote in evidence_options.values() if item.evidence in quote]
                        expanded.append(item.model_copy(update={"evidence": matches[0]})
                                        if len(matches) == 1 else item)
                    requirements = expanded
                result = RequirementsSpec(request_id=request_id, original_text=text,
                                          sources=sources, requirements=requirements,
                                          clarifications=draft.clarifications, query=draft.query,
                                          clarification_answers=answers)
                if self.provider.config.provider != "mock" or draft.interpretations:
                    result = normalize_requirements(result, draft.interpretations)
                return result
            except ValidationError as error:
                if "analyst" in self.provider.stats.fallback_routes:
                    raise
                unquoted_evidence = any(
                    "evidence is not quoted from user text" in item["msg"]
                    for item in error.errors()
                )
                invalid_interpretation = any(item["loc"] and item["loc"][0] == "interpretations"
                                             for item in error.errors())
                if attempt + 1 == attempts:
                    raise
                if attempt + 1 == local_attempts:
                    if not self.provider.fallback_for("analyst", "invalid_requirements"):
                        raise
                    payload = {key: value for key, value in payload.items()
                               if key not in {"previous_response", "validation_errors", "retry_instruction"}}
                    continue
                invalid_query = '"query"' in response.content
                if not (unquoted_evidence or invalid_interpretation or invalid_query) and not self.provider.config.fallback:
                    raise
                payload = {**payload, "validation_errors": validation_details(error),
                           "previous_response": response.content,
                           "retry_instruction": (
                               "Your previous JSON failed validation. Return a corrected JSON "
                               "object. Set each evidence value to a key from evidence_options. "
                               "Use only candidate rule IDs. Omit an interpretation if no rule fits. "
                               "Do not copy or paraphrase the quote. Do not invent rules. If a "
                               "rule has no supporting option, omit it or ask a clarification."
                           )}
        raise AssertionError("analyst retry loop did not return or raise")


class PipelineArchitect:
    def __init__(self, provider: MeteredProvider, max_repair_attempts: int = 1):
        if not 0 <= max_repair_attempts <= 1:
            raise ValueError("architect permits at most one validation retry")
        self.provider = provider
        self.max_repair_attempts = max_repair_attempts

    def design(self, confirmed: ConfirmedRequirements, *, review: ContractReview | None = None) -> tuple[ArchitectureProposal | None,
                                                                 list[AgentError]]:
        compact = self.provider.config.provider != "mock"
        if compact:
            system = (
                "You are the Pipeline Architect. Return one JSON object with exactly "
                "operations, target_operation_id, decisions. Design from the confirmed "
                "requirements and source metadata; do not select a saved example. "
                "Each operation has id, kind, inputs, requirement_ids. Read each source with "
                "kind=read and inputs=[source id]. Other inputs refer to operation ids. "
                "An input is a ROWSET OPERATION ID, never a column name or table.column. "
                "filter, compare, calculate, aggregate, select and cast have exactly ONE input rowset. "
                "Column fields everywhere use bare names, including multiply and aggregate.by. "
                "The qualified names in the approved contract are display expressions, not IR identifiers. "
                "For per-item totals, filter before joining, calculate per-item amounts "
                "after the relevant join, then aggregate. For a difference of category totals, "
                "filter and aggregate each category separately with distinct sum aliases "
                "before joining the totals. Preserve all requested entities using left joins "
                "when necessary. Respect the approved contract's missing-value rule. "
                "Allowed kind-specific fields: select(columns); filter(column,equals); "
                "compare(column,operator=gt|gte|lt|lte,value=number); "
                "join(how=inner|left,left_on,right_on); calculate(name,multiply=[a,b] "
                "or subtract=[a,b],null_as_zero); aggregate(by,aggregates=[{function:"
                "sum|count|avg,column,alias}]); cast(column,name,to_type,on_error). "
                "A calculate operation must use exactly one of multiply or subtract. "
                "Both operands must be existing column names, never numeric literals or expressions. "
                "Every decisions[].requirement_ids must contain at least one confirmed requirement ID. "
                "For technical steps with no requirement ID, omit the separate decision instead of "
                "using an empty list. One short decision covering the relevant IDs is sufficient; "
                "keep its decision and rationale to one short sentence each. "
                "Join keys left_on and right_on are bare column identifiers such as order_id, "
                "never table.column. Every operation id must be unique and different from "
                "all source and requirement ids; use read_<source_id> for read operations. "
                "List the last output operation in "
                "target_operation_id. Do not output schemas, dependencies, sources, target, "
                "contracts, SQL, Python or a verification verdict: trusted code derives and "
                "validates them. Each decision needs decision, rationale, requirement_ids. "
                "Do not invent business rules. Keep the JSON concise. Outer schema: "
                + json.dumps(_ArchitecturePlan.model_json_schema(), ensure_ascii=False,
                             separators=(",", ":"))
            )
            if review and review.decision and review.decision.accept and review.oracle == "paid_revenue":
                system += (
                    ' Generic syntax with placeholder names: '
                    '{"id":"kept_headers","kind":"filter","inputs":["read_headers"],'
                    '"column":"state","equals":"accepted","requirement_ids":["filter_rule"]}. '
                    '{"id":"joined_rows","kind":"join","inputs":["kept_headers","read_lines"],'
                    '"how":"inner","left_on":"header_key","right_on":"header_key","requirement_ids":["link_rule"]}. '
                    '{"id":"priced_rows","kind":"calculate","inputs":["joined_rows"],'
                    '"name":"amount","multiply":["units","price"],"requirement_ids":["price_rule"]}. '
                    'The aggregate must consume priced_rows, where amount already exists. '
                    'Replace all placeholders with your source metadata, operation IDs and confirmed requirement IDs. '
                    'Do not bypass a filter or calculation by joining its original read input.'
                )
            if review and review.decision and review.decision.accept and review.oracle == "customer_metric":
                system += (
                    " Count orders directly from filtered orders; do not join items for counts. "
                    "For average order value: join paid orders to items, calculate quantity*unit_price, "
                    "SUM line amounts BY customer_id AND order_id into order_total, then AVG(order_total) "
                    "BY customer_id. If approved_contract.parameters.threshold is null, DO NOT add "
                    "compare or a result filter: the final customer aggregate is the target. "
                    "ONLY when threshold is non-null, add compare AFTER the last customer aggregate "
                    "and make that compare the target. Copy its operator and value exactly "
                    "from approved_contract.parameters.threshold. Never invent a threshold of zero. "
                    "Never implement a numeric threshold "
                    "using equality filter. Output exactly customer_id and one numeric metric. "
                )
            if review and review.decision and review.decision.accept and review.oracle == "stock_balance":
                system += (
                    " A sum uses aggregate, never multiplication by 1. Syntax example with "
                    "placeholder columns: "
                    '{"id":"sum_incoming","kind":"aggregate","inputs":["incoming_rows"],'
                    '"by":["entity_id"],"aggregates":[{"function":"sum","column":"units","alias":"incoming_total"}]}. '
                    'Build the second sum from outgoing_rows: {"id":"sum_outgoing","kind":"aggregate",'
                    '"inputs":["outgoing_rows"],"by":["entity_id"],"aggregates":[{"function":"sum",'
                    '"column":"units","alias":"outgoing_total"}]}. '
                    'Join each grouped total to the master: {"id":"with_incoming","kind":"join",'
                    '"inputs":["all_entities","sum_incoming"],"how":"left","left_on":"entity_id","right_on":"entity_id"}, '
                    '{"id":"joined_totals","kind":"join","inputs":["with_incoming","sum_outgoing"],'
                    '"how":"left","left_on":"entity_id","right_on":"entity_id"}. '
                    "incoming_rows and outgoing_rows are separately filtered input operations. A difference consumes one "
                    "joined input containing both aliases: "
                    '{"id":"net","kind":"calculate","inputs":["joined_totals"],"name":"net_units",'
                    '"subtract":["incoming_total","outgoing_total"],"null_as_zero":true}. '
                    "Replace placeholder columns with your actual metadata and produced aliases. "
                    "Do not turn numbers into quoted strings. A select can reference only columns "
                    "produced by its input."
                )
        else:
            schema = deepcopy(ArchitectureProposal.model_json_schema())
            # Existing mock fixtures return the full IR. Keep that test contract intact.
            schema["$defs"]["PipelineSpec"]["properties"]["contracts"] = {
                "type": "array", "items": {}, "description": "Return an empty list"
            }
            for name in ("ContractProvenance", "CrossStageContract", "LocalContract",
                         "Precondition", "RevenueRelation", "StockRelation"):
                schema["$defs"].pop(name, None)
            system = (
                "You are the Pipeline Architect. Return only one JSON object with pipeline and "
                "decisions. Copy confirmed sources and requirements exactly. Build PipelineSpec "
                "format_version 1.0 from the allowed read/select/filter/compare/join/calculate/aggregate/cast "
                "operations. Declare exact schemas, NULL and grain at every stage; include valid "
                "inputs and dependencies. Explain decisions with requirement_ids. Do not add "
                "unsupported operations or arbitrary code. Set pipeline.contracts to []. "
                "Keep decisions concise. Schema: "
                + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
            )
        payload = {"confirmed_requirements": confirmed.specification.model_dump(mode="json")}
        if review and review.decision and review.decision.accept:
            payload["approved_contract"] = review.model_dump(mode="json", include={"oracle", "rules", "applicability", "parameters"})
        if confirmed.specification.query is not None:
            from backend.query_planning import build_query_pipeline
            query_pipeline = build_query_pipeline(confirmed.specification.query, confirmed.specification.sources,
                [Requirement(id=r.id, text=r.text) for r in confirmed.specification.requirements])
            payload["draft_plan"] = {"operations": [op.model_dump(mode="json", exclude={"output_schema"})
                                                    for op in query_pipeline.operations],
                                     "target_operation_id": query_pipeline.result,
                                     "decisions": [{"decision": "Execute the approved declarative query",
                                        "rationale": "Filters, joins and output semantics are confirmed",
                                        "requirement_ids": [r.id for r in confirmed.specification.requirements]}]}
            system = ("You are the Pipeline Architect. Return only one JSON object matching the schema. "
                "The draft_plan has been deterministically lowered from the user-approved query and validated metadata. "
                "Return its complete operations and target_operation_id, with one short attributed decision. "
                "Preserve the qualified-column bindings via project operations. project.columns items have "
                "column and alias. distinct removes duplicate full rows. Empty aggregate.by means a global aggregate. "
                "Use the approved filters, join keys, outputs and duplicate semantics. "
                "Do not add SQL, contracts, schemas, source objects or a verification verdict. Schema: "
                + json.dumps(_ArchitecturePlan.model_json_schema(), ensure_ascii=False, separators=(",", ":")))
        initial_payload = dict(payload)
        errors: list[AgentError] = []
        local_attempts = self.max_repair_attempts + 1
        attempts = local_attempts + int(self.provider.config.fallback is not None)
        for attempt in range(attempts):
            try:
                response = self.provider.complete(CompletionRequest(
                    agent="architect", system_prompt=system, user_payload=payload,
                ))
            except ProviderError as error:
                errors.append(AgentError(agent="architect", code=error.code,
                                         message=str(error)))
                return None, errors
            try:
                if compact:
                    plan = _ArchitecturePlan.model_validate_json(response.content)
                    proposal = _expand_plan(plan, confirmed)
                else:
                    proposal = ArchitectureProposal.model_validate_json(response.content)
                    proposal.validate_against(confirmed)
                return proposal, errors
            except ValidationError as error:
                code = ("invalid_json" if any(item["type"] == "json_invalid"
                                          for item in error.errors())
                        else "invalid_pipeline_spec")
                issue = AgentError(agent="architect", code=code,
                                   message="architect output failed validation", details=validation_details(error))
            except SpecValidationError as error:
                location = error.field
                if error.node_id:
                    index = next(i for i, operation in enumerate(plan.operations) if operation.id == error.node_id)
                    location = f"operations.{index}.{error.field}".rstrip(".")
                issue = AgentError(agent="architect", code="invalid_pipeline_spec", message=str(error),
                                   details=[{"location": location, "message": str(error), "type": "value_error"}])
            except (ValueError, KeyError) as error:
                issue = AgentError(agent="architect", code="invalid_pipeline_spec",
                                   message=str(error))
            errors.append(issue)
            if "architect" in self.provider.stats.fallback_routes:
                break
            if attempt + 1 == local_attempts and self.provider.fallback_for("architect", issue.code):
                payload = dict(initial_payload)
                continue
            if attempt < self.max_repair_attempts:
                payload = {**initial_payload, "previous_response": response.content,
                           "validation_errors": [item.model_dump(mode="json") for item in errors],
                           "retry_instruction": (
                               "Correct the previous_response at every listed field. Return the complete corrected JSON plan. "
                               "Inputs are upstream operation IDs, never columns. For example calculate.inputs=[joined_rows] "
                               "and multiply=[units,price], NOT inputs=[lines.units,lines.price]. "
                               "A filter also has one upstream operation ID and a separate bare column field. "
                               "Remove table prefixes from multiply, by and other column fields. "
                               "Calculations have exactly one input. Join two rowsets on their confirmed key before subtracting columns. "
                               "Sums use kind=aggregate, never quantity multiplied by 1. Numeric and quoted-numeric operands are unsupported.")}
        return None, errors


def analyst_error(error: ValidationError) -> AgentError:
    issues = error.errors()
    code = ("invalid_json" if any(item["type"] == "json_invalid"
                                  for item in issues)
            else "invalid_requirements")
    message = ("Модель вернула некорректный JSON" if code == "invalid_json" else
               "Аналитик не смог указать точную цитату из задания"
               if any("evidence is not quoted from user text" in item["msg"]
                      for item in issues) else
               "Ответ аналитика не соответствует схеме требований")
    return AgentError(agent="analyst", code=code,
                      message=message, details=validation_details(error))
