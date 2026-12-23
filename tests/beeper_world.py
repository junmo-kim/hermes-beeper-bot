"""In-process Beeper Desktop API and helpers for adapter tests.

Importing this module skips the caller when Hermes is not installed."""

import asyncio
import json
from datetime import datetime, timezone
from urllib.parse import unquote

import pytest

pytest.importorskip("gateway.platforms.base")
aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web

from beeper_bot.collection import CollectedStore
from beeper_bot.state import AuxState
from conftest import ACCOUNT, ADMIN, BOT, DMCHAT, FAMILY, GROUP, iso, make_msg


TOKEN = "test-token"


GROUP_PARTICIPANTS = {"hasMore": False, "total": 3, "items": [
    {"id": ADMIN, "fullName": "오너"},
    {"id": FAMILY, "fullName": "엄마"},
    {"id": BOT, "fullName": "비퍼", "isSelf": True},
]}


def now_iso() -> str:
    return iso(datetime.now(timezone.utc))


class FakeBeeper:
    def __init__(self):
        self.info_status = 200
        self.chats = {
            DMCHAT: {"id": DMCHAT, "type": "single", "title": "오너", "accountID": ACCOUNT},
            GROUP: {"id": GROUP, "type": "group", "title": "가족방", "accountID": ACCOUNT,
                    "participants": dict(GROUP_PARTICIPANTS)},
        }
        self.chat_lookups: list[str] = []
        self.chat_delay = None                 # optional: lookup number -> seconds
        self.messages: dict[tuple[str, str], dict] = {}
        self.sends: list[dict] = []
        self.posted_leave: list[str] = []
        self.leave_status = 200  # the Matrix leave fails independently of message sends
        self.reactions: list[tuple] = []  # (op, chat, message, key)
        self.send_status = 200
        # Next answers to message POSTs, before ``send_status`` applies: "status", "headers",
        # "shown" (the room got the text anyway) and "hang" (no answer at all).
        self.send_plan: list[dict] = []
        self.shown: list[str] = []             # texts people in the rooms can see
        self.chat_plan: list[int] = []         # next chat lookup statuses
        self.auth_seen: list[str] = []
        self.ws_connections = 0
        self.subscriptions: list[dict] = []
        self.close_ws_immediately = False
        self.outbox: asyncio.Queue = asyncio.Queue()
        self.runner = None
        self.url = ""
        self.history: dict[str, list] = {}     # room -> newest-first messages
        self.history_calls: list[dict] = []    # query params of every history page
        self.history_page_size = 100
        self.history_delay = 0.0               # optional per-page pause (startup-order test)
        self.history_gate = asyncio.Event()    # cleared: history requests wait here
        self.history_gate.set()
        self.history_started = asyncio.Event()
        self.history_status = 200              # non-200 fails every history fetch
        self.history_cursor_status = 0         # non-zero fails every request carrying a cursor
        # Observable ORDER of the two recovery-relevant channels: ("history", room)
        # per history page fetch, ("ws", ...) once per live subscription. The
        # startup-ordering test reads this instead of private task state.
        self.trace: list[tuple] = []
        self.tg_sends: list[dict] = []
        self.tg_status = 200
        self.reads: list[dict] = []            # read-receipt POSTs: {"chat", "messageID"}
        self.read_status = 200

    async def start(self):
        app = web.Application()
        app.router.add_get("/v1/info", self.h_info)
        app.router.add_get("/v1/accounts", self.h_accounts)
        app.router.add_get("/v1/ws", self.h_ws)
        app.router.add_get("/v1/chats/{cid}", self.h_chat)
        app.router.add_get("/v1/chats/{cid}/messages", self.h_history)
        app.router.add_get("/v1/chats/{cid}/messages/{mid}", self.h_message)
        app.router.add_post("/v1/chats/{cid}/messages", self.h_send)
        app.router.add_post("/v1/chats/{cid}/read", self.h_read)
        app.router.add_post("/_matrix/client/v3/rooms/{rid}/leave", self.h_leave)
        app.router.add_post("/v1/chats/{cid}/messages/{mid}/reactions", self.h_react_add)
        app.router.add_delete("/v1/chats/{cid}/messages/{mid}/reactions/{key}", self.h_react_del)
        app.router.add_post("/bot{token}/sendMessage", self.h_tg)
        self.runner = web.AppRunner(app, handler_cancellation=True)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"

    async def stop(self):
        await self.runner.cleanup()

    def _auth(self, req):
        self.auth_seen.append(req.headers.get("Authorization", ""))

    async def h_info(self, req):
        self._auth(req)
        return web.json_response({"ok": True}, status=self.info_status)

    async def h_accounts(self, req):
        self._auth(req)
        return web.json_response({"items": [
            {"accountID": "secondary_x", "network": "DemoBridge", "user": {"id": "@w:x"}},
            {"accountID": ACCOUNT, "network": "DemoChat", "user": {"id": BOT}},
        ], "hasMore": False})

    async def h_chat(self, req):
        cid = unquote(req.match_info["cid"])
        self.chat_lookups.append(cid)
        if self.chat_delay:
            await asyncio.sleep(self.chat_delay(len(self.chat_lookups)))
        if self.chat_plan:
            return web.json_response({}, status=self.chat_plan.pop(0))
        if cid not in self.chats:
            return web.json_response({}, status=404)
        return web.json_response(self.chats[cid])

    async def h_message(self, req):
        key = (unquote(req.match_info["cid"]), unquote(req.match_info["mid"]))
        if key not in self.messages:
            return web.json_response({}, status=404)
        return web.json_response(self.messages[key])

    async def h_send(self, req):
        body = await req.json()
        body["chat"] = unquote(req.match_info["cid"])
        self.sends.append(body)
        if self.send_plan:
            step = self.send_plan.pop(0)
            if step.get("shown"):
                self.shown.append(body["text"])
            if step.get("hang"):
                await asyncio.Event().wait()
            return web.json_response({}, status=step["status"], headers=step.get("headers"))
        if self.send_status != 200:
            return web.json_response({"error": "x"}, status=self.send_status)
        self.shown.append(body["text"])
        return web.json_response({"id": "sent-1"})

    async def h_leave(self, req):
        if self.leave_status != 200:
            return web.json_response({"error": "x"}, status=self.leave_status)
        self.posted_leave.append(unquote(req.match_info["rid"]))
        return web.json_response({"ok": True})

    async def h_react_add(self, req):
        body = await req.json()
        self.reactions.append(("add", unquote(req.match_info["cid"]), unquote(req.match_info["mid"]), body["reactionKey"]))
        return web.json_response({"success": True})

    async def h_react_del(self, req):
        self.reactions.append(("del", unquote(req.match_info["cid"]), unquote(req.match_info["mid"]),
                               unquote(req.match_info["key"])))
        return web.json_response({"success": True})

    async def h_history(self, req):
        """The documented Desktop API list contract: ONLY ``cursor``+``direction``
        query params, a ``{items, hasMore, oldestCursor, newestCursor}`` envelope,
        newest-first pages. Cursors are opaque position tokens; ``direction=before``
        resumes older than a cursor."""
        cid = unquote(req.match_info["cid"])
        query = dict(req.query)
        self.history_calls.append(query)
        if self.history_delay:
            await asyncio.sleep(self.history_delay)
        self.history_started.set()
        await self.history_gate.wait()
        self.trace.append(("history", cid))  # AFTER the pause: the trace marks
        # a COMPLETED page, so the startup-order test sees when recovery ended
        items = list(self.history.get(cid, []))
        cursor = query.get("cursor")
        # Message-ID cursors (the envelope answers opaque position tokens): an
        # offset cursor would drift when NEWER messages arrive, so a resumed
        # tail walk would read the wrong window. Id lookups stay valid across
        # head insertions.
        ids = [str(m.get("id")) for m in items]
        start = ids.index(cursor) + 1 if cursor is not None and cursor in ids else 0
        page = items[start:start + self.history_page_size]
        has_more = start + self.history_page_size < len(items)
        oldest = str(page[-1]["id"]) if page else None
        newest = str(page[0]["id"]) if page else None
        if cursor is not None and self.history_cursor_status:
            return web.json_response({}, status=self.history_cursor_status)
        if self.history_status != 200:
            return web.json_response({}, status=self.history_status)
        return web.json_response({"items": page, "hasMore": has_more,
                                  "oldestCursor": oldest, "newestCursor": newest})

    async def h_tg(self, req):
        self.tg_sends.append(await req.json())
        if self.tg_status != 200:
            return web.json_response({"error": "x"}, status=self.tg_status)
        return web.json_response({"ok": True})

    async def h_read(self, req):
        body = await req.json()
        self.reads.append({"chat": unquote(req.match_info["cid"]), **body})
        if self.read_status != 200:
            return web.json_response({"error": "x"}, status=self.read_status)
        return web.json_response({"ok": True})

    async def h_ws(self, req):
        self._auth(req)
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        self.ws_connections += 1
        if self.close_ws_immediately:
            await ws.close()
            return ws
        msg = await ws.receive()
        self.subscriptions.append(json.loads(msg.data))
        self.trace.append(("ws", ""))
        await ws.send_json({"type": "ready"})
        await ws.send_json({"type": "subscriptions.updated"})
        recv = asyncio.ensure_future(ws.receive())
        get = None
        try:
            while True:
                get = asyncio.ensure_future(self.outbox.get())
                done, _ = await asyncio.wait({recv, get}, return_when=asyncio.FIRST_COMPLETED)
                if recv in done:
                    break  # client closed
                ev = get.result()
                if ev.get("type") == "__close__":
                    await ws.close()
                    break
                await ws.send_json(ev)
        finally:
            recv.cancel()
            if get is not None:
                get.cancel()  # a closed connection must not take the next event
        return ws

    def push(self, *msgs):
        self.outbox.put_nowait({"type": "message.upserted", "chatID": msgs[0]["chatID"],
                                "ids": ["$e"], "entries": list(msgs), "seq": 1, "ts": 0})

    async def drained(self):
        """Return once the adapter has handled every message pushed so far.

        It handles frames in order, so looking up the unknown chat of a last
        message means the earlier ones are finished."""
        marker = f"!drained-{len(self.chat_lookups)}:local-demochat.localhost"
        self.push(make_msg(id=marker, chatID=marker, timestamp=now_iso()))
        assert await until(lambda: marker in self.chat_lookups)


