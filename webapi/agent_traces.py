"""Local, human-readable agent traces. Never expose these files through the API."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from uuid import uuid4

from agents.provider import (CompletionRequest, CompletionResponse, LLMProvider,
                             ProviderConfig, ProviderError)


_SAFE_ID = re.compile(r"^run_[a-z0-9]{32}$")
_AGENTS = {"analyst", "architect", "developer", "verifier", "orchestrator", "workflow"}
_TRACE_LOCK = Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _block(value: str) -> str:
    """Indent arbitrary text so model output cannot break Markdown structure."""
    return "\n".join("    " + line for line in value.split("\n"))


class AgentTraceWriter:
    def __init__(self, data_root: Path, run_id: str):
        if not _SAFE_ID.fullmatch(run_id):
            raise ValueError("invalid run id for agent trace")
        self.directory = data_root / "agent_traces" / run_id
        self.run_id = run_id

    def path(self, agent: str) -> Path:
        if agent not in _AGENTS:
            raise ValueError("invalid agent for trace")
        return self.directory / f"{agent}.md"

    def _append(self, agent: str, body: str) -> None:
        path = self.path(agent)
        with _TRACE_LOCK:
            self.directory.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                if stream.tell() == 0:
                    stream.write(
                        f"# Трасса агента {agent}\n\n"
                        f"Запуск: `{self.run_id}`. Время: UTC. "
                        "Файл локальный; он может содержать текст задания и ответы модели. "
                        "Строки CSV и ключи провайдера сюда не добавляются.\n\n"
                    )
                stream.write(body)

    def event(self, item: dict) -> None:
        agent = item["agent"]
        lines = [f"## {item.get('occurred_at') or _now()} — {item['event']}"]
        for key, label in (
            ("detail", "Действие"), ("model", "Модель"),
            ("duration_ms", "Длительность, мс"),
            ("input_tokens", "Входные токены"),
            ("output_tokens", "Выходные токены"),
            ("cost_usd", "Оценка стоимости, USD"),
            ("error_code", "Код ошибки"),
        ):
            if item.get(key) is not None:
                lines.append(f"- {label}: {item[key]}")
        self._append(agent, "\n".join(lines) + "\n\n")

    def request(self, request: CompletionRequest, config: ProviderConfig) -> str:
        call_id = uuid4().hex[:12]
        payload = json.dumps(request.user_payload, ensure_ascii=False, indent=2)
        self._append(request.agent,
            f"## {_now()} — запрос модели `{call_id}`\n"
            f"- Провайдер: {config.provider}\n- Модель: {config.model}\n"
            "- Системная инструкция (отправлена модели):\n\n"
            f"{_block(request.system_prompt)}\n\n"
            "- Вход агента / пользовательское сообщение (отправлено модели):\n\n"
            f"{_block(payload)}\n\n")
        return call_id

    def response(self, agent: str, call_id: str, response: CompletionResponse,
                 duration_ms: float) -> None:
        self._append(agent,
            f"## {_now()} — ответ модели `{call_id}`\n"
            f"- Модель: {response.model}\n- Длительность, мс: {duration_ms:.1f}\n"
            f"- Входные токены: {response.prompt_tokens if response.prompt_tokens is not None else 'не сообщены'}\n"
            f"- Выходные токены: {response.completion_tokens if response.completion_tokens is not None else 'не сообщены'}\n"
            "- Сырой ответ модели:\n\n"
            f"{_block(response.content)}\n\n")

    def error(self, agent: str, call_id: str, code: str, duration_ms: float) -> None:
        self._append(agent,
            f"## {_now()} — ошибка модели `{call_id}`\n"
            f"- Код: {code}\n- Длительность, мс: {duration_ms:.1f}\n\n")

    def artifact(self, agent: str, label: str, value: object) -> None:
        document = json.dumps(value, ensure_ascii=False, indent=2, default=str)
        self._append(agent,
            f"## {_now()} — {label}\n\n{_block(document)}\n\n")


class TracedProvider:
    """Record exact model content locally, without changing provider decisions."""

    def __init__(self, provider: LLMProvider, writer: AgentTraceWriter):
        self.provider = provider
        self.writer = writer

    def complete(self, request: CompletionRequest,
                 config: ProviderConfig) -> CompletionResponse:
        call_id = self.writer.request(request, config)
        started = time.perf_counter()
        try:
            response = self.provider.complete(request, config)
        except ProviderError as error:
            self.writer.error(request.agent, call_id, error.code,
                              (time.perf_counter() - started) * 1000)
            raise
        except Exception:
            self.writer.error(request.agent, call_id, "unexpected_provider_error",
                              (time.perf_counter() - started) * 1000)
            raise
        self.writer.response(request.agent, call_id, response,
                             (time.perf_counter() - started) * 1000)
        return response
