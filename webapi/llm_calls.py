"""Bounded, redacted model conversations for the local monitoring page."""
from __future__ import annotations

import json
import re
from pathlib import Path

RUN_ID = re.compile(r"^run_[a-z0-9]{32}$")
CALL_ID = re.compile(r"^[0-9a-f]{12}$")
ROLES = ("analyst", "architect", "developer", "verifier")
MAX_BYTES = 4_000_000
_HEADER = re.compile(r"^## ([^\n]+) — (запрос модели|ответ модели|ошибка модели) `([0-9a-f]{12})`\r?$", re.M)
_SECRET = re.compile(r"(?i)([\"']?(?:api[_-]?key|access[_-]?token|authorization|password|client[_-]?secret)[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)")


def redact(value, secrets=()):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = re.sub(r"[^a-z]", "", str(key).lower())
            sensitive = (name in {"password", "passwd", "authorization", "token", "secret"}
                         or name.endswith(("apikey", "accesstoken", "refreshtoken", "clientsecret", "secretaccesskey")))
            result[key] = "[скрыто]" if sensitive else redact(item, secrets)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[скрыто]")
        value = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [скрыто]", value)
        value = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}\b", "[скрыто]", value)
        value = re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@", r"\1[скрыто]@", value)
        return _SECRET.sub(lambda match: match[1] + '"[скрыто]"', value)
    return value


def _read(path: Path, directory: Path) -> str | None:
    if path.is_symlink() or path.resolve().parent != directory.resolve() or path.stat().st_size > MAX_BYTES:
        return None
    return path.read_text(encoding="utf8")


def _block(section: str, label: str) -> str:
    marker = label + "\n\n"
    if marker not in section:
        return ""
    lines = []
    for line in section.split(marker, 1)[1].splitlines():
        if line.startswith("    "):
            lines.append(line[4:])
        elif not line.strip():
            lines.append("")
        else:
            break
    return "\n".join(lines).rstrip("\n")


def _field(section: str, name: str):
    match = re.search(r"^- " + re.escape(name) + r": (.*)$", section, re.M)
    return match[1].strip() if match else None


def _legacy(directory: Path):
    calls = {}
    for role in ROLES:
        path = directory / (role + ".md")
        if not path.is_file():
            continue
        try:
            content = _read(path, directory)
        except (OSError, UnicodeError):
            continue
        if content is None:
            continue
        headers = list(_HEADER.finditer(content))
        for index, header in enumerate(headers):
            section = content[header.end():headers[index + 1].start() if index + 1 < len(headers) else len(content)]
            call_id = header[3]
            if header[2] == "запрос модели":
                payload = _block(section, "- Вход агента / пользовательское сообщение (отправлено модели):")
                try:
                    payload = json.loads(payload)
                except json.JSONDecodeError:
                    pass
                calls[call_id] = dict(id=call_id, agent=role, provider=_field(section, "Провайдер"),
                    model=_field(section, "Модель"), started_at=header[1], finished_at=None,
                    status="pending", system_prompt=_block(section, "- Системная инструкция (отправлена модели):"),
                    user_payload=payload, response=None, error_code=None,
                    duration_ms=None, input_tokens=None, output_tokens=None, legacy=True)
            elif call_id in calls:
                call = calls[call_id]
                call.update(finished_at=header[1], status="completed" if header[2] == "ответ модели" else "failed")
                if call["status"] == "completed":
                    call["response"] = _block(section, "- Сырой ответ модели:")
                else:
                    call["error_code"] = _field(section, "Код")
                for field, label, convert in (("duration_ms", "Длительность, мс", float),
                    ("input_tokens", "Входные токены", int), ("output_tokens", "Выходные токены", int)):
                    try:
                        call[field] = convert(_field(section, label))
                    except (TypeError, ValueError):
                        pass
    return calls


def read_calls(data_root: Path, run_id: str, *, active: bool) -> list[dict]:
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run ID")
    root = data_root / "agent_traces"
    directory = root / run_id
    if not directory.is_dir() or directory.is_symlink() or directory.resolve().parent != root.resolve():
        return []
    calls = _legacy(directory)
    structured = directory / "calls"
    if structured.is_dir() and not structured.is_symlink():
        for path in sorted(structured.glob("*.json"))[:100]:
            if not CALL_ID.fullmatch(path.stem):
                continue
            try:
                content = _read(path, structured)
                call = json.loads(content) if content else None
                if (isinstance(call, dict) and call.get("id") == path.stem and call.get("agent") in ROLES
                        and isinstance(call.get("started_at"), str) and isinstance(call.get("system_prompt"), str)
                        and call.get("status") in {"pending", "completed", "failed"}
                        and "user_payload" in call and "response" in call
                        and (call["response"] is None or isinstance(call["response"], str))):
                    calls[path.stem] = call
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue  # An incomplete write must not break monitoring of other calls.
    result = []
    fields = {"id", "agent", "provider", "model", "fallback_reason", "started_at", "finished_at", "status", "system_prompt",
              "user_payload", "response", "error_code", "duration_ms", "input_tokens", "output_tokens", "legacy",
              "cost_usd", "usage_estimated"}
    for call in calls.values():
        call = redact({key: value for key, value in call.items() if key in fields})
        if call.get("status") == "pending" and not active:
            call["status"] = "interrupted"
        result.append(call)
    return sorted(result, key=lambda item: (item["started_at"], item["id"]))[-100:]
