# Milestone 16 — Claude Code and Codex Hook Enhancements

Hooks stay thin adapters over the shared services. No migration, no new
settings, and the installed hook configuration is unchanged, so existing
installs need no reconnect.

## What a hook does

1. Translate the payload and resolve the project and session.
2. `SessionStart` only: inject assembled context (Milestone 12) within
   `MEMSYNC_HOOK_CONTEXT_TOKEN_BUDGET`, capped at 2,500 tokens and 6,000
   characters.
3. Commit events, each with its durable `extract_events` job.
4. Run deterministic extraction in the time left.

| Hook | Jobs processed |
|---|---|
| `SessionStart`, `PostToolUse`, `PostToolUseFailure` (when it recorded an event) | up to 3 |
| `Stop`, `SessionEnd` | up to 100 |

## Time limits

| Agent / hook | Installed timeout | Internal budget |
|---|---|---|
| Claude, all hooks | 10–15 s | 8 s |
| Codex `SessionStart`, `PostToolUse`, `Stop` | 10–15 s | 8 s |
| Codex `SessionEnd` | 3 s | 1.6 s |

The budget is the installed timeout minus 1.4 s for process start-up and
shutdown, capped at 8 s. `app/agents/hook_timeouts.py` is the single source for
both the installed values and the budgets. It has no imports: importing the
integration package would load the MCP SDK and add about a second to every
hook.

The limits follow the official documentation as of 2026-12-31: Codex allows at
most 3 s for `SessionEnd` and truncates hook output near 2,500 tokens; Claude
Code's 1.5 s `SessionEnd` default is raised by the installed per-hook timeout.

Within the budget, no new job is claimed once 70% of the extraction time is
used, and the pass is cancelled at the deadline.

## Failure behaviour

- Context assembly failure: nothing is injected, events are still recorded.
- Extraction failure or timeout: the hook succeeds, jobs stay queued.
- A job cancelled mid-run stays `processing` until its lease expires
  (`processing_jobs` lease, 60 s by default), then is retried. That attempt
  counts towards its maximum.
- Warnings are one line and credential-free. Database failures before events are
  committed still exit 1, never 2.

## Captured data

`PostToolUseFailure` error text is often command output. It is now redacted
first and then reduced to the first line and the last three lines (still at most
2,000 characters). Transcripts, prompts, tool inputs and patch contents remain
uncaptured.

## Limits

- LLM extraction jobs are only enqueued; run them outside hooks.
- Hooks record no `decision_recorded` or `error_resolved` events, so hook
  events alone rarely yield memories. Draining mainly processes events recorded
  through MCP, the API or the CLI that are still queued.
- The Codex hooks were not exercised with a live Codex client; the limits come
  from its documentation and the tests use its payload format.
