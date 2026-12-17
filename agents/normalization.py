"""Translate model-selected rule IDs into reviewed canonical requirements.

The model never supplies executable checks or confirms its own interpretation.
Candidate parameters come from validated metadata and the bounded oracle catalog.
The core still verifies canonical requirements with independent implementations.
"""

from __future__ import annotations

import re
from decimal import Decimal

from backend.demo import demo_pipeline
from backend.models import Source
from backend.stock_demo import stock_pipeline
from .contract_review import prepare_review
from .models import Clarification, ExtractedRequirement, RequirementsSpec, RuleInterpretation


def rule_candidates(sources: list[Source]) -> dict[str, dict]:
    schemas = {source.id: source.input_schema for source in sources}
    if schemas == {s.id: s.input_schema for s in demo_pipeline().sources}:
        return {
            "paid_only": {"kind": "filter", "source": "orders", "column": "status", "equals": "paid",
                          "canonical": "Оплаченный заказ имеет status = 'paid'."},
            "line_value": {"kind": "formula", "source": "order_items", "multiply": ["quantity", "unit_price"],
                           "canonical": "Стоимость позиции определяется как quantity * unit_price."},
            "customer_total": {"kind": "group", "source": "orders", "by": ["customer_id"], "function": "sum",
                               "canonical": "Суммировать выручку по каждому клиенту."},
            "order_join": {"kind": "join", "sources": ["orders", "order_items"], "keys": ["order_id", "order_id"],
                           "canonical": "Связать orders и order_items по order_id."},
            "customer_order_count": {"kind": "group", "by": ["customer_id"], "function": "count",
                                     "canonical": "Count paid orders per customer_id.",
                                     "grain": "orders, including orders without items"},
            "customer_average_order": {"kind": "group", "by": ["customer_id"], "function": "avg",
                                       "canonical": "Average paid order value per customer_id.",
                                       "grain": "sum item values per order, then average per customer; exclude orders without items"},
            "metric_threshold": {"kind": "filter", "after": "customer aggregation",
                                 "operators": ["gt", "gte", "lt", "lte"],
                                 "canonical": "Result threshold: {operator} {value}."},
        }
    if schemas == {s.id: s.input_schema for s in stock_pipeline().sources}:
        return {
            "movement_categories": {"kind": "filter", "source": "stock_movements", "column": "movement_type",
                                    "values": ["receipt", "shipment"],
                                    "canonical": "Only receipt and shipment are valid movement types."},
            "stock_balance": {"kind": "formula", "source": "stock_movements", "quantity": "quantity",
                              "positive": "receipt", "negative": "shipment",
                              "canonical": "Balance is receipt quantity minus shipment quantity."},
            "all_products": {"kind": "group", "source": "products", "by": ["product_id"],
                             "include_without_movements": True,
                             "canonical": "Return one balance for every product, including products without movements."},
        }
    return {}


# These guards prevent a supported sub-rule from hiding common extra constraints.
# General semantic equivalence is reviewed by the human, not asserted by this module.
_EXTRA = re.compile(
    r"[<>≠]|!=|\b\d+(?:[.,]\d+)?\b|"
    r"(?:скид|налог|комисс|возврат|средн|максим|миним|месяц|недел|сегодня|вчера|доставк)|"
    r"\b(?:discount|tax|refund|average|mean|maximum|minimum|above|below|greater|less|"
    r"month|week|today|yesterday|shipping|top)\b", re.IGNORECASE,
)
_REVERSED = re.compile(r"только\s+отмен[её]н|only\s+cancelled|cancelled\s+orders\s+only", re.IGNORECASE)


def _literal_mismatch(text: str, selected: list[str], candidates: dict[str, dict]) -> bool:
    allowed = {(rule["column"], rule["equals"]) for key, rule in candidates.items()
               if key in selected and "equals" in rule}
    allowed.update((rule["column"], value) for key, rule in candidates.items()
                   if key in selected and "values" in rule for value in rule["values"])
    conditions = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*['\"]([^'\"]+)['\"]", text)
    return any((column, value) not in allowed for column, value in conditions)


