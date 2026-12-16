"""Web chat ref (mention) chips, rich image rendering, lazy loading, and HTTP caching."""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from pathlib import Path

import httpx
import pytest

from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
)
from nika.core.attachments import AttachmentStore, format_attachments_block
from nika.im.feishu import FeishuAdapter
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def _write_auth_hash(path: Path, password: str) -> Path:
    salt = b"\x33" * 16
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 1000)
    path.write_text(
        json.dumps(
            {"password_hash": f"pbkdf2_sha256$1000${salt.hex()}${digest.hex()}"}
        ),
        encoding="utf-8",
    )
    return path


def _png_bytes(w: int = 64, h: int = 32) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + b"\x10\x20\x30" * w for _ in range(h))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 1))
        + chunk(b"IEND", b"")
    )


async def _authed_client(tmp_path: Path):
    store = AttachmentStore(tmp_path / "atts")
    ledger = NikaLedger(str(tmp_path / "db.sqlite"))
    auth = SingleUserAuth.from_file(
        _write_auth_hash(tmp_path / "auth.json", "pass-123")
    )
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(
            scheduler=None,  # type: ignore[arg-type]
            allowlist=frozenset(),
        ),
        auth=auth,
        ledger=ledger,
        attachments=store,
    )
    app = create_http_app(deps)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test.local"
    )
    login = await client.post("/auth/login", json={"password": "pass-123"})
    assert login.status_code == 200
    return store, ledger, client


async def test_bitmap_attachment_served_inline_with_etag_and_304(
    tmp_path: Path,
) -> None:
    store, ledger, client = await _authed_client(tmp_path)
    try:
        png_ref = store.save_bytes(
            "web:t1", '图 "a";.png', "image/png", _png_bytes(80, 40)
        )
        svg_ref = store.save_bytes(
            "web:t1", "evil.svg", "image/svg+xml", b"<svg onload=alert(1)>"
        )
        txt_ref = store.save_bytes("web:t1", "notes.txt", "text/plain", b"hi")

        r1 = await client.get(f"/api/attachments/{png_ref.attachment_id}")
        assert r1.status_code == 200
        cd = r1.headers["content-disposition"]
        assert cd.startswith("inline;")
        fname_part = cd.split(";", 1)[1].split('="', 1)[1][:-1]
        assert "\r" not in cd and "\n" not in cd
        assert ";" not in fname_part
        assert r1.headers["x-content-type-options"] == "nosniff"
        etag = r1.headers.get("etag", "")
        assert etag.startswith('"') and etag.endswith('"')
        assert "no-cache" in r1.headers.get("cache-control", "")
        assert "private" in r1.headers.get("cache-control", "")
        assert "Cookie" in r1.headers.get("vary", "")

        r2 = await client.get(
            f"/api/attachments/{png_ref.attachment_id}",
            headers={"If-None-Match": etag},
        )
        assert r2.status_code == 304
        assert not r2.content
        assert r2.headers.get("etag") == etag

        r3 = await client.get(
            f"/api/attachments/{png_ref.attachment_id}",
            headers={"If-None-Match": '"other-tag"'},
        )
        assert r3.status_code == 200

        for ref in (svg_ref, txt_ref):
            rs = await client.get(f"/api/attachments/{ref.attachment_id}")
            assert rs.status_code == 200
            assert rs.headers["content-disposition"].startswith("attachment")
            assert rs.headers["x-content-type-options"] == "nosniff"
            assert (
                rs.headers["content-security-policy"]
                == "sandbox; default-src 'none'"
            )
    finally:
        await client.aclose()
        await ledger.close()


async def test_history_turns_include_compact_attachment_metadata(
    tmp_path: Path,
) -> None:
    store, ledger, client = await _authed_client(tmp_path)
    try:
        tk = "web:hist_att"
        await ledger.ensure_thread(thread_key=tk, source="web")
        ref = store.save_bytes(
            f"{tk}:s1", "diagram.png", "image/png", _png_bytes(120, 60)
        )
        prompt = (
            "看下 @[file:scratch/flow.png] @coder\n\n"
            + format_attachments_block([ref])
            + "\n- missing:att_deadbeef (gone.png, image/png)"
        )
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=f"{tk}:1",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt=prompt,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        r = await client.get(f"/api/threads/{tk}/history")
        assert r.status_code == 200
        turns = r.json()["turns"]
        target = next(t for t in turns if t["task_id"] == dec.task.task_id)
        atts = target.get("attachments") or []
        assert len(atts) == 1
        att = atts[0]
        assert att["attachment_id"] == ref.attachment_id
        assert att["filename"] == "diagram.png"
        assert att["mime_type"] == "image/png"
        assert att["url"] == f"/api/attachments/{ref.attachment_id}"
        assert (att.get("width"), att.get("height")) == (120, 60)
        assert "local_path" not in att
    finally:
        await client.aclose()
        await ledger.close()


def test_chat_image_source_allowlist_and_external_gating() -> None:
    out = _run_node(
        f"import {{ resolveChatImageSource }} from '{_STATIC}ref_render.js';\n"
        + r"""
const ctx = { threadKey: 'web:t1', workspaceTarget: 'wt_src' };
const cases = {
  wsRel: resolveChatImageSource('scratch/flow.png', ctx),
  wsAbs: resolveChatImageSource('/Users/user/proj/docs/pic.jpeg', ctx),
  wsSvg: resolveChatImageSource('scratch/vector.svg', ctx),
  wsTraversal: resolveChatImageSource('../../etc/passwd.png', ctx),
  att: resolveChatImageSource('/api/attachments/att_123abc', ctx),
  extHttps: resolveChatImageSource('https://example.com/a.png', ctx),
  protoRel: resolveChatImageSource('//evil.example/a.png', ctx),
  js: resolveChatImageSource('javascript:alert(1)', ctx),
  jsEncoded: resolveChatImageSource('java\nscript:alert(1)', ctx),
  dataHtml: resolveChatImageSource('data:text/html,<script>alert(1)</script>', ctx),
  dataImg: resolveChatImageSource('data:image/png;base64,AAAA', ctx),
  blob: resolveChatImageSource('blob:http://localhost/uuid', ctx),
  rawApi: resolveChatImageSource('/api/threads/web%3At1/workspace/raw?path=scratch%2Fa.png&target=wt_src', ctx),
};
process.stdout.write(JSON.stringify(cases));
"""
    )
    assert out["wsRel"]["kind"] == "workspace", out
    ws_prefix = "/api/threads/web%3At1/workspace/raw?"
    assert out["wsRel"]["src"].startswith(ws_prefix)
    assert "path=scratch%2Fflow.png" in out["wsRel"]["src"]
    assert "target=wt_src" in out["wsRel"]["src"]
    assert out["wsSvg"]["kind"] == "blocked"
    assert out["wsTraversal"]["kind"] == "blocked"
    assert out["att"] == {
        "kind": "attachment", "src": "/api/attachments/att_123abc"
    }
    assert out["extHttps"]["kind"] == "external"
    assert out["extHttps"]["host"] == "example.com"
    assert out["protoRel"]["kind"] == "external"
    for key in ("js", "jsEncoded", "dataHtml", "dataImg", "blob"):
        assert out[key]["kind"] == "blocked", (key, out[key])
        assert not out[key].get("src")
    assert out["rawApi"]["kind"] == "workspace"


def test_mount_chat_images_lazy_external_gate_and_error_note() -> None:
    out = _run_node(
        f"import {{ mountChatImages, createChatImageLazyLoader }} from '{_STATIC}ref_render.js';\n"
        + f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        + r"""
const observed = [];
const loaded = [];
globalThis.IntersectionObserver = class {
  constructor(cb) { this.cb = cb; }
  observe(el) { observed.push(el); }
  unobserve() {}
  disconnect() {}
};
const md = [
  '![流程图](scratch/flow.png)',
  '![附件](/api/attachments/att_9)',
  '![外部](https://tracker.example/p.png)',
  '![坏协议](javascript:alert(1))',
].join('\n\n');
const host = fakeDoc.createElement('div');
const tmp = fakeDoc.createElement('div');
tmp.innerHTML = renderMarkdown(md);
// Build real FakeEl <img> nodes mirroring sanitized markdown output
for (const [alt, src] of [
  ['流程图', 'scratch/flow.png'],
  ['附件', '/api/attachments/att_9'],
  ['外部', 'https://tracker.example/p.png'],
  ['坏协议', 'javascript:alert(1)'],
]) {
  const p = fakeDoc.createElement('p');
  const im = fakeDoc.createElement('img');
  im.setAttribute('alt', alt);
  im.setAttribute('src', src);
  p.appendChild(im);
  host.appendChild(p);
}
const noImgHost = fakeDoc.createElement('div');
noImgHost.textContent = 'plain paragraph';
const skipped = mountChatImages(noImgHost, fakeDoc, { threadKey: 'web:t1' });
const lazy = createChatImageLazyLoader();
const previews = [];
const count = mountChatImages(host, fakeDoc, {
  threadKey: 'web:t1',
  observeImage: (im) => lazy.observe(im),
  onPreviewPath: (p) => previews.push(p),
  onOpenAttachment: (a) => previews.push(a.url),
});
const imgs = host.querySelectorAll('img');
const beforeViewport = imgs.map((im) => im.getAttribute('src'));
// Simulate only first image entering viewport
lazy.cb([{ target: imgs[0], isIntersecting: true }]);
const afterOneVisible = imgs.map((im) => im.getAttribute('src'));
const extBtn = host.querySelector('.chat-img-external');
const blockedNote = host.querySelector('.chat-img-blocked');
// Error fallback
imgs[0].listeners.error();
const errNote = host.querySelector('.chat-img-error');
process.stdout.write(JSON.stringify({
  skipped, count, observed: observed.length,
  beforeViewport, afterOneVisible,
  extBtnText: extBtn ? extBtn.textContent : '',
  blockedText: blockedNote ? blockedNote.textContent : '',
  errText: errNote ? errNote.textContent : '',
  lazyAttrs: imgs.slice(0, 2).map((im) => [im.getAttribute('loading'), im.getAttribute('decoding')]),
}));
"""
    )
    assert out["skipped"] == 0
    assert out["count"] == 2, out
    assert out["observed"] == 2
    assert out["beforeViewport"] == [None, None, None], out
    ws_prefix = "/api/threads/web%3At1/workspace/raw?"
    assert out["afterOneVisible"][0].startswith(ws_prefix)
    assert out["afterOneVisible"][1] is None
    assert "tracker.example" in out["extBtnText"]
    assert out["blockedText"]
    assert "流程图" in out["errText"]
    assert out["lazyAttrs"] == [["lazy", "async"], ["lazy", "async"]]


def test_sent_user_mentions_render_chips_and_skip_code_and_escapes() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        + r"""
const selected = [];
const feed = makeFeedView(FeedView, {
  onSelectThread: (tk) => selected.push(tk),
});
const text = '@coder 看 @[file:scratch/pic.png] 和 @[file:src/a.py] 以及 @[thread:web:xyz | 评审] '
  + '\\@eval \\@[file:escaped.png] `@[file:inline.png]`\n```py\n@[file:fence.png]\n```';
feed.appendUserMessage(text, 't1', { specialist: 'main' });
const view = feed.turns.get('t1');
const chips = view.root.querySelectorAll('.ref-chip');
const data = chips.map((c) => ({
  id: c.dataset.mentionId,
  kind: c.className,
  text: c.querySelector('.ref-text')?.textContent,
  wsPath: c.getAttribute('data-ws-path'),
  preview: c.getAttribute('data-ws-preview'),
}));
const threadChip = chips.find((c) => c.dataset.mentionId === 'thread:web:xyz');
threadChip.listeners.click({ preventDefault() {} });
// Copy must return raw prompt unchanged
view.userLines[0].copyBtn.onclick({ stopPropagation() {} });
process.stdout.write(JSON.stringify({
  count: chips.length, data, selected,
  rawText: view.userLines[0].raw,
  plain: (() => {
    feed.appendUserMessage('hello world', 't2');
    return feed.turns.get('t2').root.querySelectorAll('.ref-chip').length;
  })(),
}));
"""
    )
    assert out["count"] == 4, out
    ids = [d["id"] for d in out["data"]]
    assert ids == [
        "agent:coder",
        "file:scratch/pic.png",
        "file:src/a.py",
        "thread:web:xyz",
    ], out
    assert out["data"][1]["wsPath"] == "scratch/pic.png"
    assert out["data"][1]["preview"] == "1"
    assert out["data"][2]["wsPath"] == "src/a.py"
    assert out["data"][2]["preview"] is None
    assert out["selected"] == ["web:xyz"]
    assert "\\@eval" in out["rawText"]
    assert out["plain"] == 0


def test_inline_code_image_path_sets_preview_attribute() -> None:
    out = _run_node(
        f"import {{ linkifyInlineCodePaths, bindWorkspacePathLinks }} from '{_STATIC}path_links.js';\n"
        + r"""
globalThis.NodeFilter = { SHOW_TEXT: 4 };
const host = fakeDoc.createElement('div');
const code = fakeDoc.createElement('code');
code.appendChild(fakeDoc.createTextNode('看图 scratch/flow.png 和代码 src/a.py'));
host.appendChild(code);
linkifyInlineCodePaths(host, fakeDoc);
const previews = [];
const opens = [];
bindWorkspacePathLinks(host, {
  onPreviewPath: (p) => previews.push(p),
  onOpenPath: (p) => opens.push(p),
});
const btns = host.querySelectorAll('button');
for (const b of btns) {
  host.listeners.click({ target: b, preventDefault() {} });
}
process.stdout.write(JSON.stringify({
  previews, opens,
  attrs: btns.map((b) => [b.getAttribute('data-ws-path'), b.getAttribute('data-ws-preview')]),
}));
"""
    )
    assert out["previews"] == ["scratch/flow.png"], out
    assert out["opens"] == ["src/a.py"], out


def test_history_and_sse_attachment_dedup() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        + r"""
const att = {
  attachment_id: 'att_same', filename: 'a.png', mime_type: 'image/png',
  width: 200, height: 100, url: '/api/attachments/att_same',
};
const feed = makeFeedView(FeedView, { currentThread: () => 'web:t' });
feed.applyEvent({ kind: 'attachment', task_id: 't1', specialist: 'main', payload: att });
feed.applyEvent({ kind: 'attachment', task_id: 't1', specialist: 'main', payload: att });
const liveCount = feed.turns.get('t1').root.querySelectorAll('.att-out').length;
// History backfill for an already-live turn (pre-history key path)
feed._preHistoryKeys = new Set(['t1']);
feed.historicalOnly = true;
feed.loadHistoryTurn({
  task_id: 't1', kind: 'ingress', specialist: 'main', prompt: 'hi',
  status: 'settled', attachments: [att],
});
const afterBackfill = feed.turns.get('t1').root.querySelectorAll('.att-out').length;
const img = feed.turns.get('t1').root.querySelector('.att-out')?.querySelector('img');
process.stdout.write(JSON.stringify({
  liveCount, afterBackfill,
  ratio: img ? img.style.aspectRatio : '',
  lazy: img ? img.getAttribute('loading') : '',
}));
"""
    )
    assert out["liveCount"] == 1, out
    assert out["afterBackfill"] == 1, out
    assert out["ratio"] == "200 / 100"
    assert out["lazy"] == "lazy"


def test_task_started_before_post_echo_still_hydrates_attachments() -> None:
    """A1: task_started SSE renders prompt before POST echo returns attachments."""
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        + r"""
const att = {
  attachment_id: 'att_race', filename: 'shot.png', mime_type: 'image/png',
  width: 100, height: 50, url: '/api/attachments/att_race',
};
const prompt = '看图 @[file:scratch/a.png]';
const feed = makeFeedView(FeedView, { currentThread: () => 'web:t' });
// 1. SSE task_started arrives BEFORE HTTP POST /messages resolves
feed.applyEvent({
  kind: 'task_started', task_id: 't_race', specialist: 'main', session_id: 's1',
  payload: { kind: 'ingress', prompt, status: 'running' },
});
// 2. HTTP POST resolves -> appendUserMessage with attachments
feed.appendUserMessage(prompt, 't_race', {
  specialist: 'main', sessionId: 's1', attachments: [att],
});
const view = feed.turns.get('t_race');
const attsBeforeHistory = view.root.querySelectorAll('.att-out').length;
// 3. Duplicate history backfill & SSE attachment must not duplicate
feed.historicalOnly = true;
feed.loadHistoryTurn({
  task_id: 't_race', kind: 'ingress', specialist: 'main', session_id: 's1',
  status: 'settled', prompt, attachments: [att],
});
process.stdout.write(JSON.stringify({
  attsBeforeHistory,
  atts: view.root.querySelectorAll('.att-out').length,
  lines: view.root.querySelectorAll('.user-line').length,
}));
"""
    )
    assert out == {"attsBeforeHistory": 1, "atts": 1, "lines": 1}, out


def test_user_line_selection_copy_preserves_raw_mention_tokens() -> None:
    """A2: selecting a sent user line and pressing Cmd+C copies raw @[...] text."""
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        + r"""
const feed = makeFeedView(FeedView, { currentThread: () => 'web:t' });
const raw = '@coder 看 @[file:scratch/flow.png]';
feed.appendUserMessage(raw, 't1', { specialist: 'main' });
const line = feed.turns.get('t1').root.querySelector('.user-line');
const content = line.querySelector('.user-line-text');
fakeDoc.getSelection = () => ({
  isCollapsed: false, anchorNode: content, focusNode: content,
});
const clip = {};
let prevented = false;
const handler = line.listeners?.copy || line.oncopy;
handler({
  clipboardData: { setData: (t, v) => { clip[t] = v; } },
  preventDefault: () => { prevented = true; },
});
process.stdout.write(JSON.stringify({ clip, prevented }));
"""
    )
    assert out["prevented"] is True, out
    assert out["clip"]["text/plain"] == "@coder 看 @[file:scratch/flow.png]", out


def test_streaming_tail_preserves_inflight_chat_image_node() -> None:
    """A3: streaming deltas in the same paragraph must not recreate <img>."""
    out = _run_node(
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        + f"import {{ mountChatImages, createChatImageLazyLoader }} from '{_STATIC}ref_render.js';\n"
        + r"""
const observed = [];
globalThis.IntersectionObserver = class {
  observe(el) { observed.push(el); }
  unobserve() {}
  disconnect() {}
};
const lazy = createChatImageLazyLoader();
const host = fakeDoc.createElement('div');
function buildDom(md) {
  const p = fakeDoc.createElement('p');
  const m = md.match(/!\[([^\]]*)\]\(([^)]+)\)/);
  if (m) {
    const idx = md.indexOf(m[0]);
    if (idx > 0) p.appendChild(fakeDoc.createTextNode(md.slice(0, idx)));
    const im = fakeDoc.createElement('img');
    im.setAttribute('alt', m[1]);
    im.setAttribute('src', m[2]);
    p.appendChild(im);
    const rest = md.slice(idx + m[0].length);
    if (rest) p.appendChild(fakeDoc.createTextNode(rest));
  } else {
    p.textContent = md;
  }
  return [{ key: JSON.stringify([['paragraph', md]]), html: '', dom: p }];
}
const fakeRender = (text) => buildDom(text);
const view = new MarkdownStreamView(fakeDoc, host, { render: fakeRender });
view.onBlockMounted = (el) => mountChatImages(el, fakeDoc, {
  threadKey: 'web:t1', observeImage: (im) => lazy.observe(im), lazyLoader: lazy,
});
view.update('前文 ![图](scratch/flow.png)', true);
const firstImg = host.querySelector('img');
lazy.cb([{ target: firstImg, isIntersecting: true }]);
firstImg.complete = false; // slow image still downloading
const srcAfterFirst = firstImg.getAttribute('src');
view.update('前文 ![图](scratch/flow.png) 后续 delta 1', true);
const secondImg = host.querySelector('img');
view.update('前文 ![图](scratch/flow.png) 后续 delta 1 delta 2', true);
const thirdImg = host.querySelector('img');
process.stdout.write(JSON.stringify({
  sameNode1: firstImg === secondImg,
  sameNode2: firstImg === thirdImg,
  srcKept: thirdImg.getAttribute('src') === srcAfterFirst,
  observedCount: observed.length,
}));
"""
    )
    assert out["sameNode1"] is True and out["sameNode2"] is True, out
    assert out["srcKept"] is True, out
    assert out["observedCount"] == 1, out


def test_mount_chat_images_idempotent_on_repeated_mount() -> None:
    """B4: calling mountChatImages twice on the same host is a no-op."""
    out = _run_node(
        f"import {{ mountChatImages, createChatImageLazyLoader }} from '{_STATIC}ref_render.js';\n"
        + r"""
const observed = [];
globalThis.IntersectionObserver = class {
  observe(el) { observed.push(el); }
  unobserve() {}
  disconnect() {}
};
const host = fakeDoc.createElement('p');
for (const [alt, src] of [['懒图', 'scratch/a.png'], ['外链', 'https://x.example/b.png']]) {
  const im = fakeDoc.createElement('img');
  im.setAttribute('alt', alt);
  im.setAttribute('src', src);
  host.appendChild(im);
}
const lazy = createChatImageLazyLoader();
const opts = { threadKey: 'web:t1', observeImage: (im) => lazy.observe(im), lazyLoader: lazy };
const first = mountChatImages(host, fakeDoc, opts);
const imgBefore = host.querySelector('img');
const second = mountChatImages(host, fakeDoc, opts);
const imgAfter = host.querySelector('img');
process.stdout.write(JSON.stringify({
  first, second, observed: observed.length,
  sameNode: imgBefore === imgAfter,
  blocked: host.querySelectorAll('.chat-img-blocked').length,
  extBtns: host.querySelectorAll('.chat-img-external').length,
  lazyKept: imgAfter?.dataset?.lazySrc || '',
}));
"""
    )
    assert out["first"] == 1 and out["second"] == 0, out
    assert out["observed"] == 1 and out["sameNode"] is True, out
    assert out["blocked"] == 0 and out["extBtns"] == 1, out
    assert "workspace/raw" in out["lazyKept"], out


async def test_history_corrupt_image_header_does_not_500(
    tmp_path: Path,
) -> None:
    """B5: malformed image headers fall back to unknown dimensions, never 500."""
    store, ledger, client = await _authed_client(tmp_path)
    try:
        tk = "web:corrupt_att"
        await ledger.ensure_thread(thread_key=tk, source="web")
        # Valid WebP signature prefix but truncated VP8X payload
        corrupt = b"RIFF\x20\x00\x00\x00WEBPVP8X\x0a\x00\x00\x00"
        ref = store.save_bytes(f"{tk}:s1", "bad.webp", "image/webp", corrupt)
        await ledger.accept_ingress(
            IngressEnvelope(
                event_id=f"{tk}:1",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt="坏图\n\n" + format_attachments_block([ref]),
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        r = await client.get(f"/api/threads/{tk}/history")
        assert r.status_code == 200
        atts = r.json()["turns"][0]["attachments"]
        assert len(atts) == 1 and "width" not in atts[0]
    finally:
        await client.aclose()
        await ledger.close()


def test_probe_attachment_dims_swallows_decoder_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import struct

    from nika.web import http_client_api as api

    img = tmp_path / "bad.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    def _boom(_head: bytes) -> tuple[int, int]:
        raise ValueError("corrupt header")

    monkeypatch.setattr(api, "probe_image_dimensions", _boom)
    assert api._probe_attachment_dims(str(tmp_path), "bad.png", 40) is None

    def _boom_struct(_head: bytes) -> tuple[int, int]:
        raise struct.error("unpack failed")

    monkeypatch.setattr(api, "probe_image_dimensions", _boom_struct)
    assert api._probe_attachment_dims(str(tmp_path), "bad.png", 40) is None


async def test_attachment_weird_mime_falls_back_to_octet_stream(
    tmp_path: Path,
) -> None:
    """B6: non-token or non-latin1 MIME never crashes FileResponse headers."""
    store, ledger, client = await _authed_client(tmp_path)
    try:
        bad1 = store.save_bytes("web:t1", "a.png", "image/图", b"x")
        bad2 = store.save_bytes("web:t1", "b.png", "image/png; charset=utf-8", b"x")
        for ref in (bad1, bad2):
            r = await client.get(f"/api/attachments/{ref.attachment_id}")
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("application/octet-stream")
            assert r.headers["content-disposition"].startswith("attachment")
            assert "no-cache" in r.headers["cache-control"]
            assert "Cookie" in r.headers.get("vary", "")
    finally:
        await client.aclose()
        await ledger.close()


def test_two_failed_images_in_same_paragraph_each_show_note() -> None:
    """B7: every failed image gets its own adjacent error note."""
    out = _run_node(
        f"import {{ mountChatImages }} from '{_STATIC}ref_render.js';\n"
        + r"""
const p = fakeDoc.createElement('p');
const imgs = ['甲图', '乙图'].map((alt, i) => {
  const im = fakeDoc.createElement('img');
  im.setAttribute('alt', alt);
  im.setAttribute('src', 'scratch/missing_' + i + '.png');
  p.appendChild(im);
  return im;
});
mountChatImages(p, fakeDoc, { threadKey: 'web:t1' });
for (const im of imgs) im.listeners.error();
const notes = p.querySelectorAll('.chat-img-error').map((n) => n.textContent);
process.stdout.write(JSON.stringify({ notes }));
"""
    )
    assert len(out["notes"]) == 2, out
    assert "甲图" in out["notes"][0] and "乙图" in out["notes"][1], out


def test_agent_chip_display_only_and_preview_mime_inferred() -> None:
    """B7: agent chips have no stray click handler; preview MIME matches ext."""
    out = _run_node(
        f"import {{ renderUserMessageText, mountChatImages }} from '{_STATIC}ref_render.js';\n"
        + r"""
const switched = [];
const host = fakeDoc.createElement('span');
renderUserMessageText(host, '@coder hi', fakeDoc, {
  onSwitchAgent: (s) => switched.push(s),
});
const agentChip = host.querySelector('.ref-agent');
if (agentChip.listeners?.click) agentChip.listeners.click({});
const p = fakeDoc.createElement('p');
const im = fakeDoc.createElement('img');
im.setAttribute('alt', 'photo.webp');
im.setAttribute('src', '/api/attachments/att_webp');
p.appendChild(im);
const opened = [];
mountChatImages(p, fakeDoc, { onOpenAttachment: (a) => opened.push(a) });
im.listeners.click({ preventDefault() {}, stopPropagation() {} });
process.stdout.write(JSON.stringify({
  hasClick: Boolean(agentChip.listeners?.click || agentChip.onclick),
  switched, opened,
}));
"""
    )
    assert out["hasClick"] is False and out["switched"] == [], out
    assert out["opened"][0]["mime"] == "image/webp", out
