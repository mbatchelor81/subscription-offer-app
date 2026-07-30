"""
AI-enhanced explanation layer.

Takes the deterministic policy decision and subscriber context, then asks
OpenAI to rewrite the explanation in a polished, personalized tone.

This module is *augmentation only* — it never changes the offer or discount.
It is also *never on the critical path for correctness*: every failure mode
(kill switch, missing API key, timeout, API error, malformed response, open
circuit) degrades to ``None``, which makes the caller serve the deterministic
``policy_explanation`` unchanged. Nothing in here raises into the request path.

Resilience is layered:

1. Kill switch (``AI_EXPLAIN_ENABLED``) — bypasses OpenAI entirely.
2. Per-attempt timeout (``AI_EXPLAIN_TIMEOUT_SECONDS``).
3. Bounded retries with full-jitter backoff, for retryable errors only.
4. Circuit breaker — after ``AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD`` consecutive
   failures the breaker opens and calls short-circuit for
   ``AI_EXPLAIN_BREAKER_COOLDOWN_SECONDS``, then a single half-open probe
   decides whether to close again.
"""

from __future__ import annotations

import asyncio
import os
import random
import threading
import time
from enum import Enum
from typing import Any

import structlog
from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    InternalServerError,
    OpenAIError,
    RateLimitError,
)

from app.observability import (
    AI_EXPLAIN_BREAKER_STATE,
    AI_EXPLAIN_CALLS,
    AI_EXPLAIN_FALLBACKS,
    AI_EXPLAIN_LATENCY,
)

logger = structlog.stdlib.get_logger(__name__)

_SYSTEM_PROMPT = (
    "You are a helpful customer-retention copywriter for a telecom company. "
    "You will receive a JSON object with subscriber attributes and the "
    "deterministic offer decision (offer name, discount percentage, and a "
    "plain policy explanation). Your job is to rewrite ONLY the explanation "
    "text so it sounds polished, warm, and personalized — as if a caring "
    "account manager wrote it. "
    "Rules:\n"
    "- Do NOT change the offer name or discount amount.\n"
    "- Do NOT invent new offers, promotions, or promises.\n"
    "- Keep the rewrite to 2–3 concise sentences.\n"
    "- Reference the subscriber's specific attributes (tenure, spend, etc.) "
    "to make it feel personal.\n"
    "- Return ONLY the rewritten explanation text, no extra formatting."
)

_MODEL = "gpt-5-mini-2025-08-07"

# ---------------------------------------------------------------------------
# Configuration (read per call so operators can flip values without a rebuild)
# ---------------------------------------------------------------------------
DEFAULT_TIMEOUT_SECONDS = 3.0
DEFAULT_MAX_RETRIES = 1
DEFAULT_BACKOFF_BASE_SECONDS = 0.2
DEFAULT_BACKOFF_MAX_SECONDS = 1.0
DEFAULT_BREAKER_FAILURE_THRESHOLD = 5
DEFAULT_BREAKER_COOLDOWN_SECONDS = 30.0

_FALSEY = frozenset({"0", "false", "no", "off"})


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("ai_explain_invalid_env", env_var=name, using_default=default)
        return default
    if value < minimum:
        logger.warning("ai_explain_invalid_env", env_var=name, using_default=default)
        return default
    return value


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("ai_explain_invalid_env", env_var=name, using_default=default)
        return default
    if value < minimum:
        logger.warning("ai_explain_invalid_env", env_var=name, using_default=default)
        return default
    return value


def is_enabled() -> bool:
    """Return whether the AI explanation layer is enabled (kill switch)."""
    return os.getenv("AI_EXPLAIN_ENABLED", "true").strip().lower() not in _FALSEY


def _timeout_seconds() -> float:
    return _env_float(
        "AI_EXPLAIN_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS, minimum=0.001
    )


def _max_retries() -> int:
    return _env_int("AI_EXPLAIN_MAX_RETRIES", DEFAULT_MAX_RETRIES)


def _backoff_delay(attempt: int) -> float:
    """Full-jitter exponential backoff for *attempt* (1-based)."""
    base = _env_float(
        "AI_EXPLAIN_BACKOFF_BASE_SECONDS", DEFAULT_BACKOFF_BASE_SECONDS, minimum=0.0
    )
    ceiling = _env_float(
        "AI_EXPLAIN_BACKOFF_MAX_SECONDS", DEFAULT_BACKOFF_MAX_SECONDS, minimum=0.0
    )
    return random.uniform(0.0, min(base * (2 ** (attempt - 1)), ceiling))


def _breaker_failure_threshold() -> int:
    return _env_int(
        "AI_EXPLAIN_BREAKER_FAILURE_THRESHOLD",
        DEFAULT_BREAKER_FAILURE_THRESHOLD,
        minimum=1,
    )


