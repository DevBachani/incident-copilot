"""Pinned evaluation model: waits and retries, never switches model, never hides a failure."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import run_eval
from run_baseline import score_first_alert_constant

from incident_copilot.llm import router as router_module
from incident_copilot.llm.router import DailyLimitError, LLMError, LLMRouter, _retry_after

MODEL = "groq/pinned"
OK = SimpleNamespace(usage=SimpleNamespace(total_tokens=10), choices=[])


class RateLimitError(Exception):
    status_code = 429


class BadRequestError(Exception):
    status_code = 400


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], list[str], list[float]]:
    """(scripted replies, models called, waits)"""
    script: list[Any] = []
    called: list[str] = []
    waits: list[float] = []

    def completion(model: str, **_: Any) -> Any:
        called.append(model)
        reply = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(router_module.litellm, "completion", completion)
    monkeypatch.setattr(router_module.time, "sleep", waits.append)
    return script, called, waits


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("Please try again in 7.5s. Need more", 8.5),
        ("Please try again in 1m2.5s.", 63.5),
        ("Please try again in 150ms.", 1.15),
        ("no hint", 20.0),
    ],
)
def test_waits_as_long_as_the_provider_asks(text: str, seconds: float) -> None:
    assert _retry_after(text, default=20.0) == pytest.approx(seconds)


def test_limit_is_waited_out_on_the_same_model(llm: Any) -> None:
    script, called, waits = llm
    script += [RateLimitError("try again in 30s"), RateLimitError("try again in 5s"), OK]
    router = LLMRouter(pinned_model=MODEL)
    assert router.complete([], tier="small") is OK
    assert called == [MODEL] * 3
    assert waits == [31.0, 6.0]
    assert router.retries == {"rate_limit": 2}


@pytest.mark.parametrize(
    "error",
    [RateLimitError("try again in 60s"), BadRequestError("Parsing failed"), BadRequestError("bad")],
)
def test_gives_up_with_an_error_and_never_falls_back(llm: Any, error: Exception) -> None:
    script, called, _ = llm
    script.append(error)
    with pytest.raises(LLMError):
        LLMRouter(pinned_model=MODEL).complete([], tier="large")
    assert set(called) == {MODEL}


def test_daily_limit_pauses_instead_of_failing_runs(llm: Any) -> None:
    script, _, _ = llm
    script.append(RateLimitError("Limit reached on tokens per day (TPD), try again in 9m"))
    with pytest.raises(DailyLimitError):
        LLMRouter(pinned_model=MODEL).complete([])


def test_failed_run_is_kept_and_scored_as_wrong(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    def fail(*_: Any, **__: Any) -> Any:
        raise LLMError("no answer")

    monkeypatch.setattr(run_eval, "diagnose", fail)
    monkeypatch.setattr(run_eval, "FAILURES", tmp_path / "failures.jsonl")
    store = SimpleNamespace(
        scenario_id="payment-errors-01",
        investigated_at=1.0,
        calls=0,
        misses=0,
        miss_rate=0.0,
        alert_input=dict,
    )
    memory = SimpleNamespace(reset=lambda: None, assert_unchanged=lambda: None)
    run = run_eval._one_run(store, None, memory, use_traces=False)  # type: ignore[arg-type]
    assert run["failed"] and not run["service_top1"] and "no answer" in run["error"]
    totals = run_eval.aggregate({"payment-errors-01": [run]})
    assert totals["runs"] == 1 and totals["failed_runs"] == 1
    assert "no answer" in (tmp_path / "failures.jsonl").read_text()


def test_constant_type_baseline() -> None:
    alerts = [{"service": "payment"}, {"service": "checkout"}]
    truth = {"root_cause_service": "payment", "root_cause_category": "application_error"}
    assert score_first_alert_constant(alerts, truth)["top1"]
    assert not score_first_alert_constant(alerts, truth | {"root_cause_category": "x"})["top1"]
    assert not score_first_alert_constant([], truth)["top1"]
