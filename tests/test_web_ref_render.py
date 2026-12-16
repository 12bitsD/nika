"""Web chat ref (mention) chips, rich image rendering, lazy loading, and HTTP caching."""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from pathlib import Path

import httpx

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
        assert "max-age" in r1.headers.get("cache-control", "")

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
