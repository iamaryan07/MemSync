"""Instruction templates and OpenCode integration (Milestone 15)."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from app.core.exceptions import IntegrationError
from app.integrations.instructions import (
    INSTRUCTION_AGENTS,
    find_block,
    plan_instructions,
    render_instructions,
    shadowing_warnings,
)
from app.integrations.mcp_config import McpLaunchSpec, resolve_mcp_launch
from app.integrations.opencode import connect_opencode
from app.integrations.project_files import apply_changes
from app.mcp_server.server import TOOL_NAMES
from app.schemas.event import EventType
from app.schemas.memory import MemoryStatus, MemoryType

PROJECT = uuid.UUID("11111111-2222-4333-8444-555555555555")
SPEC = McpLaunchSpec("/opt/memsync-mcp", (), {"MEMSYNC_ENV_FILE": "/opt/.env"})


def connect(root: Path, **kwargs):
    kwargs.setdefault("spec", SPEC)
    kwargs.setdefault("verify", False)
    return connect_opencode(root, PROJECT, **kwargs)


def install(root: Path, agent: str, **kwargs):
    change = plan_instructions(root, agent, PROJECT, **kwargs)
    apply_changes([change])
    return change


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }


def servers(path: Path) -> dict:
    return json.loads(path.read_text())["mcp"]["servers"]


@pytest.mark.parametrize("agent", INSTRUCTION_AGENTS)
def test_templates_cover_the_required_guidance(agent: str) -> None:
    text = render_instructions([agent], PROJECT)
    for heading in (
        "Retrieve context first",
        "Save durable knowledge",
        "Avoid noise",
        "Update outdated knowledge",
    ):
        assert f"### {heading}" in text
    for phrase in (
        "architectural decision",
        "implementation change",
        "bugfix",
        "while planning and implementing",
        "Nothing is retrieved or saved just because the server is connected",
    ):
        assert phrase in " ".join(text.split()) or phrase in text
    assert str(PROJECT) in text and "{project_id}" not in text
    assert f"`source_agent` `{agent}`" in text


def test_templates_name_only_real_tools_and_values() -> None:
    text = render_instructions(INSTRUCTION_AGENTS)
    for tool in (
        "get_assembled_context",
        "search_memory",
        "save_memory",
        "update_memory",
        "set_memory_status",
        "record_event",
    ):
        assert tool in TOOL_NAMES and f"`{tool}`" in text
    assert {MemoryType(v) for v in ("decision", "architecture", "convention", "bugfix")}
    assert MemoryStatus("superseded") and EventType("task_completed")
    assert "<project-id>" in text


def test_opencode_template_makes_no_hook_assumptions() -> None:
    text = " ".join(render_instructions(["opencode"]).split())
    assert "installs no OpenCode hooks or plugins" in text


def test_instructions_preserve_user_text_and_are_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "CLAUDE.md"
    original = b"# Mine\r\n\r\nKeep tabs.\r\n"
    path.write_bytes(original)
    path.chmod(0o640)

    assert install(tmp_path, "claude").action == "updated"
    first = path.read_bytes()
    assert first.startswith(original)
    assert b"\n" not in first.replace(b"\r\n", b"")
    assert path.stat().st_mode & 0o777 == 0o640
    assert install(tmp_path, "claude").action == "unchanged"
    assert path.read_bytes() == first


def test_text_after_the_block_survives_a_refresh(tmp_path: Path) -> None:
    install(tmp_path, "codex")
    path = tmp_path / "AGENTS.md"
    path.write_text("before\n" + path.read_text() + "after\n")

    change = plan_instructions(tmp_path, "codex", uuid.uuid4())
    apply_changes([change])

    text = path.read_text()
    assert text.startswith("before\n") and text.endswith("after\n")
    assert str(PROJECT) not in text


@pytest.mark.parametrize("order", [("codex", "opencode"), ("opencode", "codex")])
def test_agents_md_holds_one_shared_block(tmp_path: Path, order) -> None:
    for agent in order:
        install(tmp_path, agent)
    text = (tmp_path / "AGENTS.md").read_text()
    block = find_block(tmp_path / "AGENTS.md", text)
    assert block is not None and block.agents == ("codex", "opencode")
    assert not block.edited
    assert text.count("memsync:begin") == 1
    assert "### Codex" in text and "### OpenCode" in text


def test_hand_edited_block_needs_replace(tmp_path: Path) -> None:
    install(tmp_path, "claude")
    path = tmp_path / "CLAUDE.md"
    path.write_text(path.read_text().replace("Avoid noise", "My own heading"))
    edited = path.read_bytes()

    with pytest.raises(IntegrationError, match="edited by hand"):
        install(tmp_path, "claude")
    assert path.read_bytes() == edited
    install(tmp_path, "claude", replace=True)
    assert "My own heading" not in path.read_text()


@pytest.mark.parametrize(
    "content",
    [
        "<!-- memsync:begin -->\nuser text\n",
        "user text\n<!-- memsync:end -->\n",
    ],
)
def test_damaged_markers_are_refused(tmp_path: Path, content: str) -> None:
    path = tmp_path / "CLAUDE.md"
    path.write_text(content)
    with pytest.raises(IntegrationError, match="markers"):
        install(tmp_path, "claude", replace=True)
    assert path.read_text() == content


def test_symlinks_are_followed_only_inside_the_project(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "CLAUDE.md").write_text("shared\n")
    (root / "AGENTS.md").symlink_to("CLAUDE.md")
    install(root, "claude")
    install(root, "opencode")
    assert (root / "AGENTS.md").is_symlink()
    assert (root / "CLAUDE.md").read_text().count("memsync:begin") == 1

    outside = tmp_path / "dotfiles.md"
    outside.write_text("global\n")
    (root / "AGENTS.md").unlink()
    (root / "AGENTS.md").symlink_to(outside)
    with pytest.raises(IntegrationError, match="outside the project"):
        install(root, "codex")
    assert outside.read_text() == "global\n"


def test_shadowing_warnings(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("rules\n")
    assert "CLAUDE.md" in shadowing_warnings(tmp_path, "opencode")[0]
    assert shadowing_warnings(tmp_path, "claude") == []
    (tmp_path / "AGENTS.override.md").write_text("x\n")
    assert "override" in shadowing_warnings(tmp_path, "codex")[0]


def test_new_project_gets_config_and_instructions(tmp_path: Path) -> None:
    result = connect(tmp_path)
    assert [c.action for c in result.changes] == ["created", "created"]
    assert sorted(snapshot(tmp_path)) == ["AGENTS.md", "opencode.json"]
    assert servers(tmp_path / "opencode.json")["memsync"] == {
        "type": "local",
        "command": ["/opt/memsync-mcp"],
        "environment": {"MEMSYNC_ENV_FILE": "/opt/.env"},
    }
    before = snapshot(tmp_path)
    assert [c.action for c in connect(tmp_path).changes] == ["unchanged", "unchanged"]
    assert snapshot(tmp_path) == before


def test_merge_keeps_user_configuration(tmp_path: Path) -> None:
    user = {
        "model": "local/model",
        "mcp": {
            "timeout": {"startup": 1000},
            "servers": {
                "other": {"type": "remote", "url": "https://example.test/mcp"},
                "memsync": {
                    "type": "local",
                    "command": ["/opt/memsync-mcp"],
                    "environment": {"EXTRA": "1"},
                    "disabled": True,
                },
            },
        },
    }
    (tmp_path / "opencode.json").write_text(json.dumps(user))

    result = connect(tmp_path)

    data = json.loads((tmp_path / "opencode.json").read_text())
    assert data["model"] == "local/model"
    assert data["mcp"]["timeout"] == {"startup": 1000}
    assert data["mcp"]["servers"]["other"] == user["mcp"]["servers"]["other"]
    entry = data["mcp"]["servers"]["memsync"]
    assert entry["disabled"] is True
    assert entry["environment"] == {"EXTRA": "1", "MEMSYNC_ENV_FILE": "/opt/.env"}
    assert any("disabled" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    "entry",
    [
        {"type": "local", "command": ["/my/wrapper"]},
        {"type": "remote", "url": "https://example.test/mcp"},
        {
            "type": "local",
            "command": ["/opt/memsync-mcp"],
            "environment": {"MEMSYNC_ENV_FILE": "/mine/.env"},
        },
    ],
)
def test_differing_server_needs_replace(tmp_path: Path, entry: dict) -> None:
    (tmp_path / "opencode.json").write_text(
        json.dumps({"mcp": {"servers": {"memsync": entry}}})
    )
    before = snapshot(tmp_path)
    with pytest.raises(IntegrationError, match="--replace"):
        connect(tmp_path)
    assert snapshot(tmp_path) == before

    connect(tmp_path, replace=True)
    written = servers(tmp_path / "opencode.json")["memsync"]
    assert written["command"] == ["/opt/memsync-mcp"] and "url" not in written


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        '{"mcp": {"memsync": {"type": "local"}}}',
        '{"mcp": {"servers": []}}',
    ],
)
def test_unusable_config_changes_nothing(tmp_path: Path, content: str) -> None:
    (tmp_path / "opencode.json").write_text(content)
    before = snapshot(tmp_path)
    with pytest.raises(IntegrationError):
        connect(tmp_path, replace=True)
    assert snapshot(tmp_path) == before


def test_commented_jsonc_is_never_rewritten(tmp_path: Path) -> None:
    path = tmp_path / "opencode.jsonc"
    path.write_text('// mine\n{"model": "a//b", /* c */ "mcp": {"servers": {},},}\n')
    before = snapshot(tmp_path)
    with pytest.raises(IntegrationError, match="mcp.servers"):
        connect(tmp_path)
    assert snapshot(tmp_path) == before

    path.write_text(
        '// mine\n{"mcp": {"servers": {"memsync": {"type": "local", '
        '"command": ["/opt/memsync-mcp"], '
        '"environment": {"MEMSYNC_ENV_FILE": "/opt/.env"},},},},}\n'
    )
    original = path.read_bytes()
    result = connect(tmp_path)
    assert result.changes[0].action == "unchanged"
    assert path.read_bytes() == original
    assert not (tmp_path / "opencode.json").exists()


def test_the_entry_that_takes_effect_is_the_one_edited(tmp_path: Path) -> None:
    stale = {"mcp": {"servers": {"memsync": {"type": "local", "command": ["/old"]}}}}
    (tmp_path / "opencode.json").write_text('{"model": "m"}')
    nested = tmp_path / ".opencode" / "opencode.json"
    nested.parent.mkdir()
    nested.write_text(json.dumps(stale))

    connect(tmp_path, replace=True)

    assert servers(nested)["memsync"]["command"] == ["/opt/memsync-mcp"]
    assert (tmp_path / "opencode.json").read_text() == '{"model": "m"}'


def test_two_definitions_in_one_directory_are_refused(tmp_path: Path) -> None:
    text = json.dumps({"mcp": {"servers": {"memsync": {}}}})
    (tmp_path / "opencode.json").write_text(text)
    (tmp_path / "opencode.jsonc").write_text(text)
    with pytest.raises(IntegrationError, match="keep one"):
        connect(tmp_path, replace=True)


@pytest.mark.parametrize("existing", [False, True])
def test_failed_verification_restores_both_files(
    tmp_path: Path, existing: bool
) -> None:
    if existing:
        (tmp_path / "opencode.json").write_text('{"model": "m"}')
        (tmp_path / "AGENTS.md").write_text("mine\n")
    before = snapshot(tmp_path)

    def fail(spec: McpLaunchSpec) -> None:
        assert (tmp_path / "opencode.json").exists()
        raise IntegrationError("no server")

    with pytest.raises(IntegrationError, match="no server"):
        connect(tmp_path, verify=True, verifier=fail)
    assert snapshot(tmp_path) == before


def test_real_server_passes_verification(tmp_path: Path) -> None:
    result = connect(tmp_path, spec=resolve_mcp_launch(), verify=True)
    assert result.verified


@pytest.mark.skipif(shutil.which("opencode") is None, reason="opencode not installed")
def test_installed_opencode_reads_the_project_config(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    connect(tmp_path, spec=resolve_mcp_launch())
    result = subprocess.run(
        ["opencode", "debug", "config", "--standalone"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        pytest.skip("this OpenCode version cannot list configuration offline")
    documents = json.loads(result.stdout)
    project = [
        d for d in documents if d.get("path") == str(tmp_path / "opencode.json")
    ]
    assert project and "memsync" in project[0]["info"]["mcp"]["servers"]
