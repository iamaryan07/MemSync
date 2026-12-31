# Milestone 12 — Layered context assembly and hard token budgets

`context_service.assemble_context(session, project_id, query=None, ...)` builds
one project's context package. Interfaces call this service; HTTP and MCP
exposure belongs to Milestone 13. No schema change.

## Layers

| Layer | Name | Content |
|---|---|---|
| Project overview | `project_overview` | Project description, `architecture` memories. |
| Long-term knowledge | `long_term_knowledge` | Other `semantic` memories: decisions, conventions, references, notes. |
| Current working context | `current_work` | `working` memories, then recent events. |
| Relevant history | `history` | `episodic` memories, such as past fixes. |

Only active, non-deleted memories of the requested project are used, ranked by
`retrieval_service`. Session start/end events are skipped. Repeated memories and
events that restate a memory or another event appear once. Each layer considers
at most `layer_limit` (20) memories, and at most `event_limit` (10) events.

A `query` (the current task) only changes ordering: hybrid search hits come
first, then the other ranked memories by how many query words they mention.

## Result

`AssembledContext` (`app/schemas/context.py`) holds the rendered `text`,
`token_count`, `token_budget`, `tokenizer`, the number of `omitted` candidates
and the four `layers`. Each layer item gives the provenance of one included
line: record kind and id, source agent, source event and session, memory type,
extraction method, confidence, version and whether the line was shortened. In
the text, memory lines end with `(mem <id prefix>, <agent>)`.

## Hard budget

- Layers take turns in the order above, each adding its most relevant remaining
  line, so one large layer cannot crowd out the others.
- A line is added only if the whole rendered text still fits. Otherwise a
  compact form is tried, and then the line is omitted.
- An "N more item(s) omitted" note is added when it fits without displacing all
  content.
- A budget too small for the header gives an empty text; the hook then injects
  nothing.
- `max_chars` is an additional character ceiling.

The budget applies to `text`, as counted by the selected counter. The structured
layer items carry references only and are not counted.

## Token counting

| `MEMSYNC_CONTEXT_TOKENIZER` | Counter |
|---|---|
| `auto` (default) | `tiktoken` if installed and `TIKTOKEN_CACHE_DIR` is set, else fallback. |
| `chars` | Fallback. |
| `tiktoken`, `tiktoken:<encoding>` | Optional `tiktoken` (default `cl100k_base`); fallback if it cannot load. It may download the encoding on first use. |

The deterministic fallback counts `ceil(ASCII characters /
MEMSYNC_CONTEXT_FALLBACK_CHARS_PER_TOKEN)` plus one token per UTF-8 byte of each
non-ASCII character. With a divisor of 4, dense code can use more model tokens
than counted; set it to `1` to count at least one token per byte.

`MEMSYNC_CONTEXT_TOKEN_BUDGET` (default 2000) and
`MEMSYNC_HOOK_CONTEXT_TOKEN_BUDGET` (1200) must be 1–100000.

## Changed behavior

- Claude Code and Codex `SessionStart` hooks inject the assembled text, within
  the hook budget and 6000 characters. The hook output shape is unchanged. The
  previous formatter (`app/agents/context.py`) and its totals line are gone.
- `get_project_context` keeps its response shape and its newest-updated-first
  order. When more than `memory_limit` memories match, it now returns the
  best-ranked ones instead of the most recently updated, and identical copies
  appear once. `counts` still counts every matching memory.

## Tests

`backend/tests/test_context_service.py` covers layer composition, budgets down
to one token, tokenizer fallback, ordering, deduplication, provenance,
redaction, project isolation, hook limits and `get_project_context`.
