"""Ограничитель частоты запросов: всплеск, пополнение и 429."""
import anamnesis


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_bucket_limits_burst_and_refills():
    clock = _Clock()
    bucket = anamnesis._TokenBucketLimiter(2, 10, clock=clock)
    assert bucket.check("a") == (True, 0)
    assert bucket.check("a") == (True, 0)
    allowed, retry = bucket.check("a")
    assert allowed is False and retry >= 1
    clock.now = 5
    allowed, _ = bucket.check("a")
    assert allowed is True
    clock.now = 10
    assert bucket.check("a") == (True, 0)


def test_bucket_is_per_key():
    bucket = anamnesis._TokenBucketLimiter(1, 60, clock=_Clock())
    assert bucket.check("token-a")[0] is True
    assert bucket.check("token-a")[0] is False
    assert bucket.check("token-b")[0] is True
    assert bucket.size() == 2


def test_bucket_prunes_idle_keys():
    clock = _Clock()
    bucket = anamnesis._TokenBucketLimiter(1, 60, clock=clock)
    bucket.check("old")
    clock.now = 500
    bucket.check("new")
    assert bucket.size() == 1


def test_429_has_retry_after_and_request_id(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "RATE_LIMIT_PER_WINDOW", 2)
    monkeypatch.setattr(
        anamnesis, "_RATE_LIMITER",
        anamnesis._TokenBucketLimiter(2, 60))
    h = {"X-Request-ID": "rate-check"}
    assert client.get("/stats", headers=h).status_code == 200
    assert client.get("/stats", headers=h).status_code == 200
    r = client.get("/stats", headers=h)
    assert r.status_code == 429
    assert r.json()["detail"] == "rate limit exceeded"
    assert int(r.headers["Retry-After"]) >= 1
    assert r.headers["X-Request-ID"] == "rate-check"


def test_rate_limit_buckets_are_isolated_by_token(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "RATE_LIMIT_PER_WINDOW", 1)
    monkeypatch.setattr(
        anamnesis, "_RATE_LIMITER",
        anamnesis._TokenBucketLimiter(1, 60))
    a = {"X-Context-Token": "token-a"}
    b = {"X-Context-Token": "token-b"}
    assert client.get("/stats", headers=a).status_code == 200
    assert client.get("/stats", headers=a).status_code == 429
    assert client.get("/stats", headers=b).status_code == 200


def test_public_health_is_not_rate_limited(client, monkeypatch):
    monkeypatch.setattr(anamnesis, "RATE_LIMIT_PER_WINDOW", 1)
    monkeypatch.setattr(
        anamnesis, "_RATE_LIMITER",
        anamnesis._TokenBucketLimiter(1, 60))
    for _ in range(3):
        assert client.get("/health").status_code == 200
    assert client.get("/stats").status_code == 200
