import urllib.error
import pytest
import wf_pull_client as wpc


def _err(code, headers):
    return urllib.error.HTTPError("http://host", code, "err", headers, None)


def setup(monkeypatch, responses, wait_return=None):
    calls = []
    waits = []
    idx = [0]

    def fake(url, headers=None):
        calls.append((url, headers))
        r = responses[idx[0]]
        idx[0] += 1
        if isinstance(r, Exception):
            raise r
        return r

    def fake_wait(sec):
        waits.append(sec)
        return wait_return

    monkeypatch.setattr(wpc, "http_post", fake)
    monkeypatch.setattr(wpc, "ack_wait", fake_wait)
    return calls, waits


def test_503_then_ok(monkeypatch):
    responses = [
        _err(503, {"Retry-After": "5"}),
        _err(503, {"Retry-After": "5"}),
        (200, '{"ok":true,"queued":true}'),
    ]
    calls, waits = setup(monkeypatch, responses)
    assert wpc.ack_delete("http://host", "seg1", "tok") is True
    assert len(calls) == 3
    assert waits == [5, 5]


def test_503_forever_gives_up(monkeypatch):
    responses = [_err(503, {"Retry-After": "5"})] * 6
    calls, waits = setup(monkeypatch, responses)
    with pytest.raises(urllib.error.HTTPError):
        wpc.ack_delete("http://host", "seg1", "tok")
    assert len(calls) == 6
    assert len(waits) == 5


def test_other_http_error_not_retried(monkeypatch):
    responses = [_err(403, {})]
    calls, waits = setup(monkeypatch, responses)
    with pytest.raises(urllib.error.HTTPError):
        wpc.ack_delete("http://host", "seg1", "tok")
    assert len(calls) == 1
    assert waits == []


def test_retry_after_capped(monkeypatch):
    responses = [
        _err(503, {"Retry-After": "600"}),
        (200, '{"ok":true,"queued":true}'),
    ]
    calls, waits = setup(monkeypatch, responses)
    assert wpc.ack_delete("http://host", "seg1", "tok") is True
    assert waits == [30]


def test_retry_after_missing_or_garbage(monkeypatch):
    responses = [
        _err(503, {}),
        _err(503, {"Retry-After": "soon"}),
        (200, '{"ok":true,"queued":true}'),
    ]
    calls, waits = setup(monkeypatch, responses)
    assert wpc.ack_delete("http://host", "seg1", "tok") is True
    assert waits == [5, 5]


def test_stop_interrupts_wait(monkeypatch):
    responses = [_err(503, {"Retry-After": "5"})] * 6
    calls, waits = setup(monkeypatch, responses, wait_return=True)
    with pytest.raises(urllib.error.HTTPError):
        wpc.ack_delete("http://host", "seg1", "tok")
    assert len(calls) == 1


def test_not_deletable_is_not_success(monkeypatch):
    responses = [(200, '{"ok":false,"err":"not-deletable"}')]
    calls, waits = setup(monkeypatch, responses)
    assert wpc.ack_delete("http://host", "seg1", "tok") is False
