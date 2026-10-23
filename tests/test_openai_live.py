"""Live integration test runs when a real OpenAI provider is configured."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agents.provider import CompletionRequest, MeteredProvider, ProviderConfig, provider_from_config


def test_openai_responses_api_live():
    try:
        config = ProviderConfig.from_env()
    except ValidationError:
        pytest.skip("valid live provider configuration is unavailable")
    if config.provider != "openai":
        pytest.skip("LLM_PROVIDER=openai is not configured")
    provider = MeteredProvider(provider_from_config(config), config)
    response = provider.complete(CompletionRequest(
        agent="analyst",
        system_prompt="Return only a JSON object with the key ok set to true.",
        user_payload={"request": "Return the JSON object"},
    ))
    assert isinstance(response.content, str)
    assert response.prompt_tokens is not None
    assert response.completion_tokens is not None
