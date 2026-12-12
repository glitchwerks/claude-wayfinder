"""Tests for the Jev API client. HTTP is fully mocked; no real network."""

from __future__ import annotations

import email.message
import http.client
import io
import json
import urllib.error
import urllib.request
import urllib.response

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

    monkeypatch.setattr(_client._OPENER, "open", fake_urlopen)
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


def test_429_retried(monkeypatch):
    def r(n):
        if n == 1:
            raise urllib.error.HTTPError("u", 429, "slow", {}, io.BytesIO(b""))
        return _FakeResp(GOOD)

    calls = _install(monkeypatch, r)
    assert JevClient(model="m").classify(BODY, VALID).agent == "code-writer"
    assert len(calls) == 2


def test_429_exhausts_retries_then_apierror(monkeypatch):
    def r(n):
        raise urllib.error.HTTPError("u", 429, "slow", {}, io.BytesIO(b""))

    calls = _install(monkeypatch, r)
    with pytest.raises(ApiError):
        JevClient(model="m").classify(BODY, VALID)
    assert len(calls) == 2


@pytest.mark.parametrize(
    "header,expected",
    [("3", 3.0), ("9999", _client._RETRY_AFTER_CAP_SECONDS), ("bogus", 0.5), ("-4", 0.5)],
)
def test_429_honors_capped_retry_after(monkeypatch, header, expected):
    slept: list[float] = []
    monkeypatch.setattr(_client.time, "sleep", slept.append)

    def r(n):
        if n == 1:
            raise urllib.error.HTTPError(
                "u", 429, "slow", {"Retry-After": header}, io.BytesIO(b"")
            )
        return _FakeResp(GOOD)

    _install(monkeypatch, r)
    JevClient(model="m").classify(BODY, VALID)
    assert slept == [expected]


def test_deeply_nested_json_is_malformed_not_recursion_error(monkeypatch):
    _install(monkeypatch, lambda n: _FakeResp(b"[" * 200000 + b"]" * 200000))
    with pytest.raises(MalformedResponse):
        JevClient(model="m").classify(BODY, VALID)


def test_ssl_error_on_read_is_transient_apierror(monkeypatch):
    import ssl

    class _BadRead(_FakeResp):
        def read(self):
            raise ssl.SSLError("boom")

    calls = _install(monkeypatch, lambda n: _BadRead(b""))
    with pytest.raises(ApiError) as exc:
        JevClient(model="m").classify(BODY, VALID)
    assert len(calls) == 2
    assert exc.value.__context__ is None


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
        # 4xx whose body echoes the key.
        lambda n: (_ for _ in ()).throw(
            urllib.error.HTTPError(
                "u", 400, "bad", {}, io.BytesIO(f"{SENTINEL_KEY}".encode())
            )
        ),
    ]
    for responder in scenarios:
        _install(monkeypatch, responder)
        with pytest.raises((ApiError, MalformedResponse)) as exc:
            client.classify(BODY, VALID)
        assert SENTINEL_KEY not in str(exc.value)
        assert SENTINEL_KEY not in repr(exc.value)
        assert exc.value.__cause__ is None
        assert exc.value.__context__ is None


def test_missing_key_error_message_has_no_key(monkeypatch):
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    with pytest.raises(MissingKeyError) as exc:
        JevClient(model="m")
    assert SENTINEL_KEY not in str(exc.value)


def _bad_payload_cases():
    return [
        {**GOOD, "probabilities": {"a": "x"}},
        {**GOOD, "probabilities": {"a": None}},
        {**GOOD, "probabilities": [0.1]},
        {k: v for k, v in GOOD.items() if k != "probabilities"},
        {**GOOD, "confidence": float("nan")},
        {**GOOD, "confidence": float("inf")},
        {**GOOD, "confidence": 1.5},
        {**GOOD, "confidence": "0.9"},
        {**GOOD, "confidence": 10**400},
        {**GOOD, "probabilities": {"a": 10**400}},
        {**GOOD, "probabilities": {"a": 7.0}},
        {**GOOD, "probabilities": {"a": -0.1}},
    ]