class SavedState:
    """The bot's files, as the next start would read them."""

    def __init__(self, hermes_home):
        self._dir = hermes_home / "beeper-bot"

    def _collection(self):
        return CollectedStore(self._dir / "collect", ACCOUNT)

    def messages(self, room) -> list:
        return self._collection().messages(rooms=[room]).get(room, [])

    def ids(self, room) -> set:
        return self._collection().ids(room)

    def add(self, room, *msgs):
        store = self._collection()
        for msg in msgs:
            store.append(room, msg)

    def recovery(self, room):
        return AuxState(self._dir).recovery(ACCOUNT, room)

    def set_recovery(self, room, checkpoint):
        AuxState(self._dir).set_recovery(ACCOUNT, room, checkpoint)

    def reported(self, key) -> bool:
        return AuxState(self._dir).reported(ACCOUNT, key)

    def pending_reports(self) -> dict:
        return AuxState(self._dir).pending_reports(ACCOUNT)


class RegistryCtx:
    """Mirrors PluginContext.register_platform: builds a real PlatformEntry (unknown kwargs raise)."""

    def __init__(self):
        self.entry = None

    def register_tool(self, **kwargs):
        self.tool = kwargs

    def register_platform(self, name, label, adapter_factory, check_fn, validate_config=None,
                          required_env=None, install_hint="", **entry_kwargs):
        from gateway.platform_registry import PlatformEntry, platform_registry

        self.entry = PlatformEntry(
            name=name, label=label, adapter_factory=adapter_factory, check_fn=check_fn,
            validate_config=validate_config, required_env=required_env or [],
            install_hint=install_hint, source="plugin", plugin_name="beeper-bot-platform", **entry_kwargs)
        platform_registry.register(self.entry)


async def until(cond, timeout=3.0):
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    return False


async def background_done(adapter, timeout=30.0):
    """Wait for running turns and deferred recovery to end."""
    assert await until(lambda: not adapter._session_tasks
                       and all(t.done() for t in adapter._startup_backfill), timeout)


def tg_env(monkeypatch, url):
    monkeypatch.setenv("BEEPER_BOT_TG_TOKEN", "tg-t")
    monkeypatch.setenv("BEEPER_BOT_TG_CHAT_ID", "42")
    monkeypatch.setenv("BEEPER_BOT_TG_URL", url)


def write_v1_state(hermes_home, rooms):
    """A version-1 state file: the shape older versions wrote (whole effective
    policies per room). The versioned store interprets it in place — era-filled
    keys plus the ``legacy`` provenance marker — and the next write persists it
    at the current version. Tests use this to simulate an UPGRADE from the old
    format; the store's own writes are version 2."""
    d = hermes_home / "beeper-bot"
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(
        json.dumps({"version": 1, "rooms": {ACCOUNT: rooms}}), encoding="utf-8")


class FrozenDatetime(datetime):
    frozen = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.frozen if tz is None else cls.frozen.astimezone(tz)
