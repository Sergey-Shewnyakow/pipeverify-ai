"""Configurable model transport and measured deterministic test doubles."""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Callable, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

from .models import ProviderCall, ProviderStats

_logger = logging.getLogger(__name__)


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    provider: Literal["mock", "openai", "openai_compatible", "deepseek"] = "mock"
    model: str = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_output_tokens: int = Field(default=12000, gt=0)
    json_mode: bool = False
    token_parameter: Literal["max_completion_tokens", "max_tokens"] = "max_completion_tokens"
    timeout_seconds: float = Field(default=30.0, gt=0)
    endpoint: str | None = None
    api_key: SecretStr | None = None
    input_cost_per_million_tokens: Decimal | None = Field(default=None, ge=0)
    output_cost_per_million_tokens: Decimal | None = Field(default=None, ge=0)
    max_requests: int = Field(default=12, gt=0)
    max_total_tokens: int = Field(default=100000, gt=0)
    max_elapsed_seconds: float = Field(default=180.0, gt=0)
    max_cost_usd: Decimal | None = Field(default=None, ge=0)
    max_input_chars: int = Field(default=200000, gt=0)
    thinking: Literal["enabled", "disabled"] | None = None
    fallback: ProviderConfig | None = None

    @model_validator(mode="before")
    @classmethod
    def deepseek_defaults(cls, values):
        if isinstance(values, dict) and values.get("provider") == "deepseek":
            values = dict(values)
            for key, value in {
                "model": "deepseek-flash", "endpoint": "https://api.deepseek.com/chat/completions",
                "json_mode": True, "token_parameter": "max_tokens", "thinking": "disabled",
                "timeout_seconds": 90, "max_output_tokens": 8000,
                # Conservative peak/cache-miss estimates, configurable; checked 2026-12-16.
                "input_cost_per_million_tokens": "0.30", "output_cost_per_million_tokens": "1.20",
            }.items():
                values.setdefault(key, value)
        return values

    @model_validator(mode="after")
    def validate_real_provider(self) -> ProviderConfig:
        if self.provider in {"openai", "openai_compatible", "deepseek"}:
            if self.api_key is None or not self.api_key.get_secret_value():
                raise ValueError("real provider needs an API key")
        if self.provider in {"openai_compatible", "deepseek"}:
            if not self.endpoint:
                raise ValueError("real provider needs an endpoint")
            url = urllib.parse.urlparse(self.endpoint)
            if url.scheme != "https" and not (
                url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost"}
            ):
                raise ValueError("provider endpoint must use HTTPS or local HTTP")
            if url.username or url.password or url.query or url.fragment:
                raise ValueError("provider endpoint must not contain credentials, query or fragment")
            if self.provider == "deepseek" and (url.scheme, url.hostname, url.port, url.path.rstrip("/")) not in {
                ("https", "api.deepseek.com", None, "/chat/completions"),
                ("https", "api.deepseek.com", None, "/v1/chat/completions"),
                ("https", "ai.ultraapi.workers.dev", None, "/v1/chat/completions"),
            }:
                raise ValueError("DeepSeek must use an approved HTTPS chat endpoint")
        if self.fallback is not None:
            if self.provider == "mock" or self.fallback.provider != "deepseek" or self.fallback.fallback:
                raise ValueError("fallback requires a real primary and a single DeepSeek profile")
            if self.provider == "deepseek":
                raise ValueError("DeepSeek cannot fall back to itself")
        if self.thinking is not None and self.provider != "deepseek":
            raise ValueError("thinking is supported only by the DeepSeek profile")
        if self.max_cost_usd is not None and self.provider != "mock" and (
            self.input_cost_per_million_tokens is None
            or self.output_cost_per_million_tokens is None
        ):
            raise ValueError("max_cost_usd requires explicit input and output token prices")
        return self

    def budget_settings(self) -> dict:
        settings = self.model_dump(mode="json", include={
            "max_requests", "max_total_tokens", "max_elapsed_seconds", "max_cost_usd",
            "input_cost_per_million_tokens", "output_cost_per_million_tokens", "max_output_tokens",
            "provider", "model", "endpoint", "temperature", "json_mode", "token_parameter",
            "thinking", "timeout_seconds", "max_input_chars",
        })
        settings["fallback"] = (self.fallback.model_dump(mode="json", exclude={"api_key", "fallback"})
                                if self.fallback else None)
        return settings

    def restore_settings(self, saved: dict) -> ProviderConfig:
        """Restore non-secret run settings; credentials always come from the current environment."""
        values = self.model_dump()
        for key in ("provider", "model", "endpoint"):
            if key in saved and saved[key] != values[key]:
                raise ValueError("restore the original provider, model and endpoint for this run")
        fallback = saved.get("fallback")
        if fallback:
            if not self.fallback or any(fallback[key] != getattr(self.fallback, key)
                                        for key in ("provider", "model", "endpoint")):
                raise ValueError("restore the original DeepSeek fallback profile for this run")
            fallback = {**fallback, "api_key": self.fallback.api_key}
        return type(self).model_validate({**values, **saved, "fallback": fallback})

    @classmethod
    def from_env(cls, *, profile: Literal["configured", "qwen", "deepseek", "hybrid"] = "configured") -> ProviderConfig:
        try:
            from dotenv import load_dotenv
        except ImportError:
            load_dotenv = None
        if load_dotenv is not None:
            load_dotenv(override=False)
        def setting(name: str, default: str | None = None) -> str | None:
            return os.getenv(name, os.getenv("PIPEVERIFY_" + name, default))
        provider = setting("LLM_PROVIDER", "mock")
        endpoint = setting("LLM_ENDPOINT", "") or ""
        local_selection = profile in {"qwen", "hybrid"}
        legacy_local = (provider == "openai_compatible" and
                        urllib.parse.urlparse(endpoint).hostname in {"localhost", "127.0.0.1"})
        if profile == "deepseek":
            provider = "deepseek"
        elif local_selection:
            provider = "openai_compatible"
            endpoint = setting("QWEN_ENDPOINT", endpoint if legacy_local else "http://127.0.0.1:11434/v1/chat/completions")
            if urllib.parse.urlparse(endpoint).hostname not in {"localhost", "127.0.0.1"}:
                raise ValueError("Qwen mode requires a local endpoint")
        model = setting("LLM_MODEL", "mock-v1" if provider == "mock" else "")
        if local_selection:
            model = setting("QWEN_MODEL", model if legacy_local else "")
        raw_temp = setting("LLM_TEMPERATURE")
        deepseek = provider == "deepseek"
        if deepseek:
            endpoint = setting("DEEPSEEK_ENDPOINT", "https://api.deepseek.com/chat/completions")
        elif not local_selection:
            endpoint = setting("LLM_ENDPOINT", "https://api.openai.com/v1/chat/completions"
                               if provider == "openai_compatible" else None)
        fallback_enabled = (profile == "hybrid" or profile == "configured" and
                            (setting("LLM_FALLBACK_ENABLED", "false") or "false").lower() in {"1", "true", "yes"})
        local = provider == "openai_compatible" and urllib.parse.urlparse(endpoint).hostname in {"localhost", "127.0.0.1"}
        api_key = setting("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
        if local_selection:
            api_key = setting("QWEN_API_KEY") or (setting("LLM_API_KEY") if legacy_local else None) or "local-only-placeholder"
        config = cls(
            provider=provider, model=setting("DEEPSEEK_MODEL", "deepseek-flash") if deepseek else model,
            temperature=float(raw_temp) if raw_temp not in (None, "") else None,
            max_output_tokens=int(setting("DEEPSEEK_MAX_OUTPUT_TOKENS", "8000") if deepseek else setting("LLM_MAX_OUTPUT_TOKENS", "12000")),
            json_mode=True if deepseek or local_selection else (setting("LLM_JSON_MODE", "false") or "false").lower() in {"1", "true", "yes"},
            token_parameter="max_tokens" if deepseek or local_selection else setting("LLM_TOKEN_PARAMETER", "max_completion_tokens"),
            timeout_seconds=float(setting("DEEPSEEK_TIMEOUT_SECONDS", "90") if deepseek else setting("LLM_TIMEOUT_SECONDS", "30")),
            endpoint=endpoint,
            api_key=setting("DEEPSEEK_API_KEY") if deepseek else api_key,
            input_cost_per_million_tokens=setting("DEEPSEEK_INPUT_COST_PER_1M", "0.30") if deepseek else setting("LLM_INPUT_COST_PER_1M", "0" if local else None) or None,
            output_cost_per_million_tokens=setting("DEEPSEEK_OUTPUT_COST_PER_1M", "1.20") if deepseek else setting("LLM_OUTPUT_COST_PER_1M", "0" if local else None) or None,
            max_requests=int(setting("LLM_MAX_REQUESTS", "12")),
            max_total_tokens=int(setting("LLM_MAX_TOTAL_TOKENS", "100000")),
            max_elapsed_seconds=float(setting("LLM_MAX_ELAPSED_SECONDS", "180")),
            max_cost_usd=setting("LLM_MAX_COST_USD", "0.10" if deepseek or fallback_enabled else None) or None,
            max_input_chars=int(setting("LLM_MAX_INPUT_CHARS", "200000")),
            thinking=setting("DEEPSEEK_THINKING", "disabled") if deepseek else None,
        )
        if fallback_enabled:
            config = cls.model_validate({**config.model_dump(), "fallback": cls(
                provider="deepseek", model=setting("DEEPSEEK_MODEL", "deepseek-flash"),
                endpoint=setting("DEEPSEEK_ENDPOINT", "https://api.deepseek.com/chat/completions"),
                api_key=setting("DEEPSEEK_API_KEY"),
                thinking=setting("DEEPSEEK_THINKING", "disabled"),
                timeout_seconds=float(setting("DEEPSEEK_TIMEOUT_SECONDS", "90")),
                max_output_tokens=int(setting("DEEPSEEK_MAX_OUTPUT_TOKENS", "8000")),
                input_cost_per_million_tokens=setting("DEEPSEEK_INPUT_COST_PER_1M", "0.30"),
                output_cost_per_million_tokens=setting("DEEPSEEK_OUTPUT_COST_PER_1M", "1.20"),
            )})
        return config


@dataclass(frozen=True)
class CompletionRequest:
    agent: Literal["analyst", "architect", "developer", "verifier"]
    system_prompt: str
    user_payload: dict
    fallback_reason: str | None = None


@dataclass(frozen=True)
class CompletionResponse:
    content: str
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class ProviderError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False,
                 prompt_tokens: int | None = None, completion_tokens: int | None = None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens


class LLMProvider(Protocol):
    def complete(self, request: CompletionRequest,
                 config: ProviderConfig) -> CompletionResponse: ...


class OpenAIProvider:
    """Official SDK transport. Agents still validate JSON with their own Pydantic models."""

    def __init__(self, client=None):
        self.client = client

    def complete(self, request: CompletionRequest,
                 config: ProviderConfig) -> CompletionResponse:
        if config.provider != "openai":
            raise ProviderError("configuration", "OpenAI configuration required")
        try:
            from openai import APIConnectionError, APITimeoutError, APIStatusError, OpenAI, OpenAIError
        except ImportError as error:
            raise ProviderError("sdk_missing", "install the agents extra to use OpenAI") from error
        client = self.client or OpenAI(
            api_key=config.api_key.get_secret_value(), timeout=config.timeout_seconds,
            max_retries=0,
        )
        arguments = {
            "model": config.model,
            "instructions": request.system_prompt,
            "input": json.dumps(request.user_payload, ensure_ascii=False),
            "max_output_tokens": config.max_output_tokens,
            "text": {"format": {"type": "json_object"}},
            "store": False,
        }
        if config.temperature is not None:
            arguments["temperature"] = config.temperature
        try:
            response = client.responses.create(**arguments)
        except (APIConnectionError, APITimeoutError) as error:
            raise ProviderError("transport_error", "model service unavailable", retryable=True) from error
        except APIStatusError as error:
            raise ProviderError("api_error", f"model service returned HTTP {error.status_code}",
                                retryable=error.status_code == 429 or error.status_code >= 500) from error
        except OpenAIError as error:
            raise ProviderError("api_error", "model service rejected the request") from error
        if getattr(response, "status", None) != "completed":
            raise ProviderError("incomplete_response", "model did not complete its response")
        content = getattr(response, "output_text", None)
        if not isinstance(content, str) or not content.strip():
            raise ProviderError("invalid_provider_response", "model returned no JSON content")
        usage = getattr(response, "usage", None)
        return CompletionResponse(
            content=content, model=getattr(response, "model", config.model),
            prompt_tokens=getattr(usage, "input_tokens", None),
            completion_tokens=getattr(usage, "output_tokens", None),
        )


class OpenAICompatibleProvider:
    """Small HTTP adapter; swap this class without changing agents or the core."""

    def complete(self, request: CompletionRequest,
                 config: ProviderConfig) -> CompletionResponse:
        if config.provider not in {"openai_compatible", "deepseek"}:
            raise ProviderError("configuration", "real provider configuration required")
        payload = {
            "model": config.model,
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {"role": "user", "content": json.dumps(request.user_payload, ensure_ascii=False)},
            ],
            config.token_parameter: config.max_output_tokens,
        }
        if config.json_mode:
            payload["response_format"] = {"type": "json_object"}
        if config.temperature is not None:
            payload["temperature"] = config.temperature
        if config.provider == "deepseek":
            payload["thinking"] = {"type": config.thinking or "disabled"}
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        http_request = urllib.request.Request(
            config.endpoint or "",
            data=encoded,
            headers={"Content-Type": "application/json", "User-Agent": "PipeVerify/0.1",
                     "Authorization": f"Bearer {config.api_key.get_secret_value()}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(http_request, timeout=config.timeout_seconds) as response:
                document = json.load(response)
        except urllib.error.HTTPError as error:
            raise ProviderError("api_error", f"model endpoint returned HTTP {error.code}",
                                retryable=error.code == 429 or error.code >= 500) from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ProviderError("transport_error", "model endpoint unavailable",
                                retryable=True) from error
        except (json.JSONDecodeError, UnicodeError) as error:
            raise ProviderError("invalid_provider_response", "model endpoint returned invalid JSON") from error
        try:
            choice = document["choices"][0]
            content = choice["message"]["content"]
            usage = document.get("usage") or {}
            tokens = {"prompt_tokens": usage.get("prompt_tokens"),
                      "completion_tokens": usage.get("completion_tokens")}
            if any(value is not None and (type(value) is not int or value < 0)
                   for value in tokens.values()):
                raise ProviderError("invalid_provider_response", "model returned invalid token usage")
            if config.provider == "deepseek" and choice.get("finish_reason") is None:
                raise ProviderError("invalid_provider_response", "model returned no finish reason", **tokens)
            if choice.get("finish_reason") not in {None, "stop"}:
                raise ProviderError("incomplete_response", "model response did not finish normally", **tokens)
            if not isinstance(content, str) or not content.strip():
                raise ProviderError("invalid_provider_response", "model returned no JSON content", **tokens)
            if config.json_mode:
                try:
                    parsed = json.loads(content)
                    if not isinstance(parsed, dict):
                        raise ValueError("expected a JSON object")
                except (ValueError, TypeError) as error:
                    raise ProviderError("invalid_provider_response", "model returned invalid JSON content", **tokens) from error
            return CompletionResponse(
                content=content, model=document.get("model", config.model),
                prompt_tokens=usage.get("prompt_tokens"),
                completion_tokens=usage.get("completion_tokens"),
            )
        except (KeyError, IndexError, TypeError, AttributeError) as error:
            raise ProviderError("invalid_provider_response", "model endpoint returned an invalid shape") from error


class ScriptedMockProvider:
    """A strict deterministic sequence for tests; it never interprets arbitrary text."""

    def __init__(self, responses: dict[str, list[str | ProviderError]]):
        self.responses = {key: list(value) for key, value in responses.items()}

    def complete(self, request: CompletionRequest,
                 config: ProviderConfig) -> CompletionResponse:
        queue = self.responses.get(request.agent, [])
        if not queue:
            raise ProviderError("mock_exhausted", f"no scripted response for {request.agent}")
        answer = queue.pop(0)
        if isinstance(answer, ProviderError):
            raise answer
        return CompletionResponse(content=answer, model=config.model,
                                  prompt_tokens=0, completion_tokens=0)


class DemoMockProvider:
    """Explicit deterministic planner for two supported teaching tasks, never a general LLM."""

    DEMO_TEXT = ("Рассчитать сумму выручки по каждому клиенту, используя только "
                 "оплаченные заказы. Стоимость позиции определяется как quantity * unit_price.")
    AMBIGUOUS_TEXT = "Рассчитайте выручку"
    STOCK_TEXT = ("Рассчитать остаток для каждого товара, включая товары без движений: "
                  "сумма поступлений receipt минус сумма отгрузок shipment.")

    def __init__(self, demo_fault: Literal["missing_filter", "wrong_join", "wrong_sign",
                                            "wrong_grouping", "missing_category"] | None = None):
        self.demo_fault = demo_fault

    def complete(self, request: CompletionRequest,
                 config: ProviderConfig) -> CompletionResponse:
        if request.agent == "analyst":
            text = request.user_payload.get("text")
            if text == self.AMBIGUOUS_TEXT:
                answer = {"requirements": [], "clarifications": [
                    {"id": "status_rule", "question": "Какие статусы заказов учитывать?",
                     "reason": "Критерий включения заказов не указан"},
                    {"id": "value_rule", "question": "Как вычисляется стоимость позиции?",
                     "reason": "Формула стоимости не указана"},
                ]}
            elif text == self.STOCK_TEXT:
                answer = {"requirements": [
                    {"id": "movement_types", "text": "Only receipt and shipment are valid movement types",
                     "evidence": "receipt минус сумма отгрузок shipment"},
                    {"id": "stock_formula", "text": "Balance is receipt quantity minus shipment quantity",
                     "evidence": "сумма поступлений receipt минус сумма отгрузок shipment"},
                    {"id": "product_grain", "text": "Return one balance for every product, including products without movements",
                     "evidence": "для каждого товара, включая товары без движений"},
                ], "clarifications": []}
            elif text == self.DEMO_TEXT:
                answer = {
                    "requirements": [
                        {"id": "paid_only", "text": "Использовать только оплаченные заказы",
                         "evidence": "только оплаченные заказы"},
                        {"id": "line_price", "text": "Стоимость позиции равна quantity * unit_price",
                         "evidence": "quantity * unit_price"},
                        {"id": "customer_total", "text": "Суммировать выручку по каждому клиенту",
                         "evidence": "сумму выручки по каждому клиенту"},
                    ],
                    "clarifications": [],
                }
            else:
                raise ProviderError("mock_unsupported_request", "mock supports only the two documented teaching tasks")
        elif request.agent == "architect":
            from backend.demo import demo_pipeline
            from backend.models import Requirement, Source

            confirmed = request.user_payload.get("confirmed_requirements", {})
            try:
                sources = [Source.model_validate(source) for source in confirmed["sources"]]
                requirements = [Requirement(id=item["id"], text=item["text"])
                                for item in confirmed["requirements"]]
            except (KeyError, TypeError, ValueError) as error:
                raise ProviderError("mock_invalid_input", "confirmed requirements unavailable") from error
            from backend.stock_demo import stock_pipeline
            stock = {source.id for source in sources} == {"products", "stock_movements"}
            pipeline = (stock_pipeline(self.demo_fault if self.demo_fault in
                                       {"wrong_join", "wrong_sign", "wrong_grouping", "missing_category"}
                                       else None) if stock else
                        demo_pipeline(include_paid_filter=self.demo_fault != "missing_filter"))
            if self.demo_fault == "wrong_join" and not stock:
                from backend.models import Join
                operations = [
                    operation.model_copy(update={"right_on": "quantity"})
                    if isinstance(operation, Join) and operation.id == "joined_items"
                    else operation
                    for operation in pipeline.operations
                ]
                pipeline = pipeline.model_copy(update={"operations": operations, "dependencies": []})
                pipeline = type(pipeline).model_validate(pipeline.model_dump())
            if sources != pipeline.sources:
                raise ProviderError("mock_unsupported_sources", "mock supports only demonstration metadata")
            document = pipeline.model_dump(mode="json")
            document["requirements"] = [item.model_dump(mode="json") for item in requirements]
            # Agent 2 does not assert contract truth. The orchestrator may later
            # attach only a trusted, fixture-backed system contract.
            document["contracts"] = []
            decisions = ([
                {"decision": "Separate receipt and shipment movements",
                 "rationale": "The two confirmed movement categories have opposite signs",
                 "requirement_ids": ["movement_types", "stock_formula"]},
                {"decision": "Keep one balance per product with left joins",
                 "rationale": "Products without movements must remain in the result",
                 "requirement_ids": ["product_grain"]},
            ] if stock else [
                {"decision": "Filter paid orders before joining items",
                 "rationale": "The confirmed paid-only requirement applies to orders",
                 "requirement_ids": ["paid_only"]},
                {"decision": "Calculate quantity times unit_price for each item",
                 "rationale": "The confirmed line-price formula is explicit",
                 "requirement_ids": ["line_price"]},
                {"decision": "Sum line amounts by customer_id",
                 "rationale": "The requested output grain is one row per customer",
                 "requirement_ids": ["customer_total"]},
            ])
            answer = {
                "pipeline": document,
                "decisions": decisions,
            }
        elif request.agent == "developer":
            answer = {"feasible": True, "implementation_notes": [], "clarifications": []}
        else:
            from .models import RepairProposal

            checks = request.user_payload.get("violations", [])
            candidate = None
            for check in checks:
                if check.get("id") == "paid_revenue:paid_filter":
                    candidate = {
                        "based_on_check_id": check["id"],
                        "requirement_ids": ["paid_only"],
                        "explanation": "Вставить подтверждённый фильтр оплаченных заказов перед JOIN.",
                        "patch": {"kind": "insert_filter", "join_id": "joined_items",
                                  "column": "status", "equals": "paid",
                                  "requirement_id": "paid_only"},
                    }
                    break
                if check.get("id") == "paid_revenue:join_keys":
                    candidate = {
                        "based_on_check_id": check["id"],
                        "requirement_ids": ["paid_only"],
                        "explanation": "Соединить таблицы по подтверждённому ключу заказа.",
                        "patch": {"kind": "set_join_key", "join_id": "joined_items",
                                  "column": "order_id", "requirement_id": "paid_only"},
                    }
                    break
                stock_patches = {
                    "stock_balance:group_keys": ("stock_formula", {
                        "kind": "set_group_key", "group_id": "receipt_totals",
                        "column": "product_id", "requirement_id": "stock_formula"}),
                    "stock_balance:join_keys": ("product_grain", {
                        "kind": "set_join_key", "join_id": "products_with_movements",
                        "column": "product_id", "requirement_id": "product_grain"}),
                    "stock_balance:sign": ("stock_formula", {
                        "kind": "set_subtract_order", "calculation_id": "calculate_balance",
                        "positive_column": "received_quantity",
                        "negative_column": "shipped_quantity", "requirement_id": "stock_formula"}),
                    "stock_balance:categories": ("movement_types", {
                        "kind": "set_filter_value", "filter_id": "shipments",
                        "column": "movement_type", "equals": "shipment",
                        "requirement_id": "movement_types"}),
                }
                if check.get("id") in stock_patches:
                    requirement_id, patch = stock_patches[check["id"]]
                    candidate = {
                        "based_on_check_id": check["id"],
                        "requirement_ids": [requirement_id],
                        "explanation": "Восстановить операцию по подтверждённому складскому контракту.",
                        "patch": patch,
                    }
                    break
            if candidate is None:
                stock = any(check.get("id", "").startswith("stock_balance:")
                            for check in checks)
                candidate = {
                    "based_on_check_id": checks[0].get("id", "unknown") if checks else "unknown",
                    "requirement_ids": ["stock_formula" if stock else "paid_only"],
                    "explanation": "Нет однозначного подтверждённого исправления.",
                    "clarifications": [{"id": "repair_decision",
                                        "question": "Какое исправление выбрать для обнаруженного нарушения?",
                                        "reason": "Доступная диагностика не задаёт безопасное изменение."}],
                }
            # Validate fixture shape locally; the role validates the provider response again.
            RepairProposal.model_validate(candidate)
            answer = candidate
        return CompletionResponse(content=json.dumps(answer, ensure_ascii=False),
                                  model=config.model, prompt_tokens=0, completion_tokens=0)


class MeteredProvider:
    def __init__(self, provider: LLMProvider, config: ProviderConfig, *,
                 on_call_started: Callable[[str, str], None] | None = None,
                 on_call_finished: Callable[[ProviderCall], None] | None = None):
        self.provider = provider
        self.config = config
        self.stats = ProviderStats()
        self.started = time.perf_counter()
        self.prior_seconds = 0.0
        self.reserve_call = None
        self.before_transport = None
        self.on_call_started = on_call_started
        self.on_call_finished = on_call_finished

    def restore(self, stats: ProviderStats):
        if stats.fallback_routes and self.config.fallback is None:
            raise ValueError("restore the original DeepSeek fallback profile for this run")
        if stats.requests >= self.stats.requests:
            self.stats = stats.model_copy(deep=True)
        self.prior_seconds = max(self.stats.active_seconds, self.stats.duration_ms / 1000)
        self.started = time.perf_counter()

    def snapshot(self):
        self.stats.active_seconds = self.prior_seconds + (time.perf_counter() - self.started)
        return self.stats.model_copy(deep=True)

    def _record_call(self, call: ProviderCall) -> None:
        self.stats.active_seconds = self.prior_seconds + (time.perf_counter() - self.started)
        self.stats.calls.append(call)
        if self.on_call_finished is not None:
            try:
                self.on_call_finished(call)
            except Exception:
                _logger.exception("agent activity callback failed")

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        profile = self.config.fallback if request.agent in self.stats.fallback_routes else self.config
        try:
            return self._complete_once(request, profile)
        except ProviderError as error:
            eligible = (error.code in {"transport_error", "invalid_provider_response", "incomplete_response"}
                        or error.code == "api_error" and error.retryable)
            if eligible and self.fallback_for(request.agent, error.code):
                return self._complete_once(request, self.config.fallback)
            raise

    def fallback_for(self, agent: str, reason: str) -> bool:
        """Select the fallback once per role, and persist the choice with run usage."""
        if self.config.fallback is None or agent in self.stats.fallback_routes:
            return False
        self.stats.fallback_routes[agent] = reason
        return True

    def complete_validated(self, request: CompletionRequest, validate, *, errors=(ValidationError,)):
        """One schema retry locally, then one fallback; never retry a business clarification."""
        attempts = 3 if self.config.fallback else 1
        for attempt in range(attempts):
            response = self.complete(request)
            try:
                return validate(response.content)
            except errors:
                if request.agent in self.stats.fallback_routes:
                    raise
                if attempt + 1 == attempts:
                    raise
                if attempt == 1 and not self.fallback_for(request.agent, "invalid_structured_response"):
                    raise
        raise AssertionError("validated completion did not return")

    def _complete_once(self, request: CompletionRequest, profile: ProviderConfig) -> CompletionResponse:
        if profile.provider == "deepseek":
            from .privacy import external_request
            request = external_request(request)
        reason = self.stats.fallback_routes.get(request.agent)
        request = replace(request, fallback_reason=reason)
        prompt_bytes = len(request.system_prompt.encode("utf-8")) + len(
            json.dumps(request.user_payload, ensure_ascii=False).encode("utf-8"))
        if len(request.system_prompt) + len(json.dumps(request.user_payload,
                                                       ensure_ascii=False)) > min(self.config.max_input_chars, profile.max_input_chars):
            raise ProviderError("input_limit", "model input size limit reached")
        if self.stats.requests >= self.config.max_requests:
            raise ProviderError("request_limit", "model request limit reached")
        if self.prior_seconds + time.perf_counter() - self.started >= self.config.max_elapsed_seconds:
            raise ProviderError("time_limit", "model time limit reached")
        if (self.stats.prompt_tokens + self.stats.completion_tokens
                >= self.config.max_total_tokens):
            raise ProviderError("token_limit", "model token limit reached")
        if (self.config.max_cost_usd is not None and self.stats.cost_usd is not None
                and self.stats.cost_usd >= self.config.max_cost_usd):
            raise ProviderError("cost_limit", "model cost limit reached")
        output_limit = profile.max_output_tokens
        if self.config.provider != "mock":
            available = self.config.max_total_tokens - self.stats.prompt_tokens - self.stats.completion_tokens
            output_limit = min(output_limit, available - prompt_bytes - 256)
            if output_limit <= 0:
                raise ProviderError("token_limit", "remaining token budget cannot cover the next request")
        if self.config.max_cost_usd is not None and self.config.provider != "mock":
            # UTF-8 bytes overestimate normal text tokenization; reserve the
            # entire output allowance before issuing a billable request.
            if profile.input_cost_per_million_tokens is None or profile.output_cost_per_million_tokens is None:
                raise ProviderError("configuration", "cost budget requires prices for every model")
            projected = (Decimal(prompt_bytes + 256) * profile.input_cost_per_million_tokens
                         + Decimal(output_limit)
                         * profile.output_cost_per_million_tokens) / Decimal(1_000_000)
            if (self.stats.cost_usd or Decimal("0")) + projected > self.config.max_cost_usd:
                raise ProviderError("cost_limit", "model cost budget cannot cover the next request")
        if self.reserve_call:
            # A crash may leave an issued request's usage unknown. Reserve before transport,
            # replacing the reservation with actual usage when the provider returns.
            reserved = self.snapshot()
            reserved.requests += 1
            if self.config.provider != "mock":
                reserved.prompt_tokens += prompt_bytes + 256
                reserved.completion_tokens += output_limit
                reserved.active_seconds = min(self.config.max_elapsed_seconds, reserved.active_seconds + profile.timeout_seconds)
                if self.config.max_cost_usd is not None:
                    reserved.cost_usd = (reserved.cost_usd or Decimal(0)) + projected
            self.reserve_call(reserved)
        start = time.perf_counter()
        self.stats.requests += 1
        if self.on_call_started is not None:
            try:
                self.on_call_started(request.agent, profile.model)
            except Exception:
                _logger.exception("agent activity callback failed")
        if self.before_transport:
            self.before_transport()
        try:
            remaining = self.config.max_elapsed_seconds - self.prior_seconds - (start - self.started)
            bounded = profile.model_copy(update={
                "timeout_seconds": min(profile.timeout_seconds, remaining), "max_output_tokens": output_limit,
                "fallback": None})
            response = self.provider.complete(request, bounded)
        except ProviderError as error:
            self.stats.errors += 1
            duration = (time.perf_counter() - start) * 1000
            self.stats.duration_ms += duration
            self._record_failure(request, profile, error, duration, prompt_bytes, output_limit)
            _logger.warning("llm_call agent=%s model=%s status=%s duration_ms=%.1f",
                            request.agent, profile.model, error.code, duration)
            raise
        except Exception as error:
            self.stats.errors += 1
            duration = (time.perf_counter() - start) * 1000
            self.stats.duration_ms += duration
            self._record_failure(request, profile, ProviderError("unexpected_provider_error", "provider failed"),
                                 duration, prompt_bytes, output_limit)
            _logger.warning("llm_call agent=%s model=%s status=unexpected_provider_error duration_ms=%.1f",
                            request.agent, profile.model, duration)
            raise ProviderError("unexpected_provider_error", "provider failed unexpectedly") from error
        duration = (time.perf_counter() - start) * 1000
        self.stats.duration_ms += duration
        self.stats.prompt_tokens += response.prompt_tokens or 0
        self.stats.completion_tokens += response.completion_tokens or 0
        cost = None
        if (response.prompt_tokens is not None and response.completion_tokens is not None
                and profile.input_cost_per_million_tokens is not None
                and profile.output_cost_per_million_tokens is not None):
            cost = (Decimal(response.prompt_tokens) * profile.input_cost_per_million_tokens
                    + Decimal(response.completion_tokens) * profile.output_cost_per_million_tokens) / Decimal(1_000_000)
        elif self.config.provider == "mock":
            cost = Decimal("0")
        if (self.config.max_cost_usd is not None or profile.provider == "deepseek") and cost is None:
            self.stats.errors += 1
            self.stats.prompt_tokens -= response.prompt_tokens or 0
            self.stats.completion_tokens -= response.completion_tokens or 0
            self._record_failure(request, profile, ProviderError("usage_unavailable", "usage unavailable",
                                 prompt_tokens=response.prompt_tokens, completion_tokens=response.completion_tokens),
                                 duration, prompt_bytes, output_limit)
            raise ProviderError("usage_unavailable", "model did not report token usage")
        if cost is not None:
            self.stats.cost_usd = (self.stats.cost_usd or Decimal("0")) + cost
        self._record_call(ProviderCall(
            agent=request.agent, model=response.model, duration_ms=duration,
            provider=profile.provider, fallback_reason=reason,
            prompt_tokens=response.prompt_tokens, completion_tokens=response.completion_tokens,
            cost_usd=cost,
        ))
        _logger.info("llm_call agent=%s model=%s status=completed duration_ms=%.1f input_tokens=%s output_tokens=%s",
                     request.agent, response.model, duration,
                     response.prompt_tokens, response.completion_tokens)
        if (self.stats.prompt_tokens + self.stats.completion_tokens
                > self.config.max_total_tokens):
            raise ProviderError("token_limit", "model token limit exceeded")
        if (self.config.max_cost_usd is not None and self.stats.cost_usd is not None
                and self.stats.cost_usd > self.config.max_cost_usd):
            raise ProviderError("cost_limit", "model cost limit exceeded")
        return response

    def _record_failure(self, request, profile, error, duration, prompt_bytes, output_limit):
        # A timed-out billable request can still be charged. Keep a conservative reservation.
        estimated = profile.provider != "mock"
        missing = error.prompt_tokens is None or error.completion_tokens is None
        input_tokens = error.prompt_tokens if error.prompt_tokens is not None else (prompt_bytes + 256 if estimated else None)
        output_tokens = error.completion_tokens if error.completion_tokens is not None else (output_limit if estimated else None)
        self.stats.prompt_tokens += input_tokens or 0
        self.stats.completion_tokens += output_tokens or 0
        cost = None
        if (input_tokens is not None and output_tokens is not None
                and profile.input_cost_per_million_tokens is not None
                and profile.output_cost_per_million_tokens is not None):
            cost = (Decimal(input_tokens) * profile.input_cost_per_million_tokens
                    + Decimal(output_tokens) * profile.output_cost_per_million_tokens) / Decimal(1_000_000)
            self.stats.cost_usd = (self.stats.cost_usd or Decimal(0)) + cost
        self._record_call(ProviderCall(
            agent=request.agent, model=profile.model, provider=profile.provider,
            fallback_reason=request.fallback_reason, usage_estimated=estimated and missing,
            duration_ms=duration, prompt_tokens=input_tokens, completion_tokens=output_tokens,
            cost_usd=cost, error_code=error.code,
        ))


def provider_from_config(config: ProviderConfig) -> LLMProvider:
    if config.provider == "mock":
        return DemoMockProvider()
    return ConfiguredProvider()


class ConfiguredProvider:
    """Dispatch each measured call using its selected profile, including traced fallback calls."""

    def complete(self, request: CompletionRequest, config: ProviderConfig) -> CompletionResponse:
        provider = OpenAIProvider() if config.provider == "openai" else OpenAICompatibleProvider()
        return provider.complete(request, config)
