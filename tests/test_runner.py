from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import alitrends.runner as runner
from alitrends.aliexpress import Product
from alitrends.config import Tuning
from alitrends.platforms.base import Platform, PublishError
from alitrends.runner import Bot, CycleReport
from alitrends.schedule import QuietWindow
from alitrends.storage import Storage

PRODUCT = Product("p1", "Nice thing", "https://cdn/x.jpg", "https://s.click/e/x", Decimal("10"), Decimal("20"),
                  "USD", 50, 4.8, 500, 7.0, "cat")
COPY = {"headline": "🔥 Wow", "body": "Body text.", "hashtags": ["#a", "#b"]}


class FakePlatform(Platform):
    def __init__(self, name, fail=False):
        self.name, self.label, self.fail = name, name, fail
        self.posts, self.prepared = [], []

    def prepare(self, targets):
        self.prepared.append([t.target_id for t in targets])

    def publish(self, target, product, text, market):
        if self.fail:
            raise PublishError(f"{self.name} down")
        self.posts.append((target.target_id, product.product_id, text))
        self.products = getattr(self, "products", []) + [product]
        return f"{self.name}-{len(self.posts)}"


class FakeSource:
    def __init__(self, product=PRODUCT):
        self.product = product
        self.picks = []

    def pick(self, market, category, channel_key, tracking_id=None):
        self.picks.append((channel_key, tracking_id))
        return self.product

    def with_link(self, product, tracking_id=None):
        return replace(product, promotion_link=f"https://s.click/{tracking_id or 'default'}")


class FakeCopywriter:
    def copy_for(self, product, market):
        return COPY

    def reel_copy(self, product, market):
        return {"hook": "Look 🔥 here", "points": ["one", "two", "three"]}


class FakeReels:
    """Answers for collect(): bytes = ready, None = still rendering, an exception = failed."""
    def __init__(self, *answers, token=True):
        self.answers, self.token, self.started = list(answers), token, []

    def available(self):
        return self.token

    def start(self, name, payload):
        self.started.append((name, payload))
        return name

    def collect(self, name):
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def notify_admin(self, text, silent=False):
        self.sent.append(text)


class FakeClient:
    def product_detail(self, product_id, **kwargs):
        return replace(PRODUCT, product_id=product_id) if product_id != "missing" else None


@pytest.fixture
def bot(tmp_path, monkeypatch):
    b = Bot.__new__(Bot)
    b.dry_run = False
    b.storage = Storage(str(tmp_path / "t.db"))
    b.tuning = Tuning(post_delay_seconds=0, shabbat_enabled=False)
    b.platforms = {"telegram": FakePlatform("telegram"), "facebook": FakePlatform("facebook", fail=True),
                   "threads": FakePlatform("threads")}
    b.source = FakeSource()
    b.copywriter = FakeCopywriter()
    b.telegram = FakeTelegram()
    b.client = FakeClient()
    b.reels = FakeReels(token=False)
    b._in_jobs = False
    monkeypatch.setattr(runner, "LINK_TEST_UNTIL", datetime(2000, 1, 1).date())
    b._last_heartbeat = 0.0
    b._last_daily_check = float("inf")  # the daily tasks would otherwise run when tests run after 21:00
    b.reload = lambda: setattr(b, "channels", b.storage.channels(only_enabled=True))
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    yield b
    b.storage.close()


def add_channel(bot, language="Hebrew", category="main", **fields):
    cid = bot.storage.create_channel(language, category, **fields)
    bot.storage.create_target(cid, "telegram", f"tg-{cid}")
    bot.storage.create_target(cid, "facebook", f"fb-{cid}")
    off = bot.storage.create_target(cid, "threads", f"th-{cid}")
    bot.storage.update_target(off, enabled=False)
    return cid


def test_failure_on_one_platform_does_not_stop_others(bot):
    add_channel(bot)
    bot.reload()
    report = bot.run_cycle()
    assert report.published == 1 and len(report.errors) == 1
    assert bot.platforms["telegram"].posts[0][0] == "tg-1"
    assert bot.platforms["threads"].posts == []                  # disabled target
    assert bot.storage.stats_since(datetime(2000, 1, 1, tzinfo=timezone.utc)) == {"telegram": 1}
    assert bot.storage.recent_errors()[0]["message"] == "facebook down"
    assert bot.platforms["telegram"].prepared == [["tg-1"]]


