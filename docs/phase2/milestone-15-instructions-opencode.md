# Milestone 15 — Instruction Templates and OpenCode Integration

Connecting an MCP server does not make an agent call its tools. This milestone
installs project instructions that ask it to. No migration, no new settings.

## Commands

```bash
memsync project init                       # once per repository
memsync connect opencode                   # opencode.json + AGENTS.md
memsync instructions install claude        # CLAUDE.md
memsync instructions install codex         # AGENTS.md
memsync instructions status
memsync instructions show claude           # print only
```

All accept `--path DIR`; installs accept `--project ID` and `--replace`;
`connect opencode` accepts `--no-verify`. `connect claude` and `connect codex`
are unchanged and do not edit project files.

## Structure

| Module | Role |
|---|---|
| `integrations/templates/*.md` | Shared guidance plus one short section per agent |
| `integrations/instructions.py` | Managed block in `CLAUDE.md` / `AGENTS.md` |
| `integrations/opencode.py` | Minimal merge of `mcp.servers.memsync` |
| `integrations/project_files.py` | Path containment, atomic writes, rollback |
| `cli/memsync_cli/agents.py` | The commands above |

## Safe installation

- Only the block between `<!-- memsync:begin … -->` and `<!-- memsync:end -->`
  is written. Codex and OpenCode share one `AGENTS.md` block.
- A block edited by hand (checksum mismatch) is not overwritten without
  `--replace`. Damaged or duplicated markers are always refused.
- In `opencode.json` only `mcp.servers.memsync` is changed. Other keys and
  settings such as `disabled`, `timeout` or extra environment variables stay.
  A different command, type or `MEMSYNC_ENV_FILE` needs `--replace`.
  A rewritten file is re-indented with two spaces.
- A file with comments or trailing commas is never rewritten; the entry to add
  is printed instead. The old layout (servers directly under `mcp`) is refused.
- Both files are planned before writing. If a write or the MCP verification
  fails, both are restored.
- Symlinks are followed only inside the project.

## OpenCode capabilities

Checked against OpenCode 2.7.0: project `opencode.json` with `mcp.servers` is
loaded and the server connects. The documentation also covers `AGENTS.md`
discovery and a plugin API.

The first `opencode mcp list` in a directory can print "No MCP servers
configured" while the server is still loading; run it again. With
`--standalone` it always lists too early.

MemSync installs **no** plugin or hook. No context is injected and no activity
is recorded automatically; the agent has to follow `AGENTS.md`. A plugin would
need separate verification of its events against a running OpenCode.

## Limitations

- Instructions are guidance. An agent may still not call the tools.
- `opencode.json` contains absolute paths of this machine, and the instruction
  block contains a project ID of this database. Review before committing them.
- OpenCode reads `CLAUDE.md` only in directories without `AGENTS.md`. When
  installing creates that situation a warning is printed; add
  `"instructions": ["CLAUDE.md"]` to `opencode.json` to keep loading it.
- Codex ignores `AGENTS.md` when `AGENTS.override.md` exists (warned).
- Global OpenCode configuration and parent directories are not inspected.
- To uninstall, delete the marked block and the `mcp.servers.memsync` entry.

## Tests

`tests/test_agent_instructions.py` covers templates, merging, refusal and
rollback, and runs `opencode debug config` when OpenCode is installed.
`tests/test_cli_instructions.py` runs the commands against real PostgreSQL.
