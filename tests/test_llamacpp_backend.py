from seriesai.backends.llamacpp import LlamaCppBackend


def test_extract_events_returns_validated_local_candidates(monkeypatch):
    backend = LlamaCppBackend("http://127.0.0.1:11435")
    monkeypatch.setattr(backend, "_request", lambda *args, **kwargs: {"response": '{"events":[{"event_type":"conflict","description":"A and B argue"}]}'})
    assert backend.extract_events("A and B argue") == [{"event_type": "conflict", "description": "A and B argue"}]


def test_check_continuity_returns_reviewable_candidates(monkeypatch):
    backend = LlamaCppBackend("http://127.0.0.1:11435")
    monkeypatch.setattr(backend, "_request", lambda *args, **kwargs: {"response": '{"issues":[{"severity":"warning","description":"Date missing","evidence":"outline"}]}'})
    assert backend.check_continuity({"outline": {}})[0]["severity"] == "warning"


def test_loading_model_503_waits_for_health_and_retries(monkeypatch):
    import io
    import json
    from urllib.error import HTTPError

    from seriesai.backends import llamacpp
    from seriesai.backends.llamacpp import LlamaCppBackend

    calls = {"chat": 0, "health": 0}

    class Reply:
        status = 200
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self): return self.body

    def fake_urlopen(request, timeout=None):
        url = request if isinstance(request, str) else request.full_url
        if url.endswith("/health"):
            calls["health"] += 1
            return Reply(b"{}")
        calls["chat"] += 1
        if calls["chat"] == 1:
            raise HTTPError(url, 503, "Loading model", {}, io.BytesIO(b'{"error":"Loading model"}'))
        return Reply(json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode())

    monkeypatch.setattr(llamacpp, "urlopen", fake_urlopen)
    monkeypatch.setattr(llamacpp.time, "sleep", lambda seconds: None)
    assert LlamaCppBackend("http://127.0.0.1:1").generate("hi") == "ok"
    assert calls == {"chat": 2, "health": 1}