def _formula_evidence(quote: str) -> bool:
    value = quote.lower()
    return (any(word in value for word in ("quantity", "количеств", "штук"))
            and any(word in value for word in ("unit_price", "price", "цен"))
            and any(word in value for word in ("умнож", "произвед", "multiply", "times", "product", "×", "*")))


_THRESHOLD_QUOTE = re.compile(
    r"(?P<op>не\s+(?:меньше|менее)|не\s+(?:больше|более)|больше|более|выше|меньше|менее|ниже|"
    r"at\s+least|at\s+most|greater\s+than|less\s+than|above|below|>=|<=|>|<)\s*"
    r"(?P<value>-?\d+(?:[.,]\d+)?)", re.IGNORECASE)


def _guard_text(text: str, selection: RuleInterpretation | None) -> str:
    """Remove only conditions explicitly represented by a typed proposal."""
    if not selection:
        return text
    if "customer_average_order" in selection.rule_ids:
        text = re.sub(r"средн\w*\s+(?:чек\w*|стоимост\w*\s+заказ\w*)|average(?:\s+order\s+value)?|mean",
                      "", text, flags=re.IGNORECASE)
    if selection.threshold:
        def replace(match):
            op = " ".join(match["op"].lower().split())
            operator = ("gte" if op in {"не меньше", "не менее", "at least", ">="} else
                        "lte" if op in {"не больше", "не более", "at most", "<="} else
                        "gt" if op in {"больше", "более", "выше", "greater than", "above", ">"} else "lt")
            if (operator == selection.threshold.operator and
                    Decimal(match["value"].replace(",", ".")) == selection.threshold.value):
                return ""
            return match[0]
        text = _THRESHOLD_QUOTE.sub(replace, text)
    return text


def normalize_requirements(spec: RequirementsSpec,
                           interpretations: list[RuleInterpretation]) -> RequirementsSpec:
    if spec.query is None and spec.clarifications and not interpretations:
        # A question-only generic draft is not a request for a legacy domain template.
        # Reanalysis after the answer must supply a validated, reviewable interpretation.
        return spec
    if spec.query is not None:
        # Query semantics are typed and reviewed as a whole; no domain template is substituted.
        guard_text = re.sub(r"'[^']*'|\"[^\"]*\"", "", "\n".join(spec.user_statements()))
        unsupported = re.search(r"\b(?:order\s+by|limit|top\s+\d|or|rank|window)\b|"
            r"(?:отсортир|сортиров|первые\s+\d|последние\s+\d|\bили\b|за\s+последн|оконн)",
            guard_text, re.IGNORECASE)
        if unsupported and not spec.clarifications:
            identifier = "clarify_query_capability"
            used = {r.id for r in spec.requirements}
            while identifier in used:
                identifier += "_question"
            return spec.model_copy(update={"clarifications": [Clarification(id=identifier,
                question=f"Как обработать условие «{unsupported[0]}»?",
                reason="Сортировка, лимиты, OR и оконные операции пока не входят в язык выборок. "
                       "Уточните условие или явно исключите его из задания.")]})
        return spec
    candidates = rule_candidates(spec.sources)
    original_review = prepare_review(spec)
    # Existing known clauses remain byte-equivalent. Older recorded responses need
    # no extra model call and use the same catalog as before.
    known_ids = {rid for rule in original_review.rules for rid in rule.requirement_ids}
    unknown_ids = {gap.split(" —", 1)[0] for gap in original_review.gaps if " —" in gap}
    known_ids -= unknown_ids
    by_id = {}
    for interpretation in interpretations:
        by_id.setdefault(interpretation.requirement_id, []).append(interpretation)
    questions = list(spec.clarifications)
    requirements = []
    used = {item.id for item in spec.requirements + spec.clarifications}

    def unique(base):
        value = base
        while value in used:
            value += "_rule"
        used.add(value)
        return value

    def ask(requirement_id, text, reason):
        questions.append(Clarification(id=unique("clarify_" + requirement_id),
                                      question=text, reason=reason))

    for item in spec.requirements:
        selections = by_id.get(item.id, [])
        text = item.text + " " + item.evidence
        guarded = _guard_text(text, selections[0] if len(selections) == 1 else None)
        extra = _EXTRA.search(guarded) or _literal_mismatch(text, list(candidates), candidates)
        unresolved = any(selection.unresolved for selection in selections)
        if item.id in known_ids and not extra and not unresolved:
            requirements.append(item)
            continue
        if len(selections) != 1 or (item.id in known_ids and extra):
            requirements.append(item)
            ask(item.id, f"Уточните условие: «{item.evidence}».",
                "Не удалось однозначно связать его с поддерживаемой независимой проверкой.")
            continue
        selection = selections[0]
        threshold_quoted = (not selection.threshold or
                            _guard_text(item.evidence, selection.model_copy(
                                update={"rule_ids": ["metric_threshold"]})) != item.evidence)
        unsupported = selection.unresolved or _EXTRA.search(guarded) or not threshold_quoted or _literal_mismatch(text, selection.rule_ids, candidates) or (
            "paid_only" in selection.rule_ids and _REVERSED.search(text))
        if unsupported or any(rule not in candidates for rule in selection.rule_ids):
            requirements.append(item)
            ask(item.id, f"Уточните или измените условие: «{item.evidence}».",
                "Условие содержит неподдерживаемые ограничения. Упростите его или исключите явно; "
                "порог, период, скидку и другие дополнительные условия нельзя отбросить автоматически.")
            continue
        selected = list(dict.fromkeys(selection.rule_ids))
        citations = {key: item.evidence for key in selected}
        if "line_value" in selected and not _formula_evidence(item.evidence):
            quotes = {r.evidence for r in spec.requirements if _formula_evidence(r.evidence)}
            if len(quotes) != 1:
                requirements.append(item)
                ask(item.id, "Как считать стоимость позиции? Укажите количество, цену и действие над ними.",
                    "Предложенная формула не имеет однозначной цитаты с её операндами и действием.")
                continue
            citations["line_value"] = quotes.pop()
        for index, key in enumerate(selected):
            canonical = candidates[key]["canonical"]
            if key == "metric_threshold":
                canonical = canonical.format(operator=selection.threshold.operator,
                            value=selection.threshold.canonical_value)
            requirements.append(ExtractedRequirement(
                id=item.id if index == 0 else unique(item.id + "_" + key),
                text=canonical, evidence=citations[key]))

    # An analyst must not silently omit a sentence from the user's task.
    quotes = [sentence.strip() for statement in spec.user_statements()
              for sentence in re.split(r"(?<=[.!?])\s+", statement.strip()) if sentence.strip()]
    for index, quote in enumerate(quotes):
        if not any(item.evidence in quote for item in spec.requirements) and not spec.clarifications:
            ask("uncovered_" + str(index), f"Как учитывать условие: «{quote}»?",
                "Этот фрагмент задания не отражён в предложенных правилах.")
    normalized = RequirementsSpec(request_id=spec.request_id, original_text=spec.original_text,
                                  sources=spec.sources, requirements=requirements, clarifications=questions,
                                  clarification_answers=spec.clarification_answers)
    review = prepare_review(normalized)
    if review.gaps and not questions:
        question = ("Для запрошенного результата пока нет независимой проверки. Выберите поддерживаемый тип задачи."
                    if review.oracle is None else
                    "Уточните правила фильтрации, формулу и группировку результата.")
        ask("contract", question,
            " ".join(review.gaps))
        normalized = normalized.model_copy(update={"clarifications": questions})
    return normalized
