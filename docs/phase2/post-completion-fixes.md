# Fixes after the Phase 2 review

No migration. A review of Phase 2 against `prompts/phase2.md` found these gaps.

| Gap | Fix |
|---|---|
| A hook-captured session produced no memories | `agents/statements.py` takes `Decision:` / `Fixed:` lines and a few clear phrasings from the final reply; templates ask for the lines and for `record_event` |
| Extracted candidates were never embedded; backfill had no entry point | Embedding after processing and at `Stop`/`SessionEnd`; `memsync memory embed`, `POST /embeddings/backfill`, MCP `embed_pending_memories`, worker |
| LLM conflict assistance was unreachable | `conflicts analyze` and `conflicts detect --llm`, plus HTTP and MCP equivalents |
| Reworded migrations and "now" changes were missed | Two broader deterministic rules |
| No worker or scheduler | `memsync worker`; `SessionStart` expires overdue memories |
| Candidates could not be approved from the CLI | `memsync memory approve` / `reject` |

Decisions:

- Text parsed from a reply has confidence 0.6 and is never auto-activated,
  whatever the policy says.
- LLM detection only records disputed pairs. It never resolves or supersedes.
- The worker does not purge or consolidate.

Limits: free-form prose without a marker or recognised phrasing needs LLM
extraction. No live agent session or LLM/embedding server was used to verify
these changes; tests use hook payloads and deterministic providers.

## Found in live agent runs

- **Agent saves were labelled user-confirmed.** `save_memory` and
  `update_memory` now take `user_confirmed`, `false` by default over MCP. Over
  HTTP, an omitted value is `true` only when no `source_agent` is named. An
  unconfirmed rewrite of a confirmed memory clears the flag.
- **One decision was stored twice.** The instructions say to record each item
  once. Extraction also skips an event whose `memory_id` names a stored memory,
  and a "Recorded ... decision" task summary from an agent that saved a memory
  within 15 minutes.

Confirmation is the saving agent's claim; MemSync cannot verify it. The last
duplicate rule matches English wording only.
