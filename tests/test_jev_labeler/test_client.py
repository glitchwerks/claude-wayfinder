"""Tests for the Jev API client. HTTP is fully mocked; no real network."""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from spikes.jev_labeler import _client
from spikes.jev_labeler._client import (
    ApiError,
    JevClient,
    MalformedResponse,
    MissingKeyError,
)

SENTINEL_KEY = "sk-SENTINEL-do-not-leak-12345"
VALID = {"code-writer", "debugger"}
BODY = {"model": "m", "state": "s", "questions": []}


class _FakeResp:
    def __init__(self, payload, status: int = 200) -> None:
        self._data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.status = status

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("JEV_API_KEY", SENTINEL_KEY)
    monkeypatch.setattr(_client.time, "sleep", lambda _s: None)


def _install(monkeypatch, responder):
    calls: list = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        return responder(len(calls))

    monkeypatch.setattr(_client.urllib.request, "urlopen", fake_urlopen)
    return calls


GOOD = {
    "choice": "code-writer",
    "probabilities": {"code-writer": 0.9, "debugger": 0.1},
    "confidence": 0.9,
}


def test_missing_key_raises(monkeypatch):
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    with pytest.raises(MissingKeyError):
        JevClient(model="m")
    monkeypatch.setenv("JEV_API_KEY", "")
    with pytest.raises(MissingKeyError):
        JevClient(model="m")


def test_parse_well_formed_choice(monkeypatch):
    calls = _install(monkeypatch, lambda n: _FakeResp(GOOD))
    pred = JevClient(model="m").classify(BODY, VALID)
    assert pred.agent == "code-writer"
    assert pred.confidence == 0.9
    assert pred.probabilities == GOOD["probabilities"]
    assert pred.raw == GOOD
    assert len(calls) == 1
    assert calls[0].get_method() == "POST"
    assert json.loads(calls[0].data) == BODY


def test_unknown_agent_rejected(monkeypatch):
    _install(monkeypatch, lambda n: _FakeResp({**GOOD, "choice": "nope"}))
    with pytest.raises(MalformedResponse):
        JevClient(model="m").classify(BODY, VALID)


@pytest.mark.parametrize("drop", ["confidence", "choice"])
def test_missing_field_rejected(monkeypatch, drop):
    payload = {k: v for k, v in GOOD.items() if k != drop}
    _install(monkeypatch, lambda n: _FakeResp(payload))
    with pytest.raises(MalformedResponse):
        JevClient(model="m").classify(BODY, VALID)


def test_non_json_body_is_malformed_not_retried(monkeypatch):
    calls = _install(monkeypatch, lambda n: _FakeResp(b"<html>"))
    with pytest.raises(MalformedResponse):
        JevClient(model="m").classify(BODY, VALID)
    assert len(calls) == 1


def test_transient_error_retries_then_raises_apierror(monkeypatch):
    def boom(n):
        raise urllib.error.URLError("conn refused")

    calls = _install(monkeypatch, boom)
    with pytest.raises(ApiError):
        JevClient(model="m").classify(BODY, VALID)
    assert len(calls) == 2


def test_transient_then_success(monkeypatch):
    def responder(n):
        if n == 1:
            raise TimeoutError("slow")
        return _FakeResp(GOOD)

    _install(monkeypatch, responder)
    assert JevClient(model="m").classify(BODY, VALID).agent == "code-writer"


def test_5xx_retried_4xx_not(monkeypatch):
    def http(code):
        def r(n):
            raise urllib.error.HTTPError("u", code, "msg", {}, io.BytesIO(b""))

        return r

    calls = _install(monkeypatch, http(503))
    with pytest.raises(ApiError):
        JevClient(model="m").classify(BODY, VALID)
    assert len(calls) == 2

    calls = _install(monkeypatch, http(401))
    with pytest.raises(ApiError):
        JevClient(model="m").classify(BODY, VALID)
    assert len(calls) == 1


def test_key_sent_in_auth_header(monkeypatch):
    calls = _install(monkeypatch, lambda n: _FakeResp(GOOD))
    JevClient(model="m").classify(BODY, VALID)
    assert SENTINEL_KEY in calls[0].get_header("Authorization")


def test_key_never_in_exception_or_repr(monkeypatch):
    client = JevClient(model="m")
    assert SENTINEL_KEY not in repr(client)
    assert SENTINEL_KEY not in str(client)
    assert SENTINEL_KEY not in repr(vars(client).values())

    def leaky_http(n):
        # Simulate an upstream error that echoes request headers.
        raise urllib.error.HTTPError(
            "u", 500, f"bad Authorization: Bearer {SENTINEL_KEY}", {}, io.BytesIO(
                f"echo {SENTINEL_KEY}".encode())
        )

    scenarios = [
        leaky_http,
        lambda n: (_ for _ in ()).throw(urllib.error.URLError(f"x {SENTINEL_KEY}")),
        lambda n: _FakeResp({**GOOD, "choice": SENTINEL_KEY}),
        lambda n: _FakeResp(f"not json {SENTINEL_KEY}".encode()),
    ]
    for responder in scenarios:
        _install(monkeypatch, responder)
        with pytest.raises((ApiError, MalformedResponse)) as exc:
            client.classify(BODY, VALID)
        assert SENTINEL_KEY not in str(exc.value)
        assert SENTINEL_KEY not in repr(exc.value)
        assert SENTINEL_KEY not in repr(exc.value.__cause__)


def test_missing_key_error_message_has_no_key(monkeypatch):
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    with pytest.raises(MissingKeyError) as exc:
        JevClient(model="m")
    assert SENTINEL_KEY not in str(exc.value)