def test_frequency_and_active_hours_skip(bot):
    add_channel(bot, every_n_cycles=2)          # id 1: due on odd cycles only (cycle 1 + id 1 = 2)
    add_channel(bot, category="Toys & Kids", active_from="00:00", active_to="00:01")
    bot.reload()
    first = bot.run_cycle()
    second = bot.run_cycle()
    assert (first.published, first.off_hours, first.not_due) == (1, 1, 0)
    assert (second.published, second.off_hours, second.not_due) == (0, 1, 1)


def test_paused_mid_cycle_stops(bot):
    add_channel(bot)
    add_channel(bot, category="Toys & Kids")
    bot.reload()
    bot.storage.set_settings({"paused": True})
    assert bot.run_cycle().published == 0


def test_tracking_id_is_passed_to_sourcing(bot):
    add_channel(bot, tracking_id="hebrew_main")
    bot.reload()
    bot.run_cycle()
    assert bot.source.picks == [("Hebrew/main", "hebrew_main")]


def test_preview_job_does_not_publish(bot):
    cid = add_channel(bot)
    job = bot.storage.add_job("preview", {"channel_id": cid})
    bot._run_jobs()
    result = bot.storage.job(job)
    assert result["status"] == "done"
    assert [p["platform"] for p in result["result"]["posts"]] == ["telegram", "facebook", "threads"]
    assert "Wow" in result["result"]["posts"][0]["text"]
    assert bot.platforms["telegram"].posts == []


def test_post_now_job(bot):
    cid = add_channel(bot)
    job = bot.storage.add_job("post_channel", {"channel_id": cid})
    bot._run_jobs()
    assert bot.storage.job(job)["result"]["published"] == 1


def test_manual_post_uses_channel_tracking(bot):
    a = add_channel(bot, tracking_id="aaa")
    b = add_channel(bot, language="English")
    job = bot.storage.add_job("manual_post", {"url": "x", "product_id": "42", "channel_ids": [a, b]})
    bot._run_jobs()
    result = bot.storage.job(job)
    assert result["status"] == "done"
    assert result["result"]["channels"]["Hebrew/main"]["published"] == 1
    links = [p[2] for p in bot.platforms["telegram"].posts]
    assert len(links) == 2
    assert bot.platforms["telegram"].posts[0][1] == "42"


def test_manual_post_all_failed(bot):
    a = add_channel(bot)
    job = bot.storage.add_job("manual_post", {"url": "x", "product_id": "missing", "channel_ids": [a]})
    bot._run_jobs()
    assert bot.storage.job(job)["status"] == "failed"


def test_publishing_jobs_wait_for_shabbat_end(bot, monkeypatch):
    cid = add_channel(bot)
    bot.tuning = Tuning(shabbat_enabled=True)
    window = QuietWindow(datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc), "שבת")
    monkeypatch.setattr(runner, "quiet_window", lambda moment, before, after: window)
    post = bot.storage.add_job("post_channel", {"channel_id": cid})
    preview = bot.storage.add_job("preview", {"channel_id": cid})
    bot._run_jobs()
    assert bot.storage.job(post)["status"] == "pending"
    assert bot.storage.job(preview)["status"] == "done"


def test_no_live_targets_is_skipped(bot):
    cid = bot.storage.create_channel("Hebrew", "main")
    bot.reload()
    report = CycleReport()
    assert bot._process(bot.storage.channel(cid), report) is False and report.skipped == 1


def test_cycle_waits_out_the_window_then_posts(bot, monkeypatch):
    add_channel(bot)
    bot.reload()
    bot.tuning = Tuning(post_delay_seconds=0, shabbat_enabled=True)
    window = QuietWindow(datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc), "יום כיפור")
    checks = iter([window, window, window])  # inside for a few checks, then over
    monkeypatch.setattr(runner, "quiet_window", lambda moment, before, after: next(checks, None))
    report = bot.run_cycle()
    assert report.published == 1
    assert bot.storage.get_meta_json("bot_state", {})["state"] == "running"


def test_facebook_daily_limit_spreads_posts(bot):
    bot.platforms["facebook"] = FakePlatform("facebook")
    bot.tuning = Tuning(post_delay_seconds=0, shabbat_enabled=False, facebook_posts_per_day=3)
    add_channel(bot)
    bot.reload()
    bot.run_cycle()
    bot.run_cycle()  # second round right away: Facebook must wait 8 hours, Telegram posts again
    assert len(bot.platforms["facebook"].posts) == 1 and len(bot.platforms["telegram"].posts) == 2

    old = datetime.now(timezone.utc) - timedelta(hours=9)
    bot.storage._con.execute("UPDATE publications SET published_at = ? WHERE platform = 'facebook'", (old.isoformat(),))
    bot.storage._con.commit()
    bot.run_cycle()
    assert len(bot.platforms["facebook"].posts) == 2

    bot.tuning = Tuning(post_delay_seconds=0, shabbat_enabled=False, facebook_posts_per_day=0)
    bot.run_cycle()
    assert len(bot.platforms["facebook"].posts) == 3  # 0 = no limit


