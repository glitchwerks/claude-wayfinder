"""Jev API client: env-sourced key, stdlib HTTP, typed Choice-response parse.

Secret safety: the API key is read from ``JEV_API_KEY`` only, never stored on
the instance (re-read at call time), and the class defines its own ``__repr__``. Error
messages are built from status codes / exception class names only, never from
upstream error bodies or request headers, and are raised outside any ``except``
block so both ``__cause__`` and ``__context__`` are None (no chained exception
can carry the key). Redirects are refused so the Authorization header is never
forwarded to another target, and only https endpoints are accepted.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

# PLACEHOLDER: the operator MUST confirm this endpoint against Jev's API docs
# before the real run. Override with the JEV_API_URL environment variable.
JEV_API_URL_DEFAULT = "https://api.jev.example/v1/classify"
KEY_ENV = "JEV_API_KEY"
URL_ENV = "JEV_API_URL"

_MAX_ATTEMPTS = 2
_BACKOFF_SECONDS = 0.5
# Upper bound on an honored ``Retry-After`` so a hostile/buggy header cannot
# stall the batch.
_RETRY_AFTER_CAP_SECONDS = 10.0


def _retry_after_delay(headers: object, default: float) -> float:
    """Return the 429 backoff: ``Retry-After`` seconds (capped), else ``default``.

    Only the delta-seconds form is honored; an HTTP-date, junk, or negative
    value falls back to ``default``.
    """
    try:
        value = float(headers.get("Retry-After"))  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        return default
    if not math.isfinite(value) or value < 0:
        return default
    return min(value, _RETRY_AFTER_CAP_SECONDS)


class MissingKeyError(RuntimeError):
    """``JEV_API_KEY`` is absent or empty."""


class InvalidKeyError(MissingKeyError):
    """``JEV_API_KEY`` contains characters that are illegal in an HTTP header.

    Subclasses :class:`MissingKeyError` so it aborts the run like a missing
    key. The message is constant: it never contains the key.
    """


class ApiError(RuntimeError):
    """HTTP/transport failure (after bounded retry for transient ones)."""


class MalformedResponse(ValueError):
    """The response was received but is not a valid typed Choice answer."""


@dataclass
class Prediction:
    """A validated Jev classification."""

    agent: str
    confidence: float
    probabilities: dict[str, float]
    raw: dict


@dataclass
class JevError:
    """A per-row failure record (used by the runner, not raised)."""

    corpus_id: int
    kind: str
    detail: str


def _check_key_header_safe(key: str) -> None:
    """Reject a key that cannot be sent in an ``Authorization`` header.

    CR/LF/control or non-ASCII characters make ``http.client`` raise a
    ``ValueError`` whose message embeds the whole header (the key). Checking
    first, outside any ``except`` block, keeps the key out of every message
    and leaves ``__cause__``/``__context__`` as None.
    """
    if not key.isascii() or any(ord(c) < 0x20 or ord(c) == 0x7F for c in key):
        raise InvalidKeyError(
            f"{KEY_ENV} contains characters that are invalid in an HTTP header"
        )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the Authorization header is never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None  # falls through to HTTPError(3xx) -> ApiError


_OPENER = urllib.request.build_opener(_NoRedirect)


class JevClient:
    """Minimal Jev Choice-question client."""

    def __init__(self, *, model: str, timeout: float = 10.0) -> None:
        key = os.environ.get(KEY_ENV)
        if not key:
            raise MissingKeyError(f"{KEY_ENV} is not set")
        _check_key_header_safe(key)
        self.model = model
        self.timeout = timeout
        self.url = os.environ.get(URL_ENV) or JEV_API_URL_DEFAULT
        if urllib.parse.urlparse(self.url).scheme != "https":
            raise ValueError(f"{URL_ENV} must be an https URL")
        # The key is deliberately NOT stored; it is re-read at call time.

    def __repr__(self) -> str:
        return f"JevClient(model={self.model!r}, timeout={self.timeout!r})"

    def classify(self, body: dict, valid_agents: set[str]) -> Prediction:
        """POST ``body`` and return the validated prediction.

        Raises:
            ApiError: transport/HTTP failure (5xx/429/timeout retried once; other
                4xx not).
            MalformedResponse: bad JSON shape or agent not in ``valid_agents``.
        """
        return _parse(self._post(body), valid_agents)

    def _post(self, body: dict) -> bytes:
        key = os.environ.get(KEY_ENV)
        if not key:
            raise MissingKeyError(f"{KEY_ENV} is not set")
        _check_key_header_safe(key)  # before any header is built
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            req = urllib.request.Request(
                self.url,
                data=json.dumps(body).encode(),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {key}",
                },
            )
            status: int | None = None
            detail = ""
            delay = _BACKOFF_SECONDS * attempt
            try:
                with _OPENER.open(req, timeout=self.timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                status = exc.code
                if status == 429:
                    delay = _retry_after_delay(exc.headers, delay)
                exc.close()  # release the socket
            except (
                urllib.error.URLError,
                TimeoutError,
                http.client.HTTPException,
                OSError,  # ssl.SSLError / ConnectionError / reset on read()
            ) as exc:
                detail = type(exc).__name__
            # Raise outside the except blocks so __context__ stays None.
            if status is not None and status < 500 and status != 429:
                raise ApiError(f"HTTP {status}")
            if status is not None:
                detail = f"HTTP {status}"
            if attempt == _MAX_ATTEMPTS:
                raise ApiError(f"{detail} after {attempt} attempts")
            time.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover


def _unit_number(value: object) -> float | None:
    """Return ``value`` as a finite float in [0, 1], or None otherwise."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)  # huge JSON ints overflow here
    except OverflowError:
        return None
    return number if math.isfinite(number) and 0.0 <= number <= 1.0 else None


def _parse(raw_bytes: bytes, valid_agents: set[str]) -> Prediction:
    """Validate a Choice response; messages never echo response content.

    ``probabilities`` is required: a missing or non-dict value is malformed.
    """
    try:
        raw = json.loads(raw_bytes)
    except (ValueError, RecursionError):  # deeply nested JSON raises RecursionError
        raw = None
    if raw is None:
        raise MalformedResponse("response is not valid JSON")
    if not isinstance(raw, dict):
        raise MalformedResponse("response is not a JSON object")
    agent = raw.get("choice")
    if not isinstance(agent, str) or not agent:
        raise MalformedResponse("missing 'choice'")
    confidence = _unit_number(raw.get("confidence"))
    if confidence is None:
        raise MalformedResponse("missing or invalid 'confidence'")
    if agent not in valid_agents:
        raise MalformedResponse("returned agent not in valid set")
    raw_probs = raw.get("probabilities")
    if not isinstance(raw_probs, dict):
        raise MalformedResponse("missing or invalid 'probabilities'")
    probs = {str(k): _unit_number(v) for k, v in raw_probs.items()}
    if any(v is None for v in probs.values()):
        raise MalformedResponse("non-numeric value in 'probabilities'")
    return Prediction(agent=agent, confidence=confidence, probabilities=probs, raw=raw)
