"""Redis token bucket behavior with an injected fake client."""

from app.data_sources.alpaca_rate_limit import RedisTokenBucket


class FakeRedis:
    def __init__(self, results):
        self.results = list(results)
        self.calls = 0

    def eval(self, *_args):
        self.calls += 1
        if self.results:
            return self.results.pop(0)
        return 1


def test_no_client_fails_open():
    limiter = RedisTokenBucket(None)
    assert limiter.acquire("7", rate_per_sec=1.0, burst=1) is True


def test_allowed_request():
    client = FakeRedis([1])
    limiter = RedisTokenBucket(client)
    assert limiter.acquire("7", rate_per_sec=1.0, burst=1) is True
    assert client.calls == 1


def test_rejected_request_times_out():
    client = FakeRedis([0])
    limiter = RedisTokenBucket(client)
    assert limiter.acquire(
        "7", rate_per_sec=1.0, burst=1, timeout_sec=0
    ) is False


def test_redis_error_fails_open():
    class BrokenRedis:
        def eval(self, *_args):
            raise RuntimeError("redis down")

    limiter = RedisTokenBucket(BrokenRedis())
    assert limiter.acquire("7", rate_per_sec=1.0, burst=1) is True