@pytest.mark.parametrize("own_id, telegram_id", [(None, "telegram"), ("he_main", "picked")])
def test_links_tell_channel_and_platform(bot, own_id, telegram_id):
    class Source(FakeSource):
        def with_link(self, product, tracking_id=None):
            return replace(product, promotion_link=f"https://s.click.aliexpress.com/e/{tracking_id}")

    class Links(FakePlatform):
        def publish(self, target, product, text, market):
            self.posts.append(product.promotion_link)
            return "1"

    bot.source = Source(replace(PRODUCT, promotion_link="https://s.click.aliexpress.com/e/picked"))
    bot.platforms = {"telegram": Links("telegram"), "facebook": Links("facebook")}
    add_channel(bot, tracking_id=own_id)
    bot.reload()
    bot.run_cycle()
    base = "https://s.click.aliexpress.com/e"
    assert bot.platforms["telegram"].posts == [f"{base}/{telegram_id}?cn=Hebrew-main&cv=telegram"]
    assert bot.platforms["facebook"].posts == [f"{base}/picked?cn=Hebrew-main&cv=facebook"]


def reel_bot(bot, *answers):
    bot.reels = FakeReels(*answers)
    bot.platforms["facebook"].fail = False
    add_channel(bot)
    bot.reload()
    return bot


def test_every_third_post_is_a_reel(bot):
    reel_bot(bot, b"mp4")
    for _ in range(4):
        bot.run_cycle()
    assert [bool(p.video_file) for p in bot.platforms["telegram"].products] == [True, False, False, True]
    assert '"hook"' not in bot.reels.started[0][1] and "Look here" in bot.reels.started[0][1]


def test_other_channels_do_not_wait_for_a_reel(bot):
    reel_bot(bot, None, None, b"mp4")
    bot.tuning = replace(bot.tuning, reel_every=100)
    second = add_channel(bot, category="Toys & Kids")
    bot.storage.set_meta_json("reel_turns", {"Hebrew/Toys & Kids|telegram": 1, "Hebrew/Toys & Kids|facebook": 1})
    bot.reload()
    report = bot.run_cycle()
    assert [t for t, *_ in bot.platforms["telegram"].posts] == [f"tg-{second}", "tg-1"]
    assert report.published == 4


@pytest.mark.parametrize("failure", ["error", "late"])
def test_photo_replaces_a_reel_that_fails_or_is_late(bot, monkeypatch, failure):
    reel_bot(bot, runner.ReelError("boom") if failure == "error" else None)
    if failure == "late":
        monkeypatch.setattr(runner, "REEL_WAIT_SECONDS", -1)
    report = bot.run_cycle()
    assert report.published == 2 and not report.errors
    assert [p.video_file for p in bot.platforms["telegram"].products] == [b""]


def test_reel_that_cannot_start_is_a_photo(bot):
    reel_bot(bot, b"mp4")
    bot.reels.start = lambda *a: (_ for _ in ()).throw(runner.ReelError("GitHub down"))
    assert bot.run_cycle().published == 2
    assert not bot.platforms["telegram"].products[0].video_file


def test_waiting_reel_is_dropped_when_paused(bot):
    reel_bot(bot, None)
    waiting, report = [], CycleReport()
    bot._process(bot.channels[0], report, waiting=waiting)
    bot.storage.set_settings({"paused": True})
    bot._collect_reels(waiting, report)
    assert not waiting and report.published == 0


def test_facebook_link_alternates_between_text_and_comment(bot, monkeypatch):
    reel_bot(bot, b"mp4")
    bot.reels.token = False
    bot.tuning = replace(bot.tuning, facebook_posts_per_day=0)
    monkeypatch.setattr(runner, "LINK_TEST_UNTIL", datetime(2999, 1, 1).date())
    for _ in range(3):
        bot.run_cycle()
    texts = [text for *_, text in bot.platforms["facebook"].posts]
    assert ["new010925" in t for t in texts] == [True, False, True]
    assert all("s.click" not in text for *_, text in bot.platforms["telegram"].posts)
    monkeypatch.setattr(runner, "LINK_TEST_UNTIL", datetime(2000, 1, 1).date())
    bot.run_cycle()
    bot.run_cycle()
    assert all("s.click" not in text for *_, text in bot.platforms["facebook"].posts[3:])
