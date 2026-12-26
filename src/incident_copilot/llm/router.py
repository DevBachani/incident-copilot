"""LiteLLM router with ordered provider fallback and simple budget tracking.

Order: Groq (primary) -> OpenRouter. On a rate-limit or provider error
we fall through to the next provider, so a single free-tier cap never stops a run.
Two tiers: 'small' (triage/summaries) and 'large' (hypotheses/report).
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any

import litellm

from ..config import get_settings


def _dbg(msg: str) -> None:
    if os.getenv("LLM_DEBUG"):
        print(f"[llm] {msg}", file=sys.stderr, flush=True)


# Wait out a per-minute rate limit on the SAME model before giving up on it.
# The 45s tier rides out Groq's 60s token-per-minute window, so a run throttles-and-
# waits (slow) instead of exhausting every provider and crashing. Keeps the run on one
# model (honest, stable) rather than collapsing to a weak fallback.
_RATE_LIMIT_WAITS = (8.0, 20.0, 45.0)

# Proactive pacing: after a Groq call, sleep so our sustained token rate stays under
# Groq's free per-minute cap. Prevents the 429s entirely (vs. reacting after they happen),
# so runs stay on one model and never exhaust the fallback.
_GROQ_TPM_BUDGET = 6000.0


class LLMError(RuntimeError):
    pass


class LLMRouter:
    def __init__(self) -> None:
        s = get_settings()
        # Gemini is dropped from the chain: its free tier has been persistently down
        # (503 / 45s timeouts) and only wastes fallback time. Chain: Groq -> OpenRouter.
        self.small = [s.groq_model, s.openrouter_model]
        # Large tier ends at the small Groq model so the agent still produces a report
        # when 120b and OpenRouter are exhausted.
        self.large = [s.groq_model_large, s.openrouter_model, s.groq_model]
        self.calls = 0
        self.tokens = 0
        self.last_model = ""
        self.calls_by_model: dict[str, int] = {}

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tier: str = "large",
        timeout: float = 45.0,
    ) -> Any:
        models = self.large if tier == "large" else self.small
        kwargs: dict[str, Any] = {"timeout": timeout, "num_retries": 0}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        last_err: Exception | None = None
        for model in models:
            for attempt in range(len(_RATE_LIMIT_WAITS) + 1):
                t0 = time.time()
                try:
                    resp = litellm.completion(model=model, messages=messages, **kwargs)
                except Exception as exc:  # noqa: BLE001 - litellm raises many provider types
                    last_err = exc
                    name = type(exc).__name__.lower()
                    code = getattr(exc, "status_code", None)
                    text = str(exc).lower()
                    is_rate = "ratelimit" in name or code == 429
                    # Transient server/network blips (Groq 5xx, dropped connections): one
                    # quick retry usually fixes them. Not Gemini's persistent 503 — that
                    # only gets the single retry, then we fall through to the next provider.
                    is_transient = (
                        code in (500, 502, 503, 504)
                        or "timeout" in name
                        or "connection" in text
                        or "10054" in text
                    )
                    # Model output quirks (bad tool-call JSON, hallucinated tool call) —
                    # a retry on the same model usually produces a valid response.
                    is_tool_fail = "tool_use_failed" in text or "called a tool" in text
                    _dbg(
                        f"{model} attempt{attempt} {type(exc).__name__} rate={is_rate} "
                        f"transient={is_transient} toolfail={is_tool_fail} "
                        f"in {time.time() - t0:.1f}s :: {str(exc)[:180]}"
                    )
                    if is_rate and attempt < len(_RATE_LIMIT_WAITS):
                        time.sleep(_RATE_LIMIT_WAITS[attempt])  # wait out the per-min cap
                        continue
                    if (is_transient or is_tool_fail) and attempt == 0:
                        time.sleep(2.0)  # one quick retry for a blip / model quirk
                        continue
                    break  # not a rate limit (or waits exhausted) — try the next provider
                self.calls += 1
                self.last_model = model
                self.calls_by_model[model] = self.calls_by_model.get(model, 0) + 1
                used = 0
                usage = getattr(resp, "usage", None)
                if usage is not None:
                    used = getattr(usage, "total_tokens", 0) or 0
                    self.tokens += used
                # Only the 120b model has the tight per-minute budget; 20b is fast + lenient.
                pace = used / _GROQ_TPM_BUDGET * 60.0 if ("120b" in model and used) else 0.0
                _dbg(f"{model} OK tokens={used} call={time.time() - t0:.1f}s pace={pace:.1f}s")
                if pace:
                    time.sleep(pace)  # keep sustained rate under Groq's per-minute budget
                return resp
        raise LLMError(f"all providers failed; last error: {last_err}")
