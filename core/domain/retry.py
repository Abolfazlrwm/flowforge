"""Retry policy and backoff, pure domain logic (no Django imports).

A task's retry behaviour is described by a :class:`RetryPolicy`, read from the
task's ``config["retry"]`` block by :func:`get_retry_policy`. Keeping this in the
domain layer (zero Django) means the policy and its backoff math are testable
with plain values, and the scheduler/reaper can import it without dragging in the
ORM.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from core.domain.errors import InvariantViolationError


@dataclass(frozen=True)
class RetryPolicy:
    """How many times, and how slowly, a failing task may be retried.

    Attributes:
        max_attempts: Total attempts allowed (first attempt + retries). Must be >= 1.
        base_seconds: Scale of the backoff curve at index one. The first task
            attempt has no retry delay. Its first retry uses index two (twice
            the base, before the cap and optional jitter).
        max_seconds: Upper bound on the delay; the exponential growth is capped here.
        jitter: When true, the delay is multiplied by a uniform random factor in
            ``[0, 1]`` (full jitter) so many failing tasks do not all retry in
            lockstep and stampede the broker.
    """

    max_attempts: int = 3
    base_seconds: float = 1.0
    max_seconds: float = 60.0
    jitter: bool = True

    def __post_init__(self) -> None:
        """Validate the policy values."""
        if self.max_attempts < 1:
            raise InvariantViolationError(f"max_attempts must be >= 1, got {self.max_attempts}")
        if not math.isfinite(self.base_seconds):
            raise InvariantViolationError("base_seconds must be finite")
        if not math.isfinite(self.max_seconds):
            raise InvariantViolationError("max_seconds must be finite")
        if self.base_seconds < 0:
            raise InvariantViolationError(f"base_seconds must be >= 0, got {self.base_seconds}")
        if self.max_seconds < self.base_seconds:
            raise InvariantViolationError(
                f"max_seconds ({self.max_seconds}) must be >= base_seconds ({self.base_seconds})"
            )


#: Used when a task definition says nothing about retries.
DEFAULT_RETRY_POLICY = RetryPolicy()

#: Backoff for *connection* retries, used by the worker and the publisher when the
#: broker goes away. The arithmetic is the same exponential-with-jitter curve as a
#: task retry, applied to reconnecting rather than re-executing, so it reuses
#: :func:`calculate_backoff` instead of growing a second implementation.
#:
#: ``max_attempts`` is meaningless here (a connection retries forever until the
#: process is told to stop) and is set to 1 so the dataclass invariant holds.
CONNECTION_BACKOFF = RetryPolicy(max_attempts=1, base_seconds=0.5, max_seconds=30.0, jitter=True)


# A task attempt is stored in a PositiveIntegerField. No timestamp pair can
# span more than the datetime range; the actual due date is checked at runtime.
_MAX_TASK_ATTEMPTS = 2_147_483_647
_DATETIME_SPAN = (datetime.max - datetime.min).total_seconds()


def _attempts(value: object) -> int:
    """Read an integer budget without truncating fractions or treating True as one."""
    message = "max_attempts must be an integer"
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise InvariantViolationError(message)
    if isinstance(value, float) and not value.is_integer():
        raise InvariantViolationError(message)
    try:
        attempts = int(value)
    except ValueError:
        raise InvariantViolationError(message) from None
    if not 1 <= attempts <= _MAX_TASK_ATTEMPTS:
        raise InvariantViolationError(f"max_attempts must be between 1 and {_MAX_TASK_ATTEMPTS}")
    return attempts


def _seconds(key: str, value: object) -> float:
    """Accept numbers and numeric strings; RetryPolicy checks finiteness and bounds."""
    message = f"{key} must be a number"
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise InvariantViolationError(message)
    try:
        seconds = float(value)
    except (ValueError, OverflowError):
        raise InvariantViolationError(message) from None
    if seconds >= _DATETIME_SPAN:
        raise InvariantViolationError(f"{key} exceeds the timestamp range")
    return seconds


def _jitter(value: object) -> bool:
    """Decode explicit flags, never the truthiness of a non-empty string."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        flag = value.strip().casefold()
        if flag in ("true", "1"):
            return True
        if flag in ("false", "0"):
            return False
    raise InvariantViolationError("jitter must be true, false, 1 or 0")


def get_retry_policy(config: Mapping[str, Any] | None) -> RetryPolicy:
    """Read the retry policy out of a task's ``config`` mapping.

    The domain layer stays Django-free, so this takes the config dict directly
    rather than a ``Task`` model. Missing and non-mapping ``retry`` blocks use
    :data:`DEFAULT_RETRY_POLICY`. Unknown keys are ignored. Reading a numeric
    string or an explicit boolean flag never modifies the handler's input.

    Raises:
        InvariantViolationError: if a recognised setting is invalid.
    """
    if not config:
        return DEFAULT_RETRY_POLICY
    retry = config.get("retry")
    if not isinstance(retry, Mapping):
        return DEFAULT_RETRY_POLICY
    defaults = DEFAULT_RETRY_POLICY
    return RetryPolicy(
        max_attempts=_attempts(retry.get("max_attempts", defaults.max_attempts)),
        base_seconds=_seconds("base_seconds", retry.get("base_seconds", defaults.base_seconds)),
        max_seconds=_seconds("max_seconds", retry.get("max_seconds", defaults.max_seconds)),
        jitter=_jitter(retry.get("jitter", defaults.jitter)),
    )


def calculate_backoff(
    *,
    attempt: int,
    policy: RetryPolicy,
    rng: random.Random | None = None,
) -> float:
    """Seconds to wait before the given attempt may start.

    ``attempt`` is the attempt number about to begin (1-based). The delay is
    ``min(base * 2**(attempt-1), max)`` — exponential growth capped at ``max`` — and,
    with jitter enabled, multiplied by a uniform random factor in ``[0, 1]`` so
    failing tasks do not all retry simultaneously.

    Raises:
        InvariantViolationError: if ``attempt`` is not positive.
    """
    if attempt < 1:
        raise InvariantViolationError(f"attempt must be >= 1, got {attempt}")
    # Connection retries have no attempt limit. Scale the float directly so
    # even a long outage never builds or converts a huge integer multiplier.
    try:
        raw = min(math.ldexp(policy.base_seconds, attempt - 1), policy.max_seconds)
    except OverflowError:
        # Both policy values are finite, so an overflow is beyond the cap.
        raw = policy.max_seconds
    if not policy.jitter:
        return raw
    # Jitter only needs to be unpredictable enough to spread retries out; it is
    # not a security control, so a non-cryptographic PRNG is the right tool.
    # (The annotation says only the test id: bandit reads a trailing comment as
    # more test names and warns about each word it does not recognise.)
    rng = rng or random.Random()  # noqa: S311  # nosec B311
    return rng.uniform(0.0, raw)
