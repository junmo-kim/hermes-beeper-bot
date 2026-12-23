# hermes-beeper-bot

A standalone [Hermes Agent](https://github.com/NousResearch/hermes-agent) **platform plugin** for
the [Beeper Desktop API](https://beeper.im): one dedicated-bot gateway serving **one exact
configured Beeper account** over any network that account bridges. Nothing network-specific is
hardcoded — rooms are matched by immutable room id + account id
and the bot persona comes from configuration — but per-network behaviour (mention population,
reaction keys, typing) still varies; see [Tested networks](#tested-networks).

Platform name: `beeper_bot` (deliberately distinct from the older `beeper` plugin, which is
owner-account-first and per-chat-cursor based).

What the bot can do, all opt-in per room:

- reply on mention or always (`response: mention|always|off`)
- stay a **silent observer** (`response: off`) while still collecting messages privately
- send you **private alerts** on a Telegram DM (`alerts`)
- deliver **timezone-bound daily/weekly reports** of collected data (`reports`)
- be managed with owner-only `/bot` commands from any registered room
- use English by default and support translated commands and reports

## Requirements

- Beeper Desktop (or headless Beeper Server) with its local API enabled
  (default `http://127.0.0.1:23373`).
- A bearer token for that API (`BEEPER_BOT_BEEPER_TOKEN`).
- The owner and the bot are **different accounts**: `owner` is the human's sender id, never the
  bot account's own id (connect refuses that combination with a warning).
- Hermes Agent **≥ 1.0** with plugin support (verified on hermes-agent 1.0.6). `httpx` and
  `websockets` ship with Hermes. Note: the PyPI `hermes-agent` line (0.x) predates the
  `gateway.platforms._shared` API this plugin imports — install from the git tag instead
  (see [Development](#development-tests--ci)).

## Quickstart (secure opt-in)

Starting minimal is safe: no room is served until you register one, unknown DMs are owner-only,
and slash commands belong to the owner alone.

1. Install the plugin:

   ```bash
   hermes plugins install junmo-kim/hermes-beeper-bot/beeper_bot --no-enable
   ```

   Hermes shows an unreviewed-source warning when you install directly from a repository.
   You can also copy the `beeper_bot/` directory into your Hermes home's `plugins/` directory.
2. Enable the platform in `config.yaml`:

   ```yaml
   plugins:
     enabled: [beeper-bot-platform]
   platforms:
     beeper_bot:
       enabled: true
       beeper_url: "http://127.0.0.1:23373"   # or env BEEPER_BOT_BEEPER_URL (env wins)
       beeper_token: "..."                    # or env BEEPER_BOT_BEEPER_TOKEN (env wins)
       allow_from: ["@you:example.org"]       # DM senders the gateway serves (core gate)
       allow_admin_from: ["@you:example.org"] # slash-command admins: owner only
       user_allowed_commands: []              # non-admins run no slash commands
       group_allow_admin_from: ["@you:example.org"]
       group_user_allowed_commands: []
       extra:
         account_id: "your-accountID"   # required: the exact Beeper account to serve
         owner: "@you:example.org"      # required: owner sender id (commands, presence)
         self_ids: ["@bot:beeper.com"]  # configured bot aliases
         # language: ko                 # optional: Korean user-visible output (default en)
   ```

3. Restart the gateway, then DM the bot `/bot status`. No room exists yet, so the bot consumes
   the command and answers with the not-registered notice — a consumed reply proves the whole
   chain (loader → platform → owner gate) works.
4. Serve your first room, either explicitly:

   ```yaml
       extra:
         rooms:
           "!family-room:example.org":
             response: mention
             access: everyone
             toolsets: []               # no host tools: see the warning below
   ```

   …or dynamically: with `enroll_owner: true`, the owner's *native* self mention of an unknown
   group enrolls it with the default policy (ordinary text never enrolls).

   **Warning — omitted `toolsets` means host tools.** A room without an explicit `toolsets`
   runs the platform-default toolset, which includes `terminal`, `file`, `code_execution`,
   `browser`, `cronjob` and `computer_use`: everyone with send access can direct an agent
   holding those tools. `access: everyone` rooms that should stay conversational want
   `toolsets: []` (or a narrow list like `[beeper_bot_members]`); accept the defaults only
   when the room's members are trusted with the host.

5. Grow from there: `alerts`, `collect`, `reports`, and notification settings all
   live under `extra` — see [`config.example.yaml`](config.example.yaml) for the fully commented
   version of every knob.

### Finding the ids

| id | where to find it |
|----|------------------|
| `account_id` | `GET {beeper_url}/v1/accounts` → `items[].accountID` (match exactly; the gateway serves only this one) |
| `owner` | the HUMAN owner's sender id — the `senderID` of a message they sent the bot, or a room's `participants` item. NOT the bot account's own `user.id`: with `owner` equal to the bot's id every owner message classifies as self and connect refuses with a warning |
| `self_ids`, bot aliases | `user.id` values from `/v1/accounts` (your account's own id is added to `self_ids` automatically on connect) |
| room `chatID` | `GET {beeper_url}/v1/chats` → `items[].id` (e.g. `!family-room:example.org`) |
| sender ids (`users`, `names`) | `senderID` on an inbound message, or a room's `participants` items |
| Telegram `chat_id` | the positive numeric DM id (e.g. via a bot like @userinfobot, or the bot's `getUpdates`); groups (`-100…`), channels and `@usernames` are rejected |

`allow_from` / `BEEPER_BOT_ALLOWED_USERS` need **exact sender ids** (never display names):
bootstrap with the owner's `user.id` from `/v1/accounts` — that alone makes the owner's DMs and
commands work — then add other members from a room's `participants` items as their DMs need
serving. Remember the intersection: an owner left off a configured list loses DM access like
anyone else. `BEEPER_BOT_ALLOWED_USERS` is the **platform-wide** list: when set it gates groups
too, and it **wins over** `allow_from` — a sender removed from the env list stops being served
everywhere, never widened back by a stale extra list.

`validate_config` rejects a configuration without an exact `account_id` or without an `owner`:
an empty account would silently match every account and an empty owner would leave `/bot`
commands ungranted.

## Use cases

**1. Family-room assistant.** The bot answers when mentioned, and sends you a private Telegram alert for each eligible message.

```yaml
rooms:
  "!family-room:example.org":
    response: mention
    access: everyone
    toolsets: []               # conversational room: no host tools
    alerts: all
notify:
  telegram:
    enabled: true              # plus BEEPER_BOT_TG_TOKEN and the numeric chat_id
```


**2. Silent observer.** Collect messages and receive Telegram alerts and a daily report
without sending replies, reactions or typing indicators to the room.

```yaml
rooms:
  "!family-room:example.org":
    response: "off"        # quote off: YAML 1.1 parses the bare word as a boolean
    alerts: all
    collect: true
notify:
  telegram:
    enabled: true
reports:
  timezone: "Asia/Seoul"
  daily:
    enabled: true
    at: "08:00"
```

**3. Owner-only DM bot.** No rooms at all: unknown DMs fall back to `access: owner`, so only you
can reach the bot, with owner-only `/bot` management commands.

## Gateway sender settings (secure defaults)

The platform sits behind Hermes' core sender gate, and the adapter declares its **own intake
policy** to the core (`enforces_own_access_policy`, allowlist scope for DMs and groups): every
sender passes the adapter's per-room policies and the DM allowlist intersection at intake, so
the core trusts that verdict per room instead of re-checking config lists against the sender id.

- `BEEPER_BOT_ALLOWED_USERS` / `GATEWAY_ALLOWED_USERS`: the **platform-wide** sender list. When
  configured it gates groups and DMs alike at the core, and it **wins over** `allow_from` — a
  sender removed from the env list stops being served everywhere, never widened back by a stale
  extra list. Entries may be comma-separated or a JSON list literal (what `hermes config set`
  writes); the adapter and the core parse them identically and read the same profile-scoped env.
- `allow_from` / `allowed_users` (extra): the DM-side core list. For DMs it **intersects** the
  room's `access` policy — it never widens it: a sender outside the configured list is dropped
  before commands, reactions, observation and dispatch, so unauthorized DMs are completely
  silent (not even a command refusal). Groups keep their own room-policy gate, and with no list
  configured anywhere the room policies decide DMs alone.
- `group_allow_from` (extra): a legacy GROUP-only gate the adapter reads itself (the core
  stopped reading it once this plugin enforced its own access policy). BOTH legacy entry shapes
  work, intersected — nothing widens: entries shaped like room ids (leading `!`) restrict
  **which rooms** are served (a listed room keeps serving; unlisted rooms go quiet), and the
  remaining entries restrict **senders** (exact ids or `*`). Both apply to backfilled history
  too; rooms still belong under `rooms` for everything else.
- `BEEPER_BOT_ALLOW_ALL_USERS` / `GATEWAY_ALLOW_ALL_USERS`: open the core gate to everyone
  (room policies still apply).
- `allow_admin_from` / `group_allow_admin_from`: set these to the **owner id only** so only the
  owner can run slash commands (built-in and plugin), in DM and group scope respectively.
- `user_allowed_commands` / `group_user_allowed_commands`: keep both **empty** so non-admins get
  only the always-allowed floor (`/help`, `/whoami`).
- Groups need no chat-id allowlist: register them under `rooms` (or enroll with `enroll_owner`)
  — the adapter's room policies are the group gate.

## Rooms, commands and policies

- A room is served when it is explicitly configured (`rooms`) or dynamically enrolled (the
  stored `enrolled` marker). A stored command delta alone does NOT keep a room alive: removing
  a room from the config unregisters it even if `/bot` commands once touched it, and a room
  whose config entry is invalid (typo'd keys included) is denied on EVERY path — the stored
  marker included — before enrollment or fallback, for the very first message and every one
  after. An invalid entry denies access AND reports but purges NOTHING: fixing the typo
  brings the collected records back (only an explicit collect-off or a leave drops them).
  Unknown DMs fall back to `access: owner` (DMs are restricted by default).
- **Enrollment**: with `enroll_owner: true`, the owner's *native* self mention of an unknown
  group enrolls it; ordinary text never enrolls, and an invalid config entry rejects the
  mention. A re-enrolled CONFIGURED room writes no dynamic authority — the mention only
  clears the leave tombstone and the room runs on its own config from that message. Set
  `room_defaults: {toolsets: []}` (as the examples do) when enrollment should stay
  host-tool-free — an enrolled room without an override would otherwise run the platform
  default toolset.
- **`/bot` commands** are consumed by the adapter (never forwarded to the agent), including by
  unapproved senders. Only the exact configured owner id executes them — a matching display name
  never grants owner powers. An **unregistered room answers the owner only**: a stranger's
  command (help included) is consumed silently, so the bot never introduces itself into rooms
  nobody registered it for. In registered rooms a non-owner sender gets a consumed refusal;
  unauthorized DM senders never get even that (see DMs).
  - `/bot status`, `/bot response always|mention|off`, `/bot access everyone|allowlist|owner`,
    `/bot allow|deny <exact sender id or unambiguous @name>`, `/bot alerts off|all`,
    `/bot collect on|off`, `/bot report`, `/bot leave`.
  - Commands persist ONLY the axes they changed (sparse deltas merged onto earlier ones), never
    a copied snapshot: `/bot allow`/`deny` store per-user grants/denials applied on top of the
    configured allowlist, so removing a user from YAML later still revokes them while the
    command's grant survives.
  - `/bot leave` re-fetches `/v1/chats/{room}`, verifies `id`/`accountID`/`type`, POSTs the
    Matrix leave, and only on success writes a **disabled tombstone**: the room goes quiet even
    if static config still lists it, sends are blocked, and the owner's next native mention
    re-enrolls it.
- **Owner presence** (`leave_without_owner`): on every inbound group message the roster is
  re-fetched; when the owner is missing, a Matrix-state double check plus an immediate roster
  re-verify must agree before the room is left (same fresh-chat validation as `/bot leave`).
  No polling, and the check never touches another account's state.
- **Policy layering**: `room_defaults` < `rooms.<id>` < the stored deltas. Partial room entries
  and partial policies inherit defaults safely; an invalid room value drops that room's override
  with a warning instead of poisoning the rest.
- **YAML enum values**: `response`/`access`/`memory`/`alerts` accept their mode names as strings.
  YAML 1.1 parses bare `off`/`on`/`yes`/`no` as booleans — the plugin honours an unquoted `off`
  as the `off` mode and rejects an ambiguous `on`/`yes` (a room entry drops with a warning; a
  bad `room_defaults` value fails loudly at startup). Quoting (`response: "off"`) always works.
  The examples quote the ambiguous ones.
- **Language**. Set `extra.language` to a compiled locale such as `ko` for Korean.
  English (`en`) is the default. Unknown locales warn and fall back to English.
  This setting controls command replies, status, member labels and reports. Command
  names, policy values, log codes and message matching stay the same.
- Every gate is account-bound: messages, commands, presence and the members tool only ever see
  the one configured `account_id`, and room state is keyed by account + room id.

Per-room state persists in `<hermes_home>/beeper-bot/state.json` (atomic writes, 0700 dir /
0600 file) and survives reloads. The file is **version 2**, and each stored entry records its
provenance instead of copying inherited values:

- `enrolled: true` — the room was dynamically enrolled (the only stored fact that keeps an
  unconfigured room known; re-enrolling a room that is still in `rooms` writes NO marker — it
  only clears the tombstone, so the config keeps deciding its fate);
- `disabled: true` — the leave tombstone;
- sparse policy keys — exactly the axes a command changed (nothing inherited is copied, so a
  later config edit still reaches every untouched axis);
- `user_adds` / `user_removes` — per-user allow/deny deltas merged onto the configured
  allowlist (the newer command wins for a user in both lists);
- `cap` — a converted legacy entry's persistent permission CEILING (`access`/`users`/
  `toolsets`): intersected on EVERY read, so a later config tightening still reaches the room
  instead of the conversion freezing it. The toolset intersection is the canonical one
  everywhere: `None` is TOP (no limit — the platform default is the widest value a ceiling
  can narrow, so a list ceiling still applies to a config that names NO toolsets) and `[]`
  is BOTTOM (no tools). A command that changes a permission axis lifts that axis from the
  cap (the access command lifts both principal axes); a user allow/deny changes ONLY the
  named principal in the ceiling — the rest of it survives, so a principal denied in the old
  build never rides back in through someone else's command.

**Version-1 files load in place** (no migration pass): every entry is interpreted as an
old-era full policy — keys added after that era fill with the restrictive defaults (an
ambiguous entry never silently collects or alerts), and its permission axes may not widen the
current config (the strictest side of `access`/`toolsets` wins; allowlists intersect; the
stricter stored side rides with its own users). The first write persists the normalized state
at version 2; the first COMMAND on a legacy entry converts it — the legacy permission
restriction becomes the persistent `cap` above and the command's value applies immediately.
One upgrade direction loses information: a v1 enrollment leaves no `enrolled` marker, so an
enrolled room that is NOT in `rooms` closes on upgrade and its collected records are purged
(logged as `room_unregistered_dropped`) — re-add the room under `rooms` or mention the bot
again to bring it back. The closure never widens permissions.

### Upgrading and rolling back room state

Before upgrading, pause the gateway and back up the current plugin, configuration and
`<hermes_home>/beeper-bot/state.json` together. Record whether the state file existed.
Keep the backup private (directory mode 0700, file mode 0600).

Older builds cannot read version 2. To roll back, keep the gateway offline, save the
current state separately, and restore the matching pre-upgrade plugin, configuration
and state. Before reconnecting, reconcile changes since the backup, especially denied
users, tool restrictions, collection settings and rooms the bot has left. If no compatible
backup exists, keep the affected rooms offline until you can reconstruct and verify their
policies. Deleting or moving the state file alone discards overrides and leave records,
which can reopen configured rooms.

## DMs

DMs follow the same response gates as groups (`response: mention` requires addressing the bot;
`always` answers everything) and are restricted to the owner by default (`access: owner` for
unknown DM chats). The mention gate applies to REGISTERED chats (`rooms`): an unknown DM is
never mention-gated — its owner messages dispatch under the owner-only policy, and ordinary
text never enrolls it (only a LEFT (tombstoned) DM re-enrolls when the owner writes again, or
it is added under `rooms`). Sender-name mapping (`names`) renames known senders; unmapped
senders fall back to the reported sender name, then to the raw id. A DM sender outside the
configured core allowlist (`allow_from`, or the platform-wide `BEEPER_BOT_ALLOWED_USERS` when
set — it wins), intersected with the room's `access`, gets complete silence: no command
refusals, no reactions, no observation, no dispatch.

## Tools and sessions

- `toolsets_for_source` per room: unset → platform default; explicit `[]` → **no tools**;
  a scoped list always carries `no_mcp` so Hermes never silently re-enables every MCP server.
  An explicit room list is the UPPER BOUND of the final selection: the member toolset ships
  inside the platform's own default bundle (`hermes-beeper_bot`), so a room that OMITS the
  list still gets the member query by default, and a room that LISTS it gets exactly that.
  Hermes can expand presets such as `coding` into several toolsets. The adapter compares
  the tools they provide against the room's allowed tools before dispatch.

  If Hermes adds tools outside that list, the bot skips the model turn and logs
  `drop_toolset_ceiling`. Check these two cases if a restricted room stops replying.

  - A new plugin may be enabled automatically. Review and save the profile's choices
    with `hermes tools` to update `known_plugin_toolsets`.
  - Hermes 1.0.6 can add `x_search` when `XAI_API_KEY` is present, even for `[]` or
    `[beeper_bot_members]`. Saving tool choices does not fix this case. Run the
    gateway in a profile without that key if these rooms must exclude `x_search`.

  Keep the profile and tool configuration stable during a turn. Hermes resolves tools
  again after the adapter checks them.
- `beeper_bot_current_members` toolset (`beeper_bot_members`, registered by default): reports
  the current group's member count and display names **including the bot itself**. It reads the
  room from the authorized session context (never an agent-supplied id), only serves the current
  `beeper_bot` group of the configured account, and marks partial rosters as such.
- **Memory**: `memory: user` gives each participant their own session (Hermes default
  `group_sessions_per_user: true` — keep it); `memory: shared` collapses the whole group into
  one shared session via `source.shared_session = True`.

## Replies and attachments

Replies to messages with attachments, and messages carrying attachments themselves, are
downloaded and enriched into the event: images and voice become media, documents extract to
text where a reader exists (`.txt`, `.csv`, `.pdf`, `.xls`, `.xlsx`), and the FIRST attachment
is the one processed. Only senders who passed the access gate get their attachments forwarded;
a failed or oversized download degrades to a placeholder instead of dropping the message.
A reply to another message also carries that message's text to the model as a quote, as other
Hermes platforms do. The reply's own attachment takes precedence over the quoted message's.
If the original cannot be read, the model is told so.
Beeper returns formatted text as HTML; the model, reports and alerts get it as plain text, with
link addresses kept.
In outgoing text, single tildes are escaped so that Beeper does not strike out ranges such as
`30~50`; `~~strikethrough~~` still works.
Outgoing FILE sends are not implemented — the gateway's failure notice stands in for them.

Set `BEEPER_BOT_ATTACHMENT_MAX_BYTES` in the gateway environment to a positive integer
in bytes. For example, `52428800` limits each file to 50 MiB. An unset or invalid value
uses the default of 95 MiB (99614720 bytes) for HTTP downloads and mounted files.
Hermes can impose separate image and audio limits. Document extraction has its own
memory limit, so a large file may download successfully but fail extraction.

For local `file://` attachments, set `BEEPER_MEDIA_ROOT` to the exact absolute
attachment directory on the Beeper host. If the assets API cannot serve that
directory, mount only that account's attachment directory read-only and set
`BEEPER_MEDIA_MOUNT` to its absolute path inside the gateway. This gives the
gateway access to files from all chats in that directory. The plugin accepts
only normalized **direct, non-hidden children** of the root: a raw `..` segment
or a symlink resolving outside the root is refused, and the resolved URI is what
gets served. With `BEEPER_MEDIA_MOUNT` set, the gateway additionally maps the
file itself read-only (one link, no symlink at open time); without it, the Beeper
server resolves the URI and applies its own file checks. Leave both variables
unset to disable local file URLs.

## Observation: collection, alerts and reports

Every authorized message of a **registered** room is observed, mention or not — EXCEPT the
owner's own executed `/bot` control commands (a control command acts on the room, it is not
conversation about it). Unregistered chats are never monitored; deleted, stale, duplicate and
text-less events never are either — and a deletion also REMOVES the stored copy, live or seen
during recovery history, so collection and reports follow the chat instead of preserving a
deleted message. A non-text
message WITH attachments (an image, a voice note) is observed like any other. Backfilled
history passes the same gates before a write:
exact account, non-self identity, the room's sender access (plus the DM core-allowlist
intersection in DM rooms), the same text-or-attachments content rule as live intake, and a
page-boundary policy re-check (against a freshly fetched roster for presence rooms) stops all
later writes when the room turns off, is left, or is presence-blocked mid-fetch.

Independent per-room knobs ride alongside that observation (`response` never gates them, and
they never gate each other):

- **`response: off`** turns the room into a silent observer: nothing dispatches, and every room
  send is blocked — replies, command replies, reactions and typing acks alike (the block takes
  effect immediately, so even the `/bot response off` confirmation is swallowed).
- **`collect`** (opt-in, default off) stores the room's messages privately in
  `<hermes_home>/beeper-bot/collect/` (one owner-only JSONL per account, atomic writes,
  0600/0700). Retention is bounded on both axes (`collect_retention_days`,
  `collect_retention_max`; newest records survive). Messages are deduped by id; gap recovery
  fills missed newer messages from Beeper's **paginated history** at startup, on every
  WebSocket reconnect and when `/bot collect on` runs, following the documented
  list-endpoint contract (cursor/direction only, `hasMore` honored, bounded page walk). Every
  backfilled message passes the live-equivalent gates above before a write. With collection
  off **no message content is persisted at all**; toggling a room off purges its stored
  records AND its recovery position (a left room purges on leaving, and startup
  reconfiguration purges rooms that stopped being collectible), and an in-flight
  recovery pass of a purged room writes nothing more — not even a checkpoint.
  A full disk never blocks startup: the purge compaction failure logs and the
  in-memory purge stands (the old records stop being reportable at once).
  Re-enabling collection stores the latest history page, which can include messages
  sent while collection was off. A room re-enrolled after a leave starts from the
  re-enrollment message instead — neither path resurrects the pre-purge position.
  A room whose config entry is INVALID (a typo) is the exception: denied on every
  path, purged nowhere — the fixed config restores the records.
- **`alerts`** (`off|all`, default off) privately notifies the owner for each
  eligible live message when set to `all`. Older `important` and `urgent` settings
  are treated as `off` with a warning. Remove obsolete `classify` settings on upgrade.
- **`mark_read`** (opt-in, default off) posts a read receipt — the exact incoming message id —
  for every eligible inbound message: known rooms (an owner-enrolled room included) and
  authorized DMs, whatever the reply or mention verdict says — and, in groups, whatever the
  access verdict says (a DM sender's access verdict is enforced by the intersection before the
  receipt fires). Independently of observation. Deleted, stale, duplicate, left (tombstoned —
  until re-enrolled) and backfilled-history messages never mark; a valid live sticker marks
  exactly once (deduped). Fail-safe: a short per-request timeout, failures logged, the inbound
  flow never breaks over the receipt. Backwards compatible: stored entries without the field
  load unchanged. Read receipts are **best-effort**: remote networks may apply read state
  lazily, so a receipt can lag on bridged chats; `mark_read_delay_seconds` adds an optional
  per-receipt pause (default `0`).

**Private notifications** go to one fixed destination: a Telegram DM
(`BEEPER_BOT_TG_TOKEN` + a configured **positive numeric** `chat_id`; groups, channels and
@usernames are rejected). Secrets come from env (extra values also accepted); nothing ever
sends into the source room. A text longer than Telegram's per-message cap is split at line
boundaries into successive messages, measured in **UTF-16 code units** (Telegram's own unit —
an emoji counts as two, so a code-point split could still be refused): a big report delivers
instead of failing with HTTP 400 forever; a retry of a partially delivered long text sends
ONLY the missing parts, so the owner DM never re-receives an already-delivered head. Alerts
are replay-safe: a bounded persisted id set prevents re-alerting the same message across
restarts, and messages older than `stale_seconds` never alert.

**Reports** are built from collected data only (never an uncollected, left or collect-off
room, never a live lookup): per-room message counts, top talker, active time range, and
candidate action items and decisions picked out by pattern. Schedules are timezone-bound
(`reports.timezone`, default UTC): a daily report covers the previous completed day, a weekly report the previous completed ISO week; each period is delivered exactly once (restart-safe
keys), a missed occurrence fires on the next tick, a **failed delivery retries on the next
tick instead of being silently lost** — and the failed period survives a restart too (its key
and bounds persist per account; the body rebuilds from the currently collectible rooms), and
an empty period is marked without spamming.
`/bot report` (owner, from a registered room) delivers the last 24 hours to the private
channel **only** — the requesting room never receives report content, not even as a
fallback; its reply is a content-free command result.

## Validation & troubleshooting

`validate_config` rejects a missing `account_id`/`owner` at load. Everything else reports
stable log codes (room ids hashed, never raw text):

| symptom | code | meaning / fix |
|---|---|---|
| bot silent in a group | `drop_group_not_allowed` | the room is neither configured nor stored — register it (`rooms` or owner mention with `enroll_owner`) |
| bot ignores a mention | `drop_not_addressed` | the network did not populate `mentions` and no name matched — add `bot_names`/`mention_patterns` |
| a room policy does nothing | `room_config_invalid` | unknown key, bad mode, or an ambiguous bare `on`/`yes` value — check the logged field; quote enum values |
| no private alerts/reports | `report_no_channel`, `notify_telegram_incomplete` | Telegram token or numeric `chat_id` missing — both must be set (env or extra) |
| Telegram target rejected | `notify_telegram_dm_only` | the configured `chat_id` is a group/channel/@username — use the positive numeric DM id |
| a reply is missing or late | `send_failed` | `uncertain=False`: Beeper refused the message or could not be reached, and Hermes retries it. `uncertain=True`: it may already be in the room, so it is not sent again |
| reports keep retrying | `report_retry` | a scheduled delivery failed and the period key stays open until it succeeds |
| wrong account's messages ignored | `drop_other_account`, `chat_other_account` | the message/chat belongs to another Beeper account than `account_id` |
| gateway will not connect | `beeper_unreachable`, `accounts_lookup_failed` | Beeper Desktop/Server down or the URL/token wrong |
| state or collection errors | `state_unwritable`, `collect_unreadable` | Hermes home permissions or a corrupt store file |

Other codes (`alert_sent`, `history_backfilled`, `leave_*`, `ws_reconnect`, …) follow the same
`code=<stable name>` convention in the gateway log.

## Tested networks

The plugin was tested with one Beeper bridge. Live checks covered account and chat
lookup, WebSocket connectivity, and plugin loading in Hermes Agent 1.0.6. Other
bridges have not been verified. Mention metadata, reactions, and typing indicators
can vary by network.

CI uses a simulated Beeper Desktop API. Tests cover message handling, history
pagination, and room departure without sending messages to real chats or leaving
real rooms. These tests do not establish compatibility with every bridge.

## Translations

Runtime translation uses Python gettext. Babel is only needed to build catalogs.
From the repository root, with a virtual environment active, run

```bash
python -m pip install Babel==2.19.0
python scripts/catalogs.py
```

To add a language, replace `fr` below with its locale code. Start from the template,
translate the `msgstr` entries, and preserve command names and named placeholders.
Fill every plural form required by your locale.

```bash
pybabel init -i beeper_bot/locales/beeper_bot.pot -d beeper_bot/locales -D beeper_bot -l fr
# Edit beeper_bot/locales/fr/LC_MESSAGES/beeper_bot.po
python scripts/catalogs.py
```

Submit both the new `.po` file and its compiled `.mo` file, because Hermes installs
plugins straight from a commit. CI validates every language and checks that the `.mo`
files are current. To use the translation, set `extra.language`
to the locale code and reload the plugin. No Python registration is needed.

After changing English source strings, refresh the template and update the catalogs.
Review any fuzzy matches before compiling.

```bash
pybabel extract --omit-header --no-location --sort-output -o beeper_bot/locales/beeper_bot.pot beeper_bot
pybabel update -i beeper_bot/locales/beeper_bot.pot -d beeper_bot/locales -D beeper_bot
python scripts/catalogs.py
```

## Development: tests & CI

The suite is mock-based and hermetic (see above). Two reproducible local paths:

**Portable (matches CI).** Use Python 3.14 and uv to install Hermes v1.0.6 in editable
mode. The override matches the upstream Pillow pin.

```bash
git clone --depth 1 --branch v1.0.6 https://github.com/NousResearch/hermes-agent /tmp/hermes-agent
uv venv --python 3.14 .venv
printf 'Pillow==13.0.0\n' > /tmp/overrides.txt
uv pip install --python .venv/bin/python --override /tmp/overrides.txt \
  -e /tmp/hermes-agent pytest pytest-asyncio ruff==0.17.8 aiohttp pyyaml reportlab openpyxl pypdf Babel==2.19.0
.venv/bin/python scripts/catalogs.py
# CI pins ruff 0.17.8 (.github/workflows/ci.yml); use the same version locally so a
# lint pass here and there mean the same thing.
.venv/bin/ruff check --isolated --select E9,F,B beeper_bot tests
.venv/bin/python -m pytest -q        # asyncio mode comes from pytest.ini
```

**Project-local (real Hermes image).** A local harness can run the same suite inside the real
Hermes Docker image (mounted read-only, no network) plus a loader smoke check against the real
Hermes plugin registry.

**CI** (`.github/workflows/ci.yml`) runs lint + the suite on `ubuntu-latest` with Python 3.14
and hermes-agent `v1.0.6` and `v1.0.8`, least privilege (`permissions: contents: read`), no secrets, no
write token. Live verification is intentionally not part of CI: the loader smoke check and the
Beeper Server health probe (`GET /v1/info`) are the live-side checks; verify message delivery separately in a dedicated test chat.
When upgrading Hermes, check tool selection, background turn cleanup and the delivery
ledger against the new release. The adapter relies on internal gateway hooks for these.

## Limitations

- **One account per gateway.** Run two instances for two Beeper accounts.
- **No typing indicator.** Most bridged networks have no typing API; pending messages get a ✅
  reaction instead, finalized into a fitting reaction (or removed) when the reply sends. A ✅
  belongs to its own turn: a legitimately long turn (past `stale_seconds`) keeps its entry —
  the stale window only bounds entries no running turn owns — and a queue-cap eviction or
  prune removes the ✅ with the entry while a bounded per-room memory keeps the entry's
  finalization identity, so the turn's `[[react:...]]` marker still lands on its own message
  after the live entry is gone (a ghost without a marker finalizes nothing visible).
- **Reactions are validated per chat.** The six keys (❤️ 👍 ✅ 😆 😮 😢) are the
  compatibility fallback used when a chat's metadata carries no capability info.
  When it does, `capabilities.allowedReactions` **replaces** the palette for that
  chat entirely: advertised keys beyond the six (🎉, ZWJ sequences, skin tones)
  work end to end — `[[react:EMOJI]]` markers, keyword reactions and the ✅ ack
  alike — under the exact advertised spelling (VS16 aliases like ❤/❤️ resolve
  through one normalized key; the first advertised spelling wins). A marker the
  chat does not accept is dropped, never substituted; an explicitly disabled chat
  (`capabilities: false`, `capabilities.reaction: false`, `allowedReactions:
  false`, or an empty list) sends no reactions at all.
- **No out-of-process sender.** Sends route through the live gateway adapter (so cron and
  proactive sends inherit presence, tombstone and policy gates); a standalone cron process
  without the gateway cannot send.
- **Mentions are network-dependent.** Some bridged networks do not always populate
  `mentions`; `bot_names`/`mention_patterns` compensate, but a bare `@name` in text is only a
  hint, never an instruction. A dispatch strips only the mention that names THIS bot — in an
  `always` room somebody else's leading mention stays part of the message, so it never reads
  as if it were addressed to the bot.
- **Chat metadata is trusted only when it matches**: a chat whose `accountID` differs from the
  configured account is rejected (treated as unknown), and presence/leave re-verify against a
  freshly fetched chat before acting.
- **Owner presence assumes a complete roster and a single bridge.** The auto-leave double check
  needs the participants page to be complete (`hasMore: false`) and the room's Matrix state to
  carry exactly one `m.bridge` whose protocol matches the chat's network. A paginated roster
  without the owner on the first page blocks the room instead of leaving it, and pure-Matrix
  rooms (no `m.bridge`, or a bridge whose protocol id differs from the network name) never
  auto-leave either — with the owner absent their messages are blocked (no observation, no
  dispatch, no sends) instead of auto-leaving; the owner's return unblocks the room.
- **`mark_read_delay_seconds` is bounded**: a non-finite (`nan`/`inf`), negative or above-30
  value warns (`mark_read_delay_invalid`) and degrades to off or the cap — an endless pause
  would stall the sequential inbound loop.
- **History recovery** starts with the newest page and follows `oldestCursor` while
  `hasMore` is true. It stops at the original time boundary, the retention cutoff or
  the end of history. Missing or repeated cursors stop the walk. Before live messages
  arrive, the bot saves each room’s boundary in `aux-state.json`. It checkpoints
  interrupted walks and retries failed requests with bounded backoff.

  **Repeated interruptions can leave gaps.** If recovery itself is interrupted
  several times in a row, the next run may resume from a saved cursor without
  checking the newest page. Messages missed during a later outage may then
  remain missing from the collection and its reports. Live replies and room
  permissions are unaffected.

  If a checkpoint write fails, the bot logs a warning and continues connecting
  and handling messages. Recovery progress may be lost on restart.
  If the server rejects a saved cursor, recovery restarts once from the newest page
  with the original time boundary.
- **Collected text is snippet-bound** (1000 chars per record) and reports are heuristic
  (pattern-based candidates, no LLM summarization). Scheduled reports retry a failed private
  delivery every tick until a channel recovers (logged as `report_retry`); a transiently
  failed period stays pending across restarts (key + bounds on disk, never the message body)
  and is rebuilt from the currently collectible rooms; an on-demand
  report never falls back into the requesting room.
- **Alert delivery is best-effort**: each eligible message is marked before delivery;
  a Telegram outage loses that alert instead of retrying forever (no replayed alerts by
  design), and every attempt is logged with its delivery result.
- **Uncertain replies are not repeated**: if Beeper times out or answers with a server
  error other than 503, the reply may already be in the room. The bot logs `send_failed`
  with `uncertain=True` and does not send it again, so a reply that never arrived stays
  missing. Two Hermes paths can still repeat such a reply, marked as a possible
  duplicate: streaming (`streaming.enabled`, off by default) and the later redelivery of
  a reply that Beeper first refused.
- **Startup recovery** has a shared 20-second budget, including metadata and roster
  requests. Remaining work continues in the background (`code=backfill_done`).
  Scheduled reports wait for recovery to finish. If retries run out, reports use
  the available records. Messages arriving during a failed initial WebSocket
  connection may be missed.
- **Deletion** can fail if storage is unavailable. A failed write leaves the message
  in the collection even after restart.
- **Slow-handler disconnects are survivable**: under a heavy batch of messages each taking
  seconds to handle, the WebSocket can drop mid-drain (keepalive pressure); delivery resumes
  on the next connection.
- **Participant names resolve against a cached roster**: `/bot allow @name` matches names known
  before the restart; a brand-new participant needs their exact id until the cache refreshes.
- **Multi-word bot names**: `/bot` commands typed after a bot name containing a space are not
  consumed as commands and reach the agent instead (the verified-mention prefix regex strips
  `@word` tokens).
- **`max_message_length` is registered, not enforced by the adapter**: long texts post as one
  message; whether a given network rejects them is network-dependent.
- **Stored room state is versioned and provenance-first**: commands persist only the axes they
  changed plus per-user allow/deny deltas (nothing inherited is copied), enrollment is an
  explicit `enrolled` marker, and leaving writes the `disabled` tombstone. A VERSION-1 entry
  (an old-era full policy) cannot widen the current config — the strictest side of
  `access`/`toolsets` wins, allowlists intersect, a stricter stored side rides with its own
  users — while its behaviour axes stay as stored; keys added after that era fill with the
  restrictive defaults, and an explicit config `collect: false`/`alerts: off` still switches a
  legacy room off. The first command converts a legacy entry so the command applies; its
  permission restriction survives the conversion as the persistent `cap` ceiling, intersected
  on every read (a later config tightening still bites; a command that changes a permission
  axis lifts that axis). Clearing a tombstone (re-enroll, or editing `state.json`) is the only
  way back, even for rooms still listed in `rooms`. See
  [Upgrading and rolling back room state](#upgrading-and-rolling-back-room-state).

## License

[MIT](LICENSE)