def _breaker_cooldown_seconds() -> float:
    return _env_float(
        "AI_EXPLAIN_BREAKER_COOLDOWN_SECONDS",
        DEFAULT_BREAKER_COOLDOWN_SECONDS,
        minimum=0.0,
    )


# ---------------------------------------------------------------------------
# Failure classification
# ---------------------------------------------------------------------------
class Reason(str, Enum):
    """Fixed vocabulary of metric label values and log reasons."""

    KILL_SWITCH = "kill_switch"
    MISSING_API_KEY = "missing_api_key"
    CIRCUIT_OPEN = "circuit_open"
    TIMEOUT = "timeout"
    CONNECTION_ERROR = "connection_error"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"
    AUTH_ERROR = "auth_error"
    API_ERROR = "api_error"
    MALFORMED_RESPONSE = "malformed_response"
    UNEXPECTED_ERROR = "unexpected_error"


_RETRYABLE: frozenset[Reason] = frozenset(
    {
        Reason.TIMEOUT,
        Reason.CONNECTION_ERROR,
        Reason.RATE_LIMITED,
        Reason.SERVER_ERROR,
    }
)


def _classify(exc: BaseException) -> Reason:
    """Map an exception raised by the OpenAI client to a :class:`Reason`."""
    if isinstance(exc, (APITimeoutError, asyncio.TimeoutError)):
        return Reason.TIMEOUT
    if isinstance(exc, APIConnectionError):
        return Reason.CONNECTION_ERROR
    if isinstance(exc, RateLimitError):
        return Reason.RATE_LIMITED
    if isinstance(exc, InternalServerError):
        return Reason.SERVER_ERROR
    if isinstance(exc, AuthenticationError):
        return Reason.AUTH_ERROR
    if isinstance(exc, OpenAIError):
        return Reason.API_ERROR
    return Reason.UNEXPECTED_ERROR


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------
class BreakerState(str, Enum):
    CLOSED = "closed"
    HALF_OPEN = "half_open"
    OPEN = "open"


_BREAKER_GAUGE_VALUES: dict[BreakerState, int] = {
    BreakerState.CLOSED: 0,
    BreakerState.HALF_OPEN: 1,
    BreakerState.OPEN: 2,
}


