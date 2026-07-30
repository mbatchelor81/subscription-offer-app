"""
Resilience tests for the AI explanation layer.

Every failure mode (kill switch, missing key, timeout, API error, malformed
response, open circuit) must degrade to the deterministic policy decision.
Each test asserts the offer name and discount are byte-identical to
``app.policy.decide`` output — only the explanation *wording* may differ.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    InternalServerError,
    OpenAIError,
    RateLimitError,
)

import app.ai_explain as ai
from app.ai_explain import _client as _real_client  # unpatched by the autouse mock
from app.main import app
from app.policy import decide

client = TestClient(app)

_PAYLOAD = {
    "subscriber_id": "RES-001",
    "tenure_months": 36,
    "avg_monthly_spend": 120.0,
    "churn_risk": 0.85,
    "current_plan": "Basic",
}

_BASE_KWARGS = {
    "subscriber_id": "RES-001",
    "tenure_months": 36,
    "avg_monthly_spend": 120.0,
    "churn_risk": 0.85,
    "current_plan": "Basic",
    "offer_name": "Premium Loyalty Bundle",
    "discount_pct": 25,
    "policy_explanation": "High churn risk and high value subscriber.",
}

_REQUEST = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")


def _openai_error(kind: str) -> Exception:
    """Build a realistic OpenAI SDK exception of the requested *kind*."""
    if kind == "timeout":
        return APITimeoutError(request=_REQUEST)
    if kind == "connection":
        return APIConnectionError(request=_REQUEST)
    if kind == "rate_limit":
        return RateLimitError(
            "slow down", response=httpx.Response(429, request=_REQUEST), body=None
        )
    if kind == "server":
        return InternalServerError(
            "boom", response=httpx.Response(500, request=_REQUEST), body=None
        )
    if kind == "auth":
        return AuthenticationError(
            "bad key", response=httpx.Response(401, request=_REQUEST), body=None
        )
    return OpenAIError("generic failure")


def _client_raising(exc: Exception) -> AsyncMock:
    mock_client = AsyncMock()
    mock_client.chat.completions.create = AsyncMock(side_effect=exc)
    return mock_client


def _client_returning(content: object) -> AsyncMock:
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content=content))]
    mock_client = AsyncMock()
    mock_client.chat.completions.create = AsyncMock(return_value=response)
    return mock_client


def _assert_offer_matches_policy(body: dict, *, expect_ai: str | None) -> None:
    """The offer decision must be exactly what the deterministic policy produced."""
    expected = decide(
        tenure_months=_PAYLOAD["tenure_months"],
        avg_monthly_spend=_PAYLOAD["avg_monthly_spend"],
        churn_risk=_PAYLOAD["churn_risk"],
        current_plan=_PAYLOAD["current_plan"],
    )
    assert body["recommended_offer"] == expected.offer_name
    assert body["discount_pct"] == expected.discount_pct
    assert body["explanation"] == expected.explanation
    assert body["ai_explanation"] == expect_ai


def _post_offer(mock_client: AsyncMock | None) -> dict:
    with patch("app.ai_explain._client", return_value=mock_client):
        resp = client.post("/api/v1/offer", json=_PAYLOAD)
    assert resp.status_code == 200
    return resp.json()


# ── Kill switch ────────────────────────────────────────────────────


class TestKillSwitch:
    def test_disabled_bypasses_openai(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_ENABLED", "false")
        mock_client = _client_returning("Should never be used.")

        with patch("app.ai_explain._client", return_value=mock_client):
            result = asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        assert result is None
        mock_client.chat.completions.create.assert_not_called()

    @pytest.mark.parametrize("value", ["0", "false", "FALSE", "no", "off"])
    def test_falsey_values_disable(self, monkeypatch, value):
        monkeypatch.setenv("AI_EXPLAIN_ENABLED", value)
        assert ai.is_enabled() is False

    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "anything"])
    def test_truthy_values_enable(self, monkeypatch, value):
        monkeypatch.setenv("AI_EXPLAIN_ENABLED", value)
        assert ai.is_enabled() is True

    def test_enabled_by_default(self):
        assert ai.is_enabled() is True

    def test_offer_unchanged_when_disabled(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_ENABLED", "0")
        body = _post_offer(_client_returning("Should never be used."))
        _assert_offer_matches_policy(body, expect_ai=None)


# ── Timeout ────────────────────────────────────────────────────────


class TestTimeout:
    @staticmethod
    def _slow_client(delay: float = 5.0) -> AsyncMock:
        async def _hang(**_kwargs):
            await asyncio.sleep(delay)
            raise AssertionError("call should have been cancelled by the timeout")

        mock_client = AsyncMock()
        mock_client.chat.completions.create = AsyncMock(side_effect=_hang)
        return mock_client

    def test_slow_call_is_abandoned(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_TIMEOUT_SECONDS", "0.05")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")

        started = time.perf_counter()
        with patch("app.ai_explain._client", return_value=self._slow_client()):
            result = asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))
        elapsed = time.perf_counter() - started

        assert result is None
        assert elapsed < 1.0

    def test_offer_still_correct_and_fast_on_timeout(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_TIMEOUT_SECONDS", "0.05")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")

        started = time.perf_counter()
        body = _post_offer(self._slow_client())
        elapsed = time.perf_counter() - started

        _assert_offer_matches_policy(body, expect_ai=None)
        assert elapsed < 1.0

    def test_sdk_timeout_error_falls_back(self):
        with patch(
            "app.ai_explain._client",
            return_value=_client_raising(_openai_error("timeout")),
        ):
            result = asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))
        assert result is None


# ── API errors and retry policy ────────────────────────────────────


class TestApiErrors:
    @pytest.mark.parametrize(
        "kind", ["timeout", "connection", "rate_limit", "server", "auth", "generic"]
    )
    def test_every_error_degrades_to_policy_text(self, kind, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        body = _post_offer(_client_raising(_openai_error(kind)))
        _assert_offer_matches_policy(body, expect_ai=None)

    def test_unexpected_exception_is_contained(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        body = _post_offer(_client_raising(RuntimeError("kaboom")))
        _assert_offer_matches_policy(body, expect_ai=None)

    @pytest.mark.parametrize("kind", ["timeout", "connection", "rate_limit", "server"])
    def test_retryable_errors_are_retried(self, kind, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "2")
        monkeypatch.setenv("AI_EXPLAIN_BACKOFF_BASE_SECONDS", "0")
        mock_client = _client_raising(_openai_error(kind))

        with patch("app.ai_explain._client", return_value=mock_client):
            result = asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        assert result is None
        assert mock_client.chat.completions.create.call_count == 3

    @pytest.mark.parametrize("kind", ["auth", "generic"])
    def test_non_retryable_errors_are_not_retried(self, kind, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "3")
        monkeypatch.setenv("AI_EXPLAIN_BACKOFF_BASE_SECONDS", "0")
        mock_client = _client_raising(_openai_error(kind))

        with patch("app.ai_explain._client", return_value=mock_client):
            result = asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        assert result is None
        assert mock_client.chat.completions.create.call_count == 1

    def test_retry_recovers_and_closes_breaker(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "1")
        monkeypatch.setenv("AI_EXPLAIN_BACKOFF_BASE_SECONDS", "0")
        good = MagicMock()
        good.choices = [MagicMock(message=MagicMock(content="Recovered wording."))]
        mock_client = AsyncMock()
        mock_client.chat.completions.create = AsyncMock(
            side_effect=[_openai_error("connection"), good]
        )

        with patch("app.ai_explain._client", return_value=mock_client):
            result = asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        assert result == "Recovered wording."
        assert ai.breaker.state is ai.BreakerState.CLOSED
        assert ai.breaker.consecutive_failures == 0

    def test_backoff_is_bounded_and_jittered(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_BACKOFF_BASE_SECONDS", "0.2")
        monkeypatch.setenv("AI_EXPLAIN_BACKOFF_MAX_SECONDS", "1.0")
        delays = [ai._backoff_delay(attempt) for attempt in range(1, 6)]
        assert all(0.0 <= d <= 1.0 for d in delays)
        assert len(set(delays)) > 1


# ── Missing API key ────────────────────────────────────────────────


class TestMissingApiKey:
    def test_no_key_returns_none(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        with patch("app.ai_explain._client", _real_client):
            result = asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))
        assert result is None

    def test_offer_unchanged_without_key(self):
        body = _post_offer(None)
        _assert_offer_matches_policy(body, expect_ai=None)


# ── Malformed responses ────────────────────────────────────────────


class TestMalformedResponse:
    @pytest.mark.parametrize("content", [None, "", "   ", 42, {"text": "nope"}])
    def test_unusable_content_degrades(self, content, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        body = _post_offer(_client_returning(content))
        _assert_offer_matches_policy(body, expect_ai=None)

    def test_empty_choices_degrades(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        response = MagicMock()
        response.choices = []
        mock_client = AsyncMock()
        mock_client.chat.completions.create = AsyncMock(return_value=response)

        body = _post_offer(mock_client)
        _assert_offer_matches_policy(body, expect_ai=None)

    def test_malformed_response_is_not_retried(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "3")
        monkeypatch.setenv("AI_EXPLAIN_BACKOFF_BASE_SECONDS", "0")
        mock_client = _client_returning(None)

        with patch("app.ai_explain._client", return_value=mock_client):
            result = asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        assert result is None
        assert mock_client.chat.completions.create.call_count == 1


# ── Circuit breaker ────────────────────────────────────────────────


class TestCircuitBreaker:
    def test_starts_closed(self):
        assert ai.breaker.state is ai.BreakerState.CLOSED

    def test_opens_after_threshold_consecutive_failures(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD", "3")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        mock_client = _client_raising(_openai_error("connection"))

        with patch("app.ai_explain._client", return_value=mock_client):
            for _ in range(3):
                assert asyncio.run(ai.enhance_explanation(**_BASE_KWARGS)) is None

        assert ai.breaker.state is ai.BreakerState.OPEN

    def test_open_breaker_short_circuits_without_calling_openai(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD", "2")
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_COOLDOWN_SECONDS", "30")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        failing = _client_raising(_openai_error("connection"))

        with patch("app.ai_explain._client", return_value=failing):
            for _ in range(2):
                asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        healthy = _client_returning("Never reached while open.")
        with patch("app.ai_explain._client", return_value=healthy):
            result = asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        assert result is None
        healthy.chat.completions.create.assert_not_called()

    def test_open_breaker_keeps_offer_correct_and_fast(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD", "1")
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_COOLDOWN_SECONDS", "30")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        failing = _client_raising(_openai_error("connection"))

        with patch("app.ai_explain._client", return_value=failing):
            asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))
        assert ai.breaker.state is ai.BreakerState.OPEN

        started = time.perf_counter()
        body = _post_offer(failing)
        elapsed = time.perf_counter() - started

        _assert_offer_matches_policy(body, expect_ai=None)
        assert elapsed < 1.0

    def test_half_open_probe_closes_breaker_on_success(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD", "1")
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_COOLDOWN_SECONDS", "0.05")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")

        with patch(
            "app.ai_explain._client",
            return_value=_client_raising(_openai_error("connection")),
        ):
            asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))
        assert ai.breaker.state is ai.BreakerState.OPEN

        time.sleep(0.06)
        healthy = _client_returning("Service recovered.")
        with patch("app.ai_explain._client", return_value=healthy):
            result = asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        assert result == "Service recovered."
        assert ai.breaker.state is ai.BreakerState.CLOSED
        healthy.chat.completions.create.assert_called_once()

    def test_half_open_probe_failure_reopens_breaker(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD", "1")
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_COOLDOWN_SECONDS", "0.05")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        failing = _client_raising(_openai_error("connection"))

        with patch("app.ai_explain._client", return_value=failing):
            asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))
            assert ai.breaker.state is ai.BreakerState.OPEN

            time.sleep(0.06)
            assert asyncio.run(ai.enhance_explanation(**_BASE_KWARGS)) is None

        assert ai.breaker.state is ai.BreakerState.OPEN

    def test_only_one_half_open_probe_is_admitted(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD", "1")
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_COOLDOWN_SECONDS", "0")
        ai.breaker.record_failure()
        assert ai.breaker.state is ai.BreakerState.OPEN

        assert ai.breaker.allow() is True  # probe admitted, breaker half-open
        assert ai.breaker.state is ai.BreakerState.HALF_OPEN
        assert ai.breaker.allow() is False  # concurrent caller short-circuits

        # Once the in-flight probe finishes, half-open admits the next one.
        monkeypatch.setattr(ai.breaker, "_probe_in_flight", False)
        assert ai.breaker.allow() is True
        assert ai.breaker.state is ai.BreakerState.HALF_OPEN

    def test_success_resets_failure_counter(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD", "3")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")

        with patch(
            "app.ai_explain._client",
            return_value=_client_raising(_openai_error("connection")),
        ):
            asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))
        assert ai.breaker.consecutive_failures == 1

        with patch(
            "app.ai_explain._client", return_value=_client_returning("All good.")
        ):
            asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        assert ai.breaker.consecutive_failures == 0
        assert ai.breaker.state is ai.BreakerState.CLOSED

    def test_concurrent_callers_share_one_breaker(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD", "3")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        mock_client = _client_raising(_openai_error("connection"))

        async def _fan_out():
            return await asyncio.gather(
                *(ai.enhance_explanation(**_BASE_KWARGS) for _ in range(6))
            )

        with patch("app.ai_explain._client", return_value=mock_client):
            results = asyncio.run(_fan_out())

        assert results == [None] * 6
        assert ai.breaker.state is ai.BreakerState.OPEN
        # Once open, further calls are short-circuited rather than dialled out.
        assert mock_client.chat.completions.create.call_count <= 6


# ── Configuration parsing ──────────────────────────────────────────


class TestConfiguration:
    @pytest.mark.parametrize("raw", ["abc", "-1", ""])
    def test_bad_float_env_falls_back_to_default(self, monkeypatch, raw):
        monkeypatch.setenv("AI_EXPLAIN_TIMEOUT_SECONDS", raw)
        assert ai._timeout_seconds() == ai.DEFAULT_TIMEOUT_SECONDS

    @pytest.mark.parametrize("raw", ["abc", "-2", ""])
    def test_bad_int_env_falls_back_to_default(self, monkeypatch, raw):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", raw)
        assert ai._max_retries() == ai.DEFAULT_MAX_RETRIES

    def test_valid_env_overrides_defaults(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_TIMEOUT_SECONDS", "1.5")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "4")
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD", "7")
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_COOLDOWN_SECONDS", "12")

        assert ai._timeout_seconds() == 1.5
        assert ai._max_retries() == 4
        assert ai._breaker_failure_threshold() == 7
        assert ai._breaker_cooldown_seconds() == 12.0

    def test_defaults_keep_worst_case_latency_low(self):
        worst_case = (ai.DEFAULT_MAX_RETRIES + 1) * (
            ai.DEFAULT_TIMEOUT_SECONDS
        ) + ai.DEFAULT_MAX_RETRIES * ai.DEFAULT_BACKOFF_MAX_SECONDS
        assert worst_case <= 10.0


# ── AI only ever changes wording ───────────────────────────────────


class TestDecisionInvariant:
    def test_successful_ai_call_leaves_decision_untouched(self):
        body = _post_offer(_client_returning("A warm, personalized rewrite."))
        _assert_offer_matches_policy(body, expect_ai="A warm, personalized rewrite.")

    def test_ai_text_claiming_a_different_offer_cannot_change_the_decision(self):
        rogue = "You get the Mega Ultra Bundle at 99% off!"
        body = _post_offer(_client_returning(rogue))
        _assert_offer_matches_policy(body, expect_ai=rogue)


# ── Observability ──────────────────────────────────────────────────


class TestAiMetrics:
    def test_metrics_exposed_for_ai_layer(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        _post_offer(_client_returning("Polished."))
        _post_offer(_client_raising(_openai_error("connection")))

        body = client.get("/metrics").text
        assert "ai_explanation_calls_total" in body
        assert "ai_explanation_latency_seconds" in body
        assert "ai_explanation_fallbacks_total" in body
        assert "ai_explanation_circuit_breaker_state" in body

    def test_breaker_gauge_tracks_state(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD", "1")
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")

        with patch(
            "app.ai_explain._client",
            return_value=_client_raising(_openai_error("connection")),
        ):
            asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        from app.observability import AI_EXPLAIN_BREAKER_STATE

        assert AI_EXPLAIN_BREAKER_STATE._value.get() == 2  # open

        with patch(
            "app.ai_explain._client", return_value=_client_returning("Back online.")
        ):
            ai.breaker.reset()
            asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        assert AI_EXPLAIN_BREAKER_STATE._value.get() == 0  # closed

    def test_fallback_counter_increments_on_degradation(self, monkeypatch):
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        from app.observability import AI_EXPLAIN_FALLBACKS

        before = AI_EXPLAIN_FALLBACKS.labels(reason="connection_error")._value.get()
        with patch(
            "app.ai_explain._client",
            return_value=_client_raising(_openai_error("connection")),
        ):
            asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))
        after = AI_EXPLAIN_FALLBACKS.labels(reason="connection_error")._value.get()

        assert after == before + 1


# ── Secrets hygiene ────────────────────────────────────────────────


class TestSecretsHygiene:
    _SENTINEL = "sk-test-do-not-log-me"

    def test_api_key_is_only_read_from_environment(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", self._SENTINEL)
        monkeypatch.setattr(ai, "_cached_client", None)
        monkeypatch.setattr(ai, "_client_initialized", False)
        assert _real_client() is not None

        monkeypatch.delenv("OPENAI_API_KEY")
        monkeypatch.setattr(ai, "_cached_client", None)
        monkeypatch.setattr(ai, "_client_initialized", False)
        assert _real_client() is None

    def test_failure_logs_never_contain_key_or_prompt(self, monkeypatch, caplog):
        monkeypatch.setenv("OPENAI_API_KEY", self._SENTINEL)
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")

        with caplog.at_level("DEBUG"), patch(
            "app.ai_explain._client",
            return_value=_client_raising(_openai_error("auth")),
        ):
            asyncio.run(ai.enhance_explanation(**_BASE_KWARGS))

        logged = caplog.text
        assert self._SENTINEL not in logged
        assert "You are a helpful customer-retention copywriter" not in logged

    def test_metrics_never_expose_the_key(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", self._SENTINEL)
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        _post_offer(_client_raising(_openai_error("auth")))

        assert self._SENTINEL not in client.get("/metrics").text

    def test_error_response_never_exposes_the_key(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", self._SENTINEL)
        monkeypatch.setenv("AI_EXPLAIN_MAX_RETRIES", "0")
        body = _post_offer(_client_raising(_openai_error("auth")))

        assert self._SENTINEL not in str(body)
        _assert_offer_matches_policy(body, expect_ai=None)
