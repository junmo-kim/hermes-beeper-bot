"""Owner-presence double check for rooms configured with ``leave_without_owner``.

Generic across Beeper networks: no network name, no polling. On every inbound group
message the roster is re-fetched; when the owner is missing the room is left only after
a Matrix-state double check AND an immediate roster re-verify (a roster change cancels
the attempt). The freshly fetched chat's id/accountID/type are verified again right
before the Matrix POST, and the room is tombstoned (``disabled``) in the persistent
store only on success, so a static config entry cannot reactivate it. Leaving also
blocks sends until the owner re-enrolls the room (native self mention).
"""
import asyncio
import hashlib
import logging
import time
from urllib.parse import quote

log = logging.getLogger(__name__)


def matches_chat(chat, room, account_id):
    return (chat.get("id") == room and str(chat.get("accountID") or "") == account_id
            and chat.get("type") in ("group", "single"))


async def post_leave(client, room):
    response = await client.post("/_matrix/client/v3/rooms/" + quote(room, safe="") + "/leave",
                                 json={}, timeout=10)
    response.raise_for_status()


def group(chat, account_id):
    return chat.get("type") == "group" and str(chat.get("accountID") or "") == account_id


def roster(chat):
    people = chat["participants"]
    items = people["items"]
    if people.get("hasMore") is not False or people.get("total") != len(items):
        return None
    if any(person.get("isPending") or not person.get("id") for person in items):
        return None
    ids = {person["id"] for person in items}
    if len(ids) != len(items) or sum(p.get("isSelf") is True for p in items) != 1:
        return None
    return ids


class OwnerPresence:
    def __init__(self, adapter, owner):
        self.adapter = adapter
        self.owner = owner
        self.lock = asyncio.Lock()
        self.blocked = set()
        self.last_attempt = {}

    async def get(self, path):
        response = await self.adapter._http.get(path, timeout=5)
        response.raise_for_status()
        return response.json()

    async def allows(self, room, chat):
        try:
            async with self.lock:
                self.blocked.add(room)
                if await self._check(room, chat):
                    self.blocked.discard(room)
                    return True
                return False
        except Exception as exc:
            log.warning("BeeperBot: code=presence_unknown error=%s", type(exc).__name__)
            return False

    async def _check(self, room, chat):
        key = quote(room, safe="")
        path = "/v1/chats/" + key
        if chat.get("id") != room:
            return False
        if chat.get("type") == "single":
            return True
        account_id = self.adapter.account_id
        if not group(chat, account_id):
            return False
        if any(i.get("id") == self.owner and not i.get("isPending")
               for i in chat["participants"]["items"]):
            self.last_attempt.pop(room, None)
            return True
        members = roster(chat)
        if not members or not members.intersection(self.adapter.policy_cfg.self_ids):
            return False
        if time.monotonic() - self.last_attempt.get(room, -1000) < 60:
            return False
        matrix = "/_matrix/client/v3/rooms/" + key
        state = await self.get(matrix + "/state")
        joined = {e["state_key"] for e in state if e["type"] == "m.room.member"
                  and e["content"].get("membership") in ("join", "invite")}
        bridges = [e["content"] for e in state if e["type"] == "m.bridge"]
        protocol = str(chat.get("network") or "").lower()
        if (len(bridges) != 1 or bridges[0]["protocol"]["id"] != protocol
                or self.owner in joined or not members <= joined):
            return False
        # Verify again immediately before leaving. A roster change cancels this attempt.
        fresh = await self.get(path)
        if (not matches_chat(fresh, room, account_id) or fresh["type"] != "group"
                or fresh["accountID"] != chat["accountID"] or roster(fresh) != members):
            return False
        self.last_attempt[room] = time.monotonic()
        await post_leave(self.adapter._http, room)
        self.adapter._disable_room(room)  # tombstone + cache drop + send block, only on success
        log.info("BeeperBot: code=leave_accepted chat=%s", hashlib.sha256(room.encode()).hexdigest()[:12])
        return False