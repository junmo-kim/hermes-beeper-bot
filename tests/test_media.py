"""Attachment tests for beeper_bot.attachments using a fake HTTP client."""
import io
import os

import httpx
import pytest

pytest.importorskip("gateway.platforms.base")

from gateway.platforms.event import MessageType

from beeper_bot import attachments
from beeper_bot.attachments import (CHUNK, DEFAULT_ATTACHMENT_MAX_BYTES, FAILED, QUOTE_FAILED, asset_url,
                                    download, enrich, enrich_direct)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class FakeEvent:
    def __init__(self):
        self.channel_context = None
        self.media_urls = []
        self.media_types = []
        self.message_type = None


class FakeResponse:
    def __init__(self, payload=None, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}

    def raise_for_status(self):
        if self.status_code // 100 != 2:
            raise RuntimeError("status %d" % self.status_code)

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, message=None, chunks=(), content_length=None, get_error=None):
        self.message = message
        self.chunks = list(chunks)
        self.content_length = content_length
        self.get_error = get_error
        self.get_paths = []
        self.stream_calls = []
        self.seen_size = None

    async def get(self, path, timeout=None):
        self.get_paths.append(path)
        if self.get_error:
            raise self.get_error
        return FakeResponse(self.message)

    def stream(self, method, path, params=None, timeout=None):
        self.stream_calls.append({"method": method, "path": path, "params": params})
        outer = self

        class Ctx:
            async def __aenter__(self):
                return _Stream(outer)

            async def __aexit__(self, *exc):
                return False

        return Ctx()


class _Stream(FakeResponse):
    def __init__(self, outer):
        super().__init__()
        self._outer = outer
        if outer.content_length is not None:
            self.headers["content-length"] = str(outer.content_length)

    async def aiter_bytes(self, size):
        self._outer.seen_size = size
        for chunk in self._outer.chunks:
            yield chunk


def item(**kw):
    base = {"id": "mxc://srv/asset1", "type": "FILE", "fileSize": 41}
    base.update(kw)
    return base


def reply_message(att_list, **kw):
    msg = {"id": "mid", "chatID": "room", "attachments": att_list}
    msg.update(kw)
    return msg


def test_asset_url_allows_mxc_and_localmxc():
    assert asset_url({"id": "mxc://srv/abc"}) == "mxc://srv/abc"
    assert asset_url({"srcURL": "localmxc://srv/xyz"}) == "localmxc://srv/xyz"


def test_asset_url_rejects_arbitrary_urls():
    for value in ("https://x.example/y.png", "http://x/y", "/v1/local/abc", "mxc://"):
        with pytest.raises(ValueError):
            asset_url({"id": value, "srcURL": value})


def test_asset_url_file_requires_env_root(monkeypatch, tmp_path):
    monkeypatch.delenv(attachments.MEDIA_ROOT_ENV, raising=False)
    file_uri = (tmp_path / "note.txt").as_uri()
    with pytest.raises(ValueError):
        asset_url({"id": file_uri})
    monkeypatch.setenv(attachments.MEDIA_ROOT_ENV, str(tmp_path))
    assert asset_url({"id": file_uri}) == file_uri


