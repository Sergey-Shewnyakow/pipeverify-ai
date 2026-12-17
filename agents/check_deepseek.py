"""Check DeepSeek configuration, with an explicit optional synthetic billable API probe."""
from __future__ import annotations

import argparse
import json

from .provider import CompletionRequest, MeteredProvider, ProviderConfig, ProviderError, provider_from_config


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check DeepSeek settings without exposing the API key")
    parser.add_argument("--live", action="store_true", help="make one billable synthetic API request (no files or agents)")
    args = parser.parse_args(argv)
    try:
        config = ProviderConfig.from_env(profile="deepseek")
    except ValueError:
        print("DeepSeek configuration is incomplete. Set DEEPSEEK_API_KEY in .env and check docs/DEEPSEEK.md.")
        return 1
    print(f"DeepSeek configured: model={config.model}, endpoint={config.endpoint}, thinking={config.thinking}.")
    if not args.live:
        print("Configuration only; no API request was made. Add --live for one synthetic billable check.")
        return 0
    config = config.model_copy(update={"max_output_tokens": min(config.max_output_tokens, 128)})
    meter = MeteredProvider(provider_from_config(config), config)
    try:
        response = meter.complete(CompletionRequest(
            agent="analyst", system_prompt='Return exactly one JSON object: {"ok": true}.',
            user_payload={"text": "Synthetic connectivity check. Return the requested JSON object."},
        ))
        if json.loads(response.content).get("ok") is not True:
            print("DeepSeek replied, but the synthetic response did not pass validation.")
            return 1
    except (ProviderError, ValueError) as error:
        detail = f"{error.code}: {error}" if isinstance(error, ProviderError) else "invalid_json"
        print(f"DeepSeek check failed: {detail}.")
        return 1
    print(f"API check passed. Input tokens: {response.prompt_tokens}; output tokens: {response.completion_tokens}; "
          f"estimated USD: {meter.stats.cost_usd}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
