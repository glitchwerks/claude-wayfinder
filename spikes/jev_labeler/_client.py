"""Jev API client: env-sourced key, stdlib HTTP, typed Choice-response parse.

Secret safety: the API key is read from ``JEV_API_KEY`` only, never stored on
the instance (re-read at call time), and the class defines its own ``__repr__``. Error
messages are built from status codes / exception class names only, never from
upstream error bodies or request headers, and are raised ``from None`` so no
chained exception can carry the key.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

# PLACEHOLDER: the operator MUST confirm this endpoint against Jev's API docs
# before the real run. Override with the JEV_API_URL environment variable.
JEV_API_URL_DEFAULT = "https://api.jev.example/v1/classify"
KEY_ENV = "JEV_API_KEY"
URL_ENV = "JEV_API_URL"

_MAX_ATTEMPTS = 2
_BACKOFF_SECONDS = 0.5


class MissingKeyError(RuntimeError):
    """``JEV_API_KEY`` is absent or empty."""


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


class JevClient:
    """Minimal Jev Choice-question client."""

    def __init__(self, *, model: str, timeout: float = 10.0) -> None:
        if not os.environ.get(KEY_ENV):
            raise MissingKeyError(f"{KEY_ENV} is not set")
        self.model = model
        self.timeout = timeout
        self.url = os.environ.get(URL_ENV) or JEV_API_URL_DEFAULT
        # The key is deliberately NOT stored; it is re-read at call time.

    def __repr__(self) -> str:
        return f"JevClient(model={self.model!r}, timeout={self.timeout!r})"

    def classify(self, body: dict, valid_agents: set[str]) -> Prediction:
        """POST ``body`` and return the validated prediction.

        Raises:
            ApiError: transport/HTTP failure (5xx/timeout retried once; 4xx not).
            MalformedResponse: bad JSON shape or agent not in ``valid_agents``.
        """
        return _parse(self._post(body), valid_agents)

    def _post(self, body: dict) -> bytes:
        key = os.environ.get(KEY_ENV)
        if not key:
            raise MissingKeyError(f"{KEY_ENV} is not set")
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
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                if exc.code < 500:
                    raise ApiError(f"HTTP {exc.code}") from None
                detail = f"HTTP {exc.code}"
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                detail = type(exc).__name__
            if attempt == _MAX_ATTEMPTS:
                raise ApiError(f"{detail} after {attempt} attempts") from None
            time.sleep(_BACKOFF_SECONDS * attempt)
        raise AssertionError("unreachable")  # pragma: no cover


def _parse(raw_bytes: bytes, valid_agents: set[str]) -> Prediction:
    """Validate a Choice response; messages never echo response content."""
    try:
        raw = json.loads(raw_bytes)
    except ValueError:
        raise MalformedResponse("response is not valid JSON") from None
    if not isinstance(raw, dict):
        raise MalformedResponse("response is not a JSON object")
    agent = raw.get("choice")
    confidence = raw.get("confidence")
    if not isinstance(agent, str) or not agent:
        raise MalformedResponse("missing 'choice'")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise MalformedResponse("missing or non-numeric 'confidence'")
    if agent not in valid_agents:
        raise MalformedResponse("returned agent not in valid set")
    probs = raw.get("probabilities")
    if not isinstance(probs, dict):
        probs = {}
    return Prediction(
        agent=agent,
        confidence=float(confidence),
        probabilities={str(k): float(v) for k, v in probs.items()},
        raw=raw,
    )
