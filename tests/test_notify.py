"""Private owner notification channel: fixed destination, env secrets, failure isolation."""

import httpx
import pytest

from beeper_bot.notify import (DEFAULT_TG_API, STATUS_PERMANENT, STATUS_SENT, STATUS_TRANSIENT,
                               NotifyConfig, Notifier, TelegramTarget)

TG_TOKEN = "tg-token"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ("BEEPER_BOT_TG_TOKEN", "BEEPER_BOT_TG_CHAT_ID", "BEEPER_BOT_TG_URL"):
        monkeypatch.delenv(key, raising=False)


class MockClient:  # stands in for the injected httpx client
    def __init__(self, handler):
        self.seen: list = []
        self._handler = handler

    async def post(self, url, json=None, headers=None):
        self.seen.append((url, json, headers or {}))
        return self._handler(url, json, headers or {})

    async def aclose(self):
        pass


def ok(url, body):
    return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))


def test_notify_config_from_env_and_extra():
    config = NotifyConfig.from_extra({"notify": {"telegram": {"chat_id": "42"}}})
    assert not config.enabled  # no token anywhere yet
    assert config.from_extra({}).enabled is False


def test_telegram_channel_needs_token_and_destination(monkeypatch):
    monkeypatch.setenv("BEEPER_BOT_TG_TOKEN", TG_TOKEN)
    config = NotifyConfig.from_extra({"notify": {"telegram": {"chat_id": 42}}})
    assert config.enabled and config.telegram.chat_id == "42"  # int chat ids normalize
    monkeypatch.setenv("BEEPER_BOT_TG_CHAT_ID", "777")  # env wins over extra
    assert NotifyConfig.from_extra({"notify": {"telegram": {"chat_id": "42"}}}).telegram.chat_id == "777"
    monkeypatch.delenv("BEEPER_BOT_TG_CHAT_ID")
    # a token without a destination is incomplete, not half-configured
    assert NotifyConfig.from_extra({"notify": {"telegram": {"token": TG_TOKEN}}}).enabled is False


@pytest.mark.parametrize("chat_id", ["-1001234567890", "@family_bot", "0", "12.5", "4 2"])
def test_telegram_requires_a_positive_numeric_dm_target(monkeypatch, chat_id):
    """Groups (-100…), supergroups, channels and @usernames are not DM targets:
    the channel is rejected instead of silently mis-delivering."""
    monkeypatch.setenv("BEEPER_BOT_TG_TOKEN", TG_TOKEN)
    monkeypatch.setenv("BEEPER_BOT_TG_CHAT_ID", chat_id)
    assert NotifyConfig.from_extra({"notify": {"telegram": {}}}).enabled is False


def test_invalid_telegram_target_is_never_logged_raw(monkeypatch, caplog):
    monkeypatch.setenv("BEEPER_BOT_TG_TOKEN", TG_TOKEN)
    monkeypatch.setenv("BEEPER_BOT_TG_CHAT_ID", "@family_channel")
    with caplog.at_level("WARNING", logger="beeper_bot.notify"):
        assert NotifyConfig.from_extra({"notify": {"telegram": {}}}).enabled is False
    assert "notify_telegram_dm_only" in caplog.text
    assert "@family_channel" not in caplog.text


def test_telegram_accepts_plain_positive_ids(monkeypatch):
    monkeypatch.setenv("BEEPER_BOT_TG_TOKEN", TG_TOKEN)
    for chat_id in ("42", "123456789"):
        monkeypatch.setenv("BEEPER_BOT_TG_CHAT_ID", chat_id)
        assert NotifyConfig.from_extra({"notify": {"telegram": {}}}).enabled is True


