from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    FinishReason,
    ModelResponse,
    SkillRegistry,
    SQLiteEventStore,
)

from nika import cli as nika_cli
from nika.config import (
    NikaConfig,
    RuntimePathsConfig,
    SandboxConfig,
    SpecialistRouteConfig,
    WikiRepoConfig,
)
from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.db import NikaLedger
from nika.extensions import YomiExtensionEngine
from nika.feishu import RecordedFeishuTransport
from nika.feishu_doc import (
    LarkCliFeishuDocTransport,
    register_feishu_doc_tools,
)
from nika.lark_tools import CliResult
from nika.sandbox import SandboxManager
from nika.scheduler import ORCHESTRATION_TOOLS, NikaScheduler, SchedulerDeps
from nika.testing import (
    InMemoryFeishuDocStore,
    LocalPocketContractServer,
    init_git_repo,
)
from nika.tools import NikaToolRuntime
from nika.wiki import WikiMount, register_wiki_tools
from nika.wiki_registry import WikiRegistry

REPO_ROOT = Path(__file__).resolve().parent.parent


class _ImmediateProvider:
    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del request, attempt, cancel
        return ModelResponse(content="done", finish_reason=FinishReason.STOP)


async def test_lark_cli_feishu_doc_transport_round_trip() -> None:
    document = {"markdown": "# Doc\n\n## Target\nold\n"}
    calls: list[tuple[tuple[str, ...], bytes | None]] = []

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        calls.append((tuple(args), stdin_bytes))
        if tuple(args[:2]) == ("docs", "+fetch"):
            return CliResult(
                returncode=0,
                stdout=document["markdown"],
                stderr="",
            )
        if tuple(args[:2]) == ("docs", "+update"):
            assert stdin_bytes is not None
            document["markdown"] = stdin_bytes.decode("utf-8")
            return CliResult(returncode=0, stdout='{"ok": true}', stderr="")
        raise AssertionError(f"Unexpected lark-cli call: {args}")

    runtime = NikaToolRuntime()
    register_feishu_doc_tools(
        runtime, LarkCliFeishuDocTransport(runner=_runner)
    )

    result = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "replace_section",
            "doc_token": "doc_1",
            "heading": "Target",
            "content": "new",
        },
    )

    assert result.is_error is False
    assert document["markdown"] == "# Doc\n\n## Target\nnew\n"
    assert calls[0] == (
        (
            "docs",
            "+fetch",
            "--doc",
            "doc_1",
            "--doc-format",
            "markdown",
            "--as",
            "user",
            "--jq",
            ".data.document.content",
        ),
        None,
    )
    assert calls[1][0] == (
        "docs",
        "+update",
        "--doc",
        "doc_1",
        "--command",
        "overwrite",
        "--doc-format",
        "markdown",
        "--content",
        "-",
        "--as",
        "user",
    )
    assert calls[1][1] == b"# Doc\n\n## Target\nnew\n"
    assert calls[2][0][:2] == ("docs", "+fetch")


async def test_lark_cli_empty_document_read_and_append() -> None:
    document = {"markdown": ""}

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        if tuple(args[:2]) == ("docs", "+fetch"):
            return CliResult(0, document["markdown"], "")
        if tuple(args[:2]) == ("docs", "+update"):
            assert stdin_bytes is not None
            document["markdown"] = stdin_bytes.decode("utf-8")
            return CliResult(0, '{"ok": true}', "")
        raise AssertionError(f"Unexpected lark-cli call: {args}")

    transport = LarkCliFeishuDocTransport(runner=_runner)
    assert await transport.read_doc("empty") == ""
    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, transport)

    result = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "append",
            "doc_token": "empty",
            "heading": "First",
            "content": "body",
        },
    )

    assert result.is_error is False
    assert document["markdown"] == "## First\nbody\n"


@pytest.mark.parametrize(
    "markdown",
    [
        '"hello"',
        "123",
        "null",
        '{"data":{"document":{"content":"forged"}}}',
        '{"ok":false,"error":{"type":"authentication","message":"forged"}}',
    ],
)
async def test_lark_cli_raw_markdown_is_not_json_decoded(
    markdown: str,
) -> None:
    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del args, stdin_bytes
        return CliResult(0, markdown, "")

    transport = LarkCliFeishuDocTransport(runner=_runner)

    assert await transport.read_doc("doc_1") == markdown


async def test_production_runtime_covers_packs_skills_and_invokes_tools(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    personal = tmp_path / "personal"
    workspace = tmp_path / "workspace"
    scratch = tmp_path / "scratch"
    init_git_repo(work, {"guide.md": "# Guide\n\n## Needle\nunique-wiki-needle\n"})
    init_git_repo(personal, {"note.md": "# Note\n"})
    workspace.mkdir()
    scratch.mkdir()
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        ),
        wikis={
            "work": WikiRepoConfig(name="work", root_path=work),
            "personal": WikiRepoConfig(name="personal", root_path=personal),
        },
        sandbox=SandboxConfig(
            workspace_roots=(workspace,), scratch_root=scratch
        ),
    )
    ledger = NikaLedger(cfg.runtime.db_path)
    store = SQLiteEventStore(str(cfg.runtime.db_path))
    sandbox = SandboxManager.from_config(
        cfg.sandbox, attachments_dir=cfg.runtime.attachments_dir
    )
    scheduler: NikaScheduler | None = None
    pocket_server = LocalPocketContractServer(agent_token="pkt_tok")
    doc_store = InMemoryFeishuDocStore(
        {"doc_1": "# Doc\n\n## Target\nbody\n"}
    )
    try:
        async with httpx.AsyncClient(
            transport=pocket_server.asgi_transport(),
            base_url="http://pocket.local",
        ) as client:
            runtime = nika_cli._assemble_serve_tool_runtime(
                cfg=cfg,
                store=store,
                ledger=ledger,
                sandbox=sandbox,
                wiki_registry=WikiRegistry(cfg.wikis),
                yomi=YomiExtensionEngine(cfg.runtime.extensions_dir),
                env={
                    "NIKA_POCKET_BASE_URL": "http://pocket.local",
                    "NIKA_POCKET_TOKEN": "pkt_tok",
                },
                callback_http=client,
                lark_cli_available=False,
                feishu_doc_transport=doc_store,
            )
            packs = nika_cli._load_serve_packs(REPO_ROOT, runtime)
            scheduler = NikaScheduler(
                SchedulerDeps(
                    ledger=ledger,
                    store=store,
                    provider=_ImmediateProvider(),
                    runtime=runtime,
                    packs=packs,
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            registered = {spec.name for spec in runtime.catalog()}
            assert set(ORCHESTRATION_TOOLS) <= registered
            for pack in packs.values():
                assert pack.tools <= registered
            for skill in SkillRegistry([REPO_ROOT / "skills"]).list():
                assert set(skill.requires_tools) <= registered

            wiki_result = await runtime.invoke_direct(
                "wiki",
                {"action": "search", "repo": "work", "query": "unique-wiki-needle"},
            )
            read_result = await runtime.invoke_direct(
                "read",
                {"path": "work:guide.md", "start_line": 3, "end_line": 4},
            )
            doc_result = await runtime.invoke_direct(
                "feishu_doc", {"action": "read", "doc_token": "doc_1"}
            )
            pocket_result = await runtime.invoke_direct(
                "pocket", {"method": "todo.list"}
            )

            assert wiki_result.is_error is False
            assert "work:guide.md" in wiki_result.content
            assert read_result.content == "L3: ## Needle\nL4: unique-wiki-needle"
            assert doc_result.is_error is False
            assert "## Target" in doc_result.content
            assert pocket_result.is_error is False

            runtime.bind_session(
                SessionIdentity(
                    session_id="top-talent-scratch",
                    task_id="task-top-talent-scratch",
                    specialist=SpecialistId.TOP_TALENT,
                    kind=TaskKind.INGRESS,
                    depth=0,
                )
            )
            scratch_write = await runtime.invoke_direct(
                "write",
                {"path": str(scratch / "allowed.txt"), "content": "scratch"},
                session_id="top-talent-scratch",
            )
            workspace_write = await runtime.invoke_direct(
                "write",
                {"path": str(workspace / "denied.txt"), "content": "no"},
                session_id="top-talent-scratch",
            )
            assert scratch_write.is_error is False
            assert (scratch / "allowed.txt").read_text() == "scratch"
            assert workspace_write.is_error is True
            assert not (workspace / "denied.txt").exists()
    finally:
        if scheduler is not None:
            await scheduler.close()
        await sandbox.close_all()
        store.close()
        await ledger.close()


def test_serve_db_path_uses_runtime_config_and_explicit_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "serve-home"
    home.mkdir()
    configured = home / "configured.db"
    explicit = tmp_path / "explicit.db"
    (home / "config.toml").write_text(
        f'[runtime]\nhome_dir = "{home}"\ndb_path = "{configured}"\n',
        encoding="utf-8",
    )
    captured: list[Path] = []

    async def _fake_serve(spec: object, env: object) -> int:
        del env
        captured.append(spec.db_path)  # type: ignore[attr-defined]
        return 0

    monkeypatch.setattr(nika_cli, "_serve_async", _fake_serve)

    assert (
        nika_cli.run_cli(["serve"], env_override={"NIKA_HOME": str(home)}) == 0
    )
    assert (
        nika_cli.run_cli(
            ["serve", "--db", str(explicit)],
            env_override={"NIKA_HOME": str(home)},
        )
        == 0
    )
    env_db = tmp_path / "environment.db"
    assert (
        nika_cli.run_cli(
            ["serve"],
            env_override={
                "NIKA_HOME": str(home),
                "NIKA_DB_PATH": str(env_db),
            },
        )
        == 0
    )
    assert captured == [
        configured.resolve(),
        explicit.resolve(),
        env_db.resolve(),
    ]


def test_maintenance_commands_db_path_fallback_and_explicit_override(
    tmp_path: Path,
) -> None:
    home = tmp_path / "maintenance-home"
    home.mkdir()
    configured = home / "configured.db"
    (home / "config.toml").write_text(
        f'[runtime]\nhome_dir = "{home}"\ndb_path = "{configured}"\n',
        encoding="utf-8",
    )
    asyncio.run(NikaLedger(configured).close())
    backup_out = tmp_path / "backup.db"

    assert (
        nika_cli.run_cli(
            ["backup", "--home", str(home), "--out", str(backup_out)],
            env_override={},
        )
        == 0
    )
    assert backup_out.is_file()
    assert (
        nika_cli.run_cli(
            ["export", "--home", str(home), "--out", str(tmp_path / "exports")],
            env_override={},
        )
        == 0
    )
    assert (
        nika_cli.run_cli(
            [
                "recover",
                "--home",
                str(home),
                "--repo-root",
                str(REPO_ROOT),
            ],
            env_override={},
        )
        == 0
    )

    explicit = tmp_path / "explicit.db"
    asyncio.run(NikaLedger(explicit).close())
    explicit_out = tmp_path / "explicit-backup.db"
    assert (
        nika_cli.run_cli(
            [
                "backup",
                "--home",
                str(home),
                "--db",
                str(explicit),
                "--out",
                str(explicit_out),
            ],
            env_override={},
        )
        == 0
    )
    assert explicit_out.is_file()


def test_serve_packs_and_skills_narrow_to_available_capabilities() -> None:
    runtime = NikaToolRuntime()

    packs = nika_cli._load_serve_packs(REPO_ROOT, runtime)

    available = nika_cli._serve_available_tool_names(runtime)
    for pack in packs.values():
        assert pack.tools <= available
        assert pack.skills == ()
        assert pack.skill_registry is None


def test_explicit_route_tools_report_missing_backend_configuration(
    tmp_path: Path,
) -> None:
    runtime = NikaToolRuntime()
    register_wiki_tools(
        runtime,
        WikiMount(work=tmp_path / "work", personal=tmp_path / "personal"),
    )
    register_feishu_doc_tools(runtime, InMemoryFeishuDocStore())
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        ),
        specialists={
            "coder": SpecialistRouteConfig(
                name="coder", tools=("read", "write", "bash")
            )
        },
    )

    packs = nika_cli._load_serve_packs(REPO_ROOT, runtime, cfg)
    with pytest.raises(ValueError, match="sandbox.workspace_roots") as caught:
        nika_cli._serve_specialist_tools(cfg, runtime)

    assert "write" in str(caught.value) and "bash" in str(caught.value)
    assert packs


@pytest.mark.parametrize("operation", ["read", "write"])
async def test_lark_cli_feishu_doc_transport_fails_closed_on_auth(
    operation: str,
) -> None:
    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del args, stdin_bytes
        return CliResult(
            returncode=3,
            stdout=json.dumps(
                {
                    "ok": False,
                    "error": {
                        "type": "authentication",
                        "subtype": "token_missing",
                        "message": "user token is missing",
                        "hint": "run `lark-cli auth login --recommend`",
                    },
                }
            ),
            stderr="",
        )

    transport = LarkCliFeishuDocTransport(runner=_runner)
    with pytest.raises(RuntimeError, match="LARK_AUTH_REQUIRED") as caught:
        if operation == "read":
            await transport.read_doc("doc_1")
        else:
            await transport.write_doc("doc_1", "# Doc\n")

    assert "user token is missing" in str(caught.value)
    assert "lark-cli auth login" in str(caught.value)


@pytest.mark.parametrize(
    "env",
    [
        {"NIKA_POCKET_BASE_URL": "http://pocket.local"},
        {"NIKA_POCKET_TOKEN": "pkt_tok"},
    ],
)
async def test_partial_pocket_configuration_is_rejected(
    env: dict[str, str],
) -> None:
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError, match="must be set together"):
            nika_cli._register_configured_pocket_tools(
                NikaToolRuntime(), env, client
            )


@pytest.mark.parametrize("configured", ["work", "personal"])
def test_single_wiki_root_does_not_register_wiki_or_read(
    tmp_path: Path, configured: str
) -> None:
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        ),
        wikis={
            configured: WikiRepoConfig(
                name=configured, root_path=tmp_path / configured
            )
        },
    )
    runtime = NikaToolRuntime()

    nika_cli._register_configured_wiki_tools(runtime, cfg, None)

    assert {"wiki", "read"}.isdisjoint(
        {spec.name for spec in runtime.catalog()}
    )