class CircuitBreaker:
    """Consecutive-failure circuit breaker.

    State is guarded by a :class:`threading.Lock` and never mutated across an
    ``await``, so it is safe for concurrent coroutines and worker threads
    sharing one process.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = BreakerState.CLOSED
        self._consecutive_failures = 0
        self._opened_at = 0.0
        self._probe_in_flight = False

    @property
    def state(self) -> BreakerState:
        with self._lock:
            return self._state

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._consecutive_failures

    def allow(self) -> bool:
        """Return True if a call may proceed, transitioning state as needed."""
        with self._lock:
            if self._state is BreakerState.OPEN:
                if time.monotonic() - self._opened_at < _breaker_cooldown_seconds():
                    return False
                # Cooldown elapsed → let exactly one probe through.
                self._set_state(BreakerState.HALF_OPEN)
                self._probe_in_flight = True
                return True
            if self._state is BreakerState.HALF_OPEN:
                if self._probe_in_flight:
                    return False
                self._probe_in_flight = True
                return True
            return True

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._probe_in_flight = False
            if self._state is not BreakerState.CLOSED:
                self._set_state(BreakerState.CLOSED)

    def record_failure(self) -> None:
        with self._lock:
            self._probe_in_flight = False
            if self._state is BreakerState.HALF_OPEN:
                # The probe failed → straight back to open for another cooldown.
                self._opened_at = time.monotonic()
                self._set_state(BreakerState.OPEN)
                return
            self._consecutive_failures += 1
            if (
                self._state is BreakerState.CLOSED
                and self._consecutive_failures >= _breaker_failure_threshold()
            ):
                self._opened_at = time.monotonic()
                self._set_state(BreakerState.OPEN)

    def reset(self) -> None:
        """Return the breaker to its initial closed state (used by tests)."""
        with self._lock:
            self._consecutive_failures = 0
            self._opened_at = 0.0
            self._probe_in_flight = False
            self._set_state(BreakerState.CLOSED)

    def _set_state(self, state: BreakerState) -> None:
        """Update state and publish the gauge. Caller must hold ``_lock``."""
        previous = self._state
        self._state = state
        AI_EXPLAIN_BREAKER_STATE.set(_BREAKER_GAUGE_VALUES[state])
        if previous is not state:
            logger.warning(
                "ai_explain_circuit_state_changed",
                previous_state=previous.value,
                new_state=state.value,
                consecutive_failures=self._consecutive_failures,
            )


breaker = CircuitBreaker()
AI_EXPLAIN_BREAKER_STATE.set(_BREAKER_GAUGE_VALUES[BreakerState.CLOSED])


# ---------------------------------------------------------------------------
# OpenAI client
# ---------------------------------------------------------------------------
_cached_client: AsyncOpenAI | None = None
_client_initialized: bool = False


def _client() -> AsyncOpenAI | None:
    """Return a singleton AsyncOpenAI client, or None if no API key is set.

    The key is only ever read from the process environment; it is never
    logged, echoed into metrics labels, or attached to spans.
    """
    global _cached_client, _client_initialized
    if not _client_initialized:
        key = os.getenv("OPENAI_API_KEY", "").strip()
        if key:
            _cached_client = AsyncOpenAI(
                api_key=key,
                timeout=_timeout_seconds(),
                max_retries=0,  # retries are handled here, with our own budget
            )
        _client_initialized = True
    return _cached_client


def _fallback(reason: Reason) -> None:
    AI_EXPLAIN_FALLBACKS.labels(reason=reason.value).inc()


def _extract_text(response: Any) -> str:
    """Pull the explanation text out of a chat completion response.

    Raises ``ValueError`` if the response does not have the expected shape or
    carries no usable text.
    """
    try:
        content = response.choices[0].message.content
    except (AttributeError, IndexError, KeyError, TypeError) as exc:
        raise ValueError("unexpected chat completion shape") from exc
    text = content.strip() if isinstance(content, str) else ""
    if not text:
        raise ValueError("chat completion carries no usable text")
    return text


async def enhance_explanation(
    *,
    subscriber_id: str,
    tenure_months: int,
    avg_monthly_spend: float,
    churn_risk: float,
    current_plan: str,
    offer_name: str,
    discount_pct: int,
    policy_explanation: str,
) -> str | None:
    """Return an AI-polished explanation, or ``None`` to use ``policy_explanation``.

    Never raises: every failure path degrades to ``None`` so the caller keeps
    serving the deterministic policy decision and explanation.
    """

    if not is_enabled():
        logger.info("ai_explain_disabled", subscriber_id=subscriber_id)
        _fallback(Reason.KILL_SWITCH)
        return None

    client = _client()
    if client is None:
        logger.info("ai_explain_no_api_key", subscriber_id=subscriber_id)
        _fallback(Reason.MISSING_API_KEY)
        return None

    if not breaker.allow():
        logger.warning(
            "ai_explain_circuit_open",
            subscriber_id=subscriber_id,
            breaker_state=breaker.state.value,
        )
        _fallback(Reason.CIRCUIT_OPEN)
        return None

    user_msg = (
        f"Subscriber: {subscriber_id}\n"
        f"Tenure: {tenure_months} months\n"
        f"Avg monthly spend: ${avg_monthly_spend:.2f}\n"
        f"Churn risk: {churn_risk:.0%}\n"
        f"Current plan: {current_plan}\n\n"
        f"Offer: {offer_name}\n"
        f"Discount: {discount_pct}%\n"
        f"Policy explanation: {policy_explanation}"
    )

    attempts = _max_retries() + 1
    timeout = _timeout_seconds()

    for attempt in range(1, attempts + 1):
        started = time.perf_counter()
        try:
            response = await asyncio.wait_for(
                client.chat.completions.create(
                    model=_MODEL,
                    max_completion_tokens=2048,
                    messages=[
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": user_msg},
                    ],
                ),
                timeout=timeout,
            )
            text = _extract_text(response)
        except ValueError:
            reason = Reason.MALFORMED_RESPONSE
        except Exception as exc:  # noqa: BLE001 — classified and degraded below
            reason = _classify(exc)
        else:
            AI_EXPLAIN_LATENCY.labels(outcome="success").observe(
                time.perf_counter() - started
            )
            AI_EXPLAIN_CALLS.labels(result="success", reason="ok").inc()
            breaker.record_success()
            return text

        AI_EXPLAIN_LATENCY.labels(outcome="failure").observe(
            time.perf_counter() - started
        )
        AI_EXPLAIN_CALLS.labels(result="failure", reason=reason.value).inc()

        retryable = reason in _RETRYABLE and attempt < attempts
        # Exception details are deliberately omitted: the OpenAI client can
        # echo request headers/bodies, which would leak the API key or prompt.
        logger.warning(
            "ai_explain_call_failed",
            subscriber_id=subscriber_id,
            reason=reason.value,
            attempt=attempt,
            max_attempts=attempts,
            will_retry=retryable,
        )
        if not retryable:
            break
        await asyncio.sleep(_backoff_delay(attempt))

    breaker.record_failure()
    _fallback(reason)
    return None