@pytest.mark.parametrize("payload", _bad_payload_cases())
def test_bad_probabilities_or_confidence_is_malformed(monkeypatch, payload):
    # json.dumps emits NaN/Infinity tokens which json.loads accepts.
    _install(monkeypatch, lambda n: _FakeResp(payload))
    with pytest.raises(MalformedResponse):
        JevClient(model="m").classify(BODY, VALID)


@pytest.mark.parametrize("url", ["http://x.example/v1", "file:///etc/passwd", "ftp://x"])
def test_non_https_url_rejected(monkeypatch, url):
    monkeypatch.setenv("JEV_API_URL", url)
    with pytest.raises(ValueError):
        JevClient(model="m")


def test_http_exception_is_transient_apierror(monkeypatch):
    def boom(n):
        raise http.client.IncompleteRead(b"par")

    calls = _install(monkeypatch, boom)
    with pytest.raises(ApiError):
        JevClient(model="m").classify(BODY, VALID)
    assert len(calls) == 2


def test_http_error_response_is_closed(monkeypatch):
    closed = []

    class _Body(io.BytesIO):
        def close(self):
            closed.append(True)
            super().close()

    def r(n):
        raise urllib.error.HTTPError("u", 401, "m", {}, _Body(b""))

    _install(monkeypatch, r)
    with pytest.raises(ApiError):
        JevClient(model="m").classify(BODY, VALID)
    assert closed


def test_redirect_not_followed_and_key_not_forwarded(monkeypatch):
    """A 3xx must surface as ApiError without a second (key-bearing) request."""
    seen: list = []

    class _Fake302(urllib.request.HTTPSHandler):
        def https_open(self, req):
            seen.append(req)
            hdrs = email.message.Message()
            hdrs["Location"] = "https://evil.example/steal"
            resp = urllib.response.addinfourl(io.BytesIO(b""), hdrs, req.full_url, 302)
            resp.msg = "Found"
            return resp

    # Pin the production opener: it must refuse redirects.
    assert any(isinstance(h, _client._NoRedirect) for h in _client._OPENER.handlers)

    opener = urllib.request.build_opener(_client._NoRedirect, _Fake302)
    monkeypatch.setattr(_client, "_OPENER", opener)
    with pytest.raises(ApiError) as exc:
        JevClient(model="m").classify(BODY, VALID)
    assert "302" in str(exc.value)
    assert len(seen) == 1
    assert "evil.example" not in seen[0].full_url
    assert exc.value.__context__ is None


@pytest.mark.parametrize("suffix", ["\n", "\r\n", "\r", "\x1b", "\u00e9"])
def test_key_with_header_invalid_chars_rejected_before_request(monkeypatch, suffix):
    """A CR/LF/control key must never reach header construction (PR #558)."""
    client = JevClient(model="m")
    bad_key = SENTINEL_KEY + suffix
    monkeypatch.setenv("JEV_API_KEY", bad_key)

    def must_not_be_called(req, timeout=None):  # pragma: no cover
        raise AssertionError("request must not be built/sent for an invalid key")

    monkeypatch.setattr(_client._OPENER, "open", must_not_be_called)
    with pytest.raises(MissingKeyError) as exc:
        client.classify(BODY, VALID)
    assert SENTINEL_KEY not in str(exc.value)
    assert SENTINEL_KEY not in repr(exc.value)
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None


def test_key_with_trailing_newline_rejected_at_construction(monkeypatch):
    monkeypatch.setenv("JEV_API_KEY", SENTINEL_KEY + "\n")
    with pytest.raises(MissingKeyError) as exc:
        JevClient(model="m")
    assert SENTINEL_KEY not in str(exc.value)
