from proxy_downloader.core import speed


class Clock:
    now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, secs):
        self.now += secs


def test_the_limit_is_shared_and_what_one_leaves_goes_to_the_others(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(speed, "time", clock)
    limiter = speed.Limiter()
    limiter.set_limit(1000)
    fast, slow = limiter.add(), limiter.add()
    assert fast.rate == slow.rate == 500 * 1024

    for _ in range(10):
        fast.report(fast.rate)
        slow.report(50 * 1024)
        clock.now += 1

    assert fast.rate > 850 * 1024
    assert fast.rate + slow.rate <= 1000 * 1024 + 1
    limiter.set_limit(0)
    assert fast.rate == 0


def test_a_python_download_waits_to_keep_its_rate(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(speed, "time", clock)
    limiter = speed.Limiter()
    limiter.set_limit(100)
    with limiter.join() as share:
        for _ in range(20):
            share.used(100 * 1024)
    assert 19 <= clock.now - 100 <= 21
    assert not share.too_slow(90, 1500)  # held back by the limit, not by its proxy