def test_asset_url_file_root_is_exact(monkeypatch, tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    monkeypatch.setenv(attachments.MEDIA_ROOT_ENV, str(root))
    inside = root / "clip.ogg"
    outside = tmp_path / "clip.ogg"
    hidden = root / ".clip.ogg"
    assert asset_url({"id": inside.as_uri()}) == inside.as_uri()
    for bad in (outside, hidden):
        with pytest.raises(ValueError):
            asset_url({"id": bad.as_uri()})


@pytest.mark.asyncio
async def test_download_streams_with_bounded_chunks():
    client = FakeClient(chunks=[b"a" * CHUNK, b"b" * 10])
    target = io.BytesIO()
    await download(client, item(), target)
    assert client.stream_calls[0]["path"] == "/v1/assets/serve"
    assert client.stream_calls[0]["params"] == {"url": "mxc://srv/asset1"}
    assert client.seen_size == CHUNK
    assert target.tell() == 0  # rewound for the caller
    assert target.getvalue() == b"a" * CHUNK + b"b" * 10


@pytest.mark.asyncio
async def test_download_rejects_content_length_over_budget(monkeypatch):
    monkeypatch.setenv("BEEPER_BOT_ATTACHMENT_MAX_BYTES", "128")
    client = FakeClient(chunks=[b"a"], content_length=129)
    with pytest.raises(OverflowError):
        await download(client, item(), io.BytesIO())
    assert client.seen_size is None  # rejected before reading the body


@pytest.mark.asyncio
async def test_download_overflow_midstream(monkeypatch):
    monkeypatch.setenv("BEEPER_BOT_ATTACHMENT_MAX_BYTES", "1024")
    client = FakeClient(chunks=[b"x" * 1024, b"y" * 1024])
    with pytest.raises(OverflowError):
        await download(client, item(), io.BytesIO())


@pytest.mark.asyncio
async def test_download_empty_is_error():
    with pytest.raises(ValueError):
        await download(FakeClient(chunks=[]), item(), io.BytesIO())


@pytest.mark.asyncio
async def test_enrich_reply_image():
    client = FakeClient(reply_message([item(fileName="pic.png", mimeType="image/png")]),
                        chunks=[PNG])
    event = FakeEvent()
    await enrich(client, "room", "mid", event)
    assert client.get_paths == ["/v1/chats/room/messages/mid"]
    assert event.message_type == MessageType.PHOTO
    assert event.media_types == ["image/png"]
    assert len(event.media_urls) == 1 and os.path.isfile(event.media_urls[0])
    assert open(event.media_urls[0], "rb").read() == PNG


@pytest.mark.asyncio
async def test_enrich_reply_audio():
    client = FakeClient(reply_message([item(fileName="clip.ogg", type="AUDIO")]),
                        chunks=[b"OggS" + b"\x00" * 60])
    event = FakeEvent()
    await enrich(client, "room", "mid", event)
    assert event.message_type == MessageType.VOICE
    assert len(event.media_urls) == 1 and os.path.isfile(event.media_urls[0])


@pytest.mark.parametrize("name, mime, expected", [
    ("Scan 1.pdf", "application/pdf", "application/pdf"),
    ("note.txt", "text/plain; charset=utf-8", "text/plain"),
    ("견적서.hwp", "application/octet-stream", "application/octet-stream"),
    ("archive.zip", "", "application/zip"),
    ("photo.heic", "image/heic", "application/octet-stream"),  # not an image Hermes can show
    ("no-extension", "", "application/octet-stream"),
])
async def test_files_reach_the_agent_unchanged(name, mime, expected):
    data = b"%PDF-1.7 \x00\xff original bytes"
    client = FakeClient(reply_message([item(fileName=name, mimeType=mime)]), chunks=[data])
    event = FakeEvent()
    await enrich(client, "room", "mid", event)
    assert event.message_type == MessageType.DOCUMENT
    assert event.media_types == [expected]
    assert event.media_urls[0].endswith("_" + name)
    assert open(event.media_urls[0], "rb").read() == data
    assert event.channel_context is None  # reading the file is the agent's job


async def test_agent_is_told_where_the_file_is():
    from gateway.run import GatewayRunner

    client = FakeClient(chunks=[b"%PDF-1.7"])
    event = FakeEvent()
    await enrich_direct(client, {"attachments": [item(fileName="Scan 1.pdf")]}, event)
    text = GatewayRunner._prepend_inbound_document_notes(event, "read this")
    assert "Scan 1.pdf" in text and event.media_urls[0] in text


@pytest.mark.parametrize("name, mime, kind", [
    ("clip.mp4", "video/mp4", MessageType.VIDEO),
    ("voice.aac", "", MessageType.VOICE),
    ("", "", MessageType.VOICE),
])
async def test_video_and_voice_kinds(name, mime, kind):
    data = b"\xff\xf1\x50\x80" + bytes(60)
    client = FakeClient(chunks=[data])
    event = FakeEvent()
    await enrich_direct(client, {"attachments": [item(fileName=name, mimeType=mime, type="audio")]}, event)
    assert event.message_type == kind
    assert open(event.media_urls[0], "rb").read() == data


@pytest.mark.asyncio
async def test_enrich_rejects_a_wrong_account_original():
    """The linked-message lookup fetches by id alone: an original belonging to
    ANOTHER account must not enrich this event (the direct path gets its
    account guarantee from intake; the linked path checks it here)."""
    client = FakeClient(reply_message([item(fileName="pic.png", mimeType="image/png")],
                                      accountID="other-account"),
                        chunks=[PNG])
    event = FakeEvent()
    await enrich(client, "room", "mid", event, "demo-account")
    assert event.message_type is None and not event.media_urls
    # the same original enriches when the account matches (and the check is
    # opt-in: an empty expected account keeps the legacy behavior)
    await enrich(client, "room", "mid", event, "other-account")
    assert event.message_type == MessageType.PHOTO


async def test_every_attachment_is_forwarded():
    client = FakeClient(reply_message([item(fileName="a.png", mimeType="image/png"),
                                       item(fileName="bad.pdf", id="https://x.example/bad.pdf"),
                                       item(fileName="b.pdf")]),
                        chunks=[PNG])
    event = FakeEvent()
    await enrich(client, "room", "mid", event)
    assert event.message_type == MessageType.PHOTO
    assert event.media_types == ["image/png", "application/pdf"]
    assert all(os.path.isfile(path) for path in event.media_urls)
    assert event.channel_context == FAILED  # one failure does not lose the others


@pytest.mark.asyncio
async def test_enrich_skips_missing_deleted_and_mismatched():
    for message in ({"id": "mid", "chatID": "room", "attachments": []},
                    {"id": "mid", "chatID": "room", "isDeleted": True, "attachments": [item()]},
                    {"id": "other", "chatID": "room", "attachments": [item()]},
                    {"id": "mid", "chatID": "elsewhere", "attachments": [item()]}):
        client = FakeClient(message, chunks=[PNG])
        event = FakeEvent()
        await enrich(client, "room", "mid", event)
        assert event.channel_context is None
        assert client.stream_calls == []


@pytest.mark.asyncio
async def test_enrich_get_failure():
    client = FakeClient(get_error=RuntimeError("boom"))
    event = FakeEvent()
    await enrich(client, "room", "mid", event)
    assert event.channel_context == QUOTE_FAILED


@pytest.mark.asyncio
async def test_enrich_oversize_declared(monkeypatch):
    monkeypatch.setenv("BEEPER_BOT_ATTACHMENT_MAX_BYTES", "512")
    client = FakeClient(reply_message([item(fileName="big.txt", fileSize=513)]), chunks=[b"a"])
    event = FakeEvent()
    await enrich(client, "room", "mid", event)
    assert "512 bytes" in event.channel_context
    assert client.stream_calls == []


@pytest.mark.asyncio
async def test_enrich_oversize_streamed(monkeypatch):
    monkeypatch.setenv("BEEPER_BOT_ATTACHMENT_MAX_BYTES", "1024")
    client = FakeClient(reply_message([item(fileName="big.txt", fileSize=0)]), chunks=[b"x" * 2048])
    event = FakeEvent()
    await enrich(client, "room", "mid", event)
    assert "1024 bytes" in event.channel_context


@pytest.mark.asyncio
async def test_enrich_bad_asset_url():
    client = FakeClient(reply_message([item(id="https://x.example/a.png", srcURL="")]), chunks=[b"a"])
    event = FakeEvent()
    await enrich(client, "room", "mid", event)
    assert event.channel_context == FAILED


@pytest.mark.asyncio
async def test_enrich_direct_image():
    client = FakeClient(chunks=[PNG])
    event = FakeEvent()
    await enrich_direct(client, {"attachments": [item(fileName="pic.png", mimeType="image/png")]}, event)
    assert client.get_paths == []  # no reply lookup needed
    assert event.message_type == MessageType.PHOTO
    assert event.media_types == ["image/png"]


@pytest.mark.asyncio
async def test_enrich_direct_without_attachments():
    client = FakeClient(chunks=[PNG])
    event = FakeEvent()
    await enrich_direct(client, {}, event)
    await enrich_direct(client, {"attachments": []}, event)
    assert event.channel_context is None
    assert client.stream_calls == []


@pytest.mark.asyncio
async def test_enrich_direct_error():
    client = FakeClient(chunks=[])  # empty stream -> ValueError -> FAILED
    event = FakeEvent()
    await enrich_direct(client, {"attachments": [item(fileName="x.txt")]}, event)
    assert event.channel_context == FAILED


@pytest.mark.asyncio
async def test_enrich_direct_rejects_arbitrary_url():
    client = FakeClient(chunks=[b"a"])
    event = FakeEvent()
    await enrich_direct(client, {"attachments": [item(id="https://x.example/a.png", srcURL="")]}, event)
    assert event.channel_context == FAILED
    assert client.stream_calls == []


async def test_mounted_asset_is_bounded_and_confined(tmp_path, monkeypatch):
    root = tmp_path / "source"
    mount = tmp_path / "mount"
    mount.mkdir()
    monkeypatch.setenv("BEEPER_MEDIA_ROOT", str(root))
    monkeypatch.setenv("BEEPER_MEDIA_MOUNT", str(mount))
    (mount / "blob").write_bytes(PNG)
    (mount / "link").symlink_to(mount / "blob")
    client = FakeClient()
    target = io.BytesIO()
    await download(client, {"id": (root / "blob").as_uri()}, target)
    assert target.read() == PNG
    for name in ("link", "dir/blob", "../blob", ".hidden", "missing"):
        with pytest.raises((OSError, ValueError)):
            await download(client, {"id": (root / name).as_uri()}, io.BytesIO())
    monkeypatch.setenv("BEEPER_BOT_ATTACHMENT_MAX_BYTES", str(len(PNG)-1))
    with pytest.raises(OverflowError):
        await download(client, {"id": (root / "blob").as_uri()}, io.BytesIO())
    assert not client.stream_calls


@pytest.mark.parametrize("value", ["0", "-1", "invalid"])
async def test_invalid_attachment_limit_uses_default(monkeypatch, value, caplog):
    monkeypatch.setenv("BEEPER_BOT_ATTACHMENT_MAX_BYTES", value)
    client = FakeClient(chunks=[b"a"], content_length=DEFAULT_ATTACHMENT_MAX_BYTES + 1)
    with pytest.raises(OverflowError):
        await download(client, item(), io.BytesIO())
    assert "invalid_attachment_max_bytes" in caplog.text


async def test_raised_limit_accepts_larger_declared_size(monkeypatch):
    monkeypatch.setenv("BEEPER_BOT_ATTACHMENT_MAX_BYTES", str(DEFAULT_ATTACHMENT_MAX_BYTES + 1))
    target = io.BytesIO()
    await download(FakeClient(chunks=[b"a"], content_length=DEFAULT_ATTACHMENT_MAX_BYTES + 1),
                   item(fileSize=DEFAULT_ATTACHMENT_MAX_BYTES + 1), target)
    assert target.read() == b"a"


def test_asset_url_rejects_traversal_and_nondirect_files(tmp_path, monkeypatch):
    root = tmp_path / "media"
    (root / "sub").mkdir(parents=True)
    (root / "secret.jpg").write_bytes(b"x")
    (root / "sub" / "p.jpg").write_bytes(b"y")
    outside = tmp_path / "out"
    outside.mkdir()
    (outside / "q.jpg").write_bytes(b"z")
    (root / "link").symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("BEEPER_MEDIA_ROOT", str(root))

    assert asset_url({"srcURL": (root / "secret.jpg").as_uri()}) == (root / "secret.jpg").as_uri()
    for bad in (root / "sub" / ".." / "secret.jpg",  # raw traversal segment
                root / "sub" / "p.jpg",              # not a direct child
                root / "link" / "q.jpg"):            # symlink resolves outside the root
        with pytest.raises(ValueError):
            asset_url({"srcURL": bad.as_uri()})


def test_asset_url_relative_root_and_percent_traversal(tmp_path, monkeypatch):
    root = tmp_path / "media"
    root.mkdir()
    (root / "pic.jpg").write_bytes(b"x")
    monkeypatch.setenv("BEEPER_MEDIA_ROOT", "media")
    monkeypatch.chdir(tmp_path)  # the CWD-resolved root WOULD match the item
    with pytest.raises(ValueError):
        asset_url({"srcURL": (root / "pic.jpg").as_uri()})
    monkeypatch.setenv("BEEPER_MEDIA_ROOT", str(root))
    with pytest.raises(ValueError):
        asset_url({"srcURL": "file:///srv/%2e%2e/pic.jpg"})  # percent-encoded traversal
    assert asset_url({"srcURL": (root / "pic.jpg").as_uri()}) == (root / "pic.jpg").as_uri()


def test_copy_mounted_accepts_a_symlinked_root(tmp_path, monkeypatch):
    from beeper_bot.attachments import _copy_mounted
    real = tmp_path / "real_media"
    real.mkdir()
    (real / "pic.png").write_bytes(b"png-data")
    link = tmp_path / "link_media"
    link.symlink_to(real, target_is_directory=True)
    mount = tmp_path / "mount"
    mount.mkdir()
    (mount / "pic.png").write_bytes(b"png-data")  # the flat read-only mount holds the file
    monkeypatch.setenv("BEEPER_MEDIA_ROOT", str(link))
    uri = asset_url({"srcURL": (link / "pic.png").as_uri()})
    assert uri == (real / "pic.png").as_uri()  # the resolved real path
    target = io.BytesIO()
    try:
        _copy_mounted(uri, str(mount), target, limit=1024)
    except ValueError:
        pytest.fail("the mount copy rejected the symlinked root's resolved uri")
    assert target.getvalue() == b"png-data"


async def test_default_limit_accepts_exactly_95_mib():
    class Counter:
        def __init__(self):
            self.size = 0

        def write(self, chunk):
            assert len(chunk) <= CHUNK
            self.size += len(chunk)

        def seek(self, pos):
            assert pos == 0

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(380):
                yield bytes(256 * 1024)
            if extra:
                yield b'x'

    def serve(request):
        return httpx.Response(200, stream=Stream())

    async with httpx.AsyncClient(base_url='http://test', transport=httpx.MockTransport(serve)) as client:
        item = {'id': 'mxc://example/file'}
        extra = False
        target = Counter()
        await download(client, item, target)
        assert target.size == 95 * 1024 ** 2 == DEFAULT_ATTACHMENT_MAX_BYTES
        extra = True
        with pytest.raises(OverflowError):
            await download(client, item, Counter())