def test_disabled_and_incomplete_channels(monkeypatch):
    assert NotifyConfig.from_extra({"notify": {"telegram": {"enabled": False, "token": "t",
                                                            "chat_id": "1"}}}).enabled is False
    # a present-but-incomplete telegram section yields no channel (and warns);
    # a missing section is simply silent
    monkeypatch.setenv("BEEPER_BOT_TG_TOKEN", TG_TOKEN)
    assert NotifyConfig.from_extra({"notify": {"telegram": {"chat_id": ""}}}).enabled is False
    assert NotifyConfig.from_extra({}).enabled is False


async def test_notify_sends_to_the_fixed_telegram_destination():
    target = NotifyConfig(telegram=TelegramTarget(token=TG_TOKEN, chat_id="42"))
    seen = []

    def handler(url, body, headers=None):
        seen.append((url, body))
        return ok(url, body)

    delivered = await Notifier(target, client=MockClient(handler)).notify("긴급 알림")
    assert delivered is True
    tg_url, tg_body = seen[0]
    assert tg_url == f"{DEFAULT_TG_API}/bot{TG_TOKEN}/sendMessage"
    assert tg_body == {"chat_id": "42", "text": "긴급 알림", "disable_web_page_preview": True}


async def test_failed_send_reports_failure_without_raising():
    target = NotifyConfig(telegram=TelegramTarget(token="t", chat_id="1"))

    def handler(url, body, headers=None):
        return httpx.Response(500, json={}, request=httpx.Request("POST", url))

    assert await Notifier(target, client=MockClient(handler)).notify("x") is False


async def test_send_exception_is_isolated_from_the_caller():
    target = NotifyConfig(telegram=TelegramTarget(token="t", chat_id="1"))

    def handler(url, body, headers=None):
        raise httpx.ConnectError("down")

    assert await Notifier(target, client=MockClient(handler)).notify("x") is False


async def test_unconfigured_notifier_delivers_nothing():
    mock = MockClient(lambda u, b, h=None: ok(u, b))
    assert await Notifier(NotifyConfig.from_extra({}), client=mock).notify("x") is False
    assert mock.seen == []  # no request is even attempted


async def test_aclose_closes_injected_and_created_clients(monkeypatch):
    closed = []

    class Client(MockClient):
        async def aclose(self):
            closed.append(True)

    notifier = Notifier(NotifyConfig.from_extra({}), client=Client(lambda u, b, h=None: ok(u, b)))
    await notifier.aclose()
    assert closed == [True]
    monkeypatch.setattr("beeper_bot.notify.httpx.AsyncClient",
                        lambda **kw: Client(lambda u, b, h=None: ok(u, b)))
    created = Notifier(NotifyConfig(telegram=TelegramTarget(token="t", chat_id="1")))
    assert await created.notify("x") is True
    await created.aclose()
    assert closed == [True, True]


async def test_notify_splits_long_text_at_line_boundaries():
    class Resp:
        status_code = 200

    class Client:
        def __init__(self):
            self.posts = []

        async def post(self, url, json=None, **kwargs):
            self.posts.append(json["text"])
            return Resp()

        async def aclose(self):
            pass

    client = Client()
    text = "\n".join(f"줄 {i} " + "가" * 60 for i in range(100))
    assert len(text) > 4096
    notifier = Notifier(NotifyConfig(telegram=TelegramTarget(token="t", chat_id="1")), client=client)
    assert await notifier.notify(text) is True
    assert len(client.posts) >= 2
    assert all(len(part) <= 4096 for part in client.posts)
    assert "\n".join(client.posts) == text  # line-boundary split, lossless


def test_hard_split_is_lossless():
    from beeper_bot.notify import _split_for_telegram
    text = "A" * 4096 + "Z" + "B" * 10  # 4107 chars: the boundary char is Z
    parts = _split_for_telegram(text)
    assert len(parts) == 2
    assert all(len(part) <= 4096 for part in parts)
    assert "".join(parts) == text
    assert "Z" in parts[1]


async def test_notify_second_part_failure_fails_the_whole_send():
    class Resp:
        def __init__(self, code):
            self.status_code = code

    class Client:
        def __init__(self):
            self.n = 0

        async def post(self, url, json=None, **kwargs):
            self.n += 1
            return Resp(200 if self.n == 1 else 500)

        async def aclose(self):
            pass

    notifier = Notifier(NotifyConfig(telegram=TelegramTarget(token="t", chat_id="1")),
                        client=Client())
    assert await notifier.notify("x" * 5000) is False  # part 2 failed: whole send failed


async def test_notify_status_separates_permanent_from_transient():
    class Resp:
        def __init__(self, code):
            self.status_code = code

    class Client:
        def __init__(self, code):
            self.code = code

        async def post(self, url, json=None, **kwargs):
            return Resp(self.code)

        async def aclose(self):
            pass

    def make(code):
        return Notifier(NotifyConfig(telegram=TelegramTarget(token="t", chat_id="1")),
                        client=Client(code))

    assert await make(200).notify_status("hi") == STATUS_SENT
    for permanent in (400, 401, 403, 404):
        assert await make(permanent).notify_status("hi") == STATUS_PERMANENT
    for transient in (429, 500, 502):
        assert await make(transient).notify_status("hi") == STATUS_TRANSIENT


async def test_notify_retry_sends_only_the_missing_parts():
    class Resp:
        def __init__(self, code):
            self.status_code = code

    class Client:
        def __init__(self):
            self.n = 0
            self.posts: list = []

        async def post(self, url, json=None, **kwargs):
            self.n += 1
            self.posts.append(json["text"])
            return Resp(500 if self.n == 2 else 200)  # attempt 1's part 2 fails

        async def aclose(self):
            pass

    client = Client()
    notifier = Notifier(NotifyConfig(telegram=TelegramTarget(token="t", chat_id="1")),
                        client=client)
    text = "x" * 5000
    assert await notifier.notify_status(text) == STATUS_TRANSIENT
    assert await notifier.notify("alert") is True  # an interleaved unrelated delivery
    assert await notifier.notify_status(text) == STATUS_SENT
    assert len(client.posts) == 4  # part1, failed part2, the alert, the part-2 retry ONLY
    assert client.posts[0] != client.posts[1] and client.posts[1] == client.posts[3]
    assert client.posts.count("alert") == 1


async def test_notify_partial_memory_is_bounded():
    class Resp:
        def __init__(self, code):
            self.status_code = code

    class Client:
        def __init__(self):
            self.posts: list = []

        async def post(self, url, json=None, **kwargs):
            self.posts.append(json["text"])
            return Resp(500 if json["text"].startswith("x") else 200)  # part 2 always fails

        async def aclose(self):
            pass

    client = Client()
    notifier = Notifier(NotifyConfig(telegram=TelegramTarget(token="t", chat_id="1")),
                        client=client)
    texts = [f"R{i}\n" + "x" * 4999 for i in range(9)]  # 9 distinct two-part deliveries
    for text in texts:
        assert await notifier.notify_status(text) == STATUS_TRANSIENT
    assert len(client.posts) == 18  # each attempt: part 1 ok, part 2 failed
    p0 = len(client.posts)
    assert await notifier.notify_status(texts[0]) == STATUS_TRANSIENT  # forgotten: restarts
    assert client.posts[p0] == "R0" and len(client.posts) == p0 + 2
    p1 = len(client.posts)
    assert await notifier.notify_status(texts[2]) == STATUS_TRANSIENT  # remembered: resumes
    assert len(client.posts) == p1 + 1 and client.posts[p1].startswith("x")  # part 2 only


def test_telegram_split_measures_utf16_units():
    from beeper_bot.notify import _split_for_telegram, _utf16_len
    line = "  - 내일까지 준비 필요 🎉🎂🥳🎁 (엄마 10:00)"
    text = "\n".join([line] * 300)
    parts = _split_for_telegram(text)
    assert len(parts) > 1
    assert all(_utf16_len(part) <= 4096 for part in parts)
    assert "\n".join(parts) == text  # the join restores the original
