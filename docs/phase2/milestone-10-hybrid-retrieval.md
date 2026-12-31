# Milestone 10 — Hybrid retrieval and embedding compatibility

No schema change: the Milestone 2 `search_vector`, `vector(1536)` column and
indexes are reused. Embeddings stay optional and disabled by default.

## Retrieval

`retrieval_service.retrieve_memories(session, project_id, query, ...)`:

1. **Filters** (`RetrievalFilters`, combined with AND, always within one
   project and excluding deleted memories): statuses (default `active`),
   memory types, categories, source agents, minimum importance/confidence,
   created/updated ranges and `related_to` (memory relationships).
2. **Keyword candidates**: every query word must match the title or content,
   as a literal substring or, for plain words, as an English word stem. Terms
   with punctuation (`100%`, `snake_case`) match literally only.
3. **Semantic candidates** (only with a provider): vectors of the same
   provider and model within `MEMSYNC_SEMANTIC_MAX_DISTANCE`. These need not
   contain the query words.
4. **Merge and deduplicate** by memory ID, then collapse copies with identical
   status, type, title and content (ignoring case and spacing).
5. **Rank** and paginate (`limit` 1–100, `offset`).

Without a query, steps 2–3 are replaced by the filtered memories themselves.

Each source returns at most `MEMSYNC_RETRIEVAL_CANDIDATE_LIMIT` rows, so
`total` and pagination cover that bounded set, not the whole project.

### Ranking

The score is a weighted sum of signals in `[0, 1]`; weights are
`MEMSYNC_RETRIEVAL_WEIGHT_*`.

| Signal | Value | Default weight |
|---|---|---|
| keyword | 0 for no keyword match, else 0.5 + title-hit share and full-text rank | 0.40 |
| semantic | cosine similarity, 0 beyond the maximum distance | 0.30 |
| importance | stored value | 0.15 |
| confidence | stored value | 0.10 |
| status | active 1, candidate 0.6, disputed 0.5, superseded 0.3, expired 0.2 | 0.10 |
| recency | `1 / (1 + age_days / 30)` of `updated_at` | 0.05 |
| category | semantic 1, working 0.9, episodic 0.8 | 0.05 |

Equal scores are ordered newest-updated first. Project relevance is strict
project isolation rather than a score.

## Existing search contract

`search_memory` (service, `GET .../memories/search`, MCP `search_memory`) now
uses this engine with the same parameters and response shape. Changes in
behaviour:

- Results are ordered by relevance, no longer purely newest-updated first.
- Plain words also match other forms (`migrating` finds `migrations`).
- Identical copies are returned once.
- With a provider, semantically similar memories are included.

`get_project_context` is unchanged; it moves to the layered engine in
Milestone 12.

## Embeddings

`app/providers/embedding.py` defines `EmbeddingProvider`,
`OllamaEmbeddingProvider` (`POST /api/embed`) and
`DeterministicEmbeddingProvider` for tests.

```bash
MEMSYNC_EMBEDDING_PROVIDER=ollama
MEMSYNC_EMBEDDING_MODEL=<model producing 1536 dimensions>
```

The model must return exactly 1536 values. MemSync requests
`dimensions: 1536` and rejects anything else; it never pads or truncates. Many
local models produce 768 or 1024 dimensions and cannot be used.

`embedding_service`:

- Creating or updating a memory embeds it after commit when a provider is
  configured. Failures are logged and never fail the write, but an unresponsive
  provider can delay it by up to `MEMSYNC_EMBEDDING_TIMEOUT_SECONDS`.
- A title or content change removes the old vector in the same transaction.
- `embed_pending_memories(session, project_id)` backfills memories that have no
  vector in the current space, including extracted and pre-existing ones, and
  re-embeds after a model change. Nothing schedules it yet, and there is no
  HTTP, MCP or CLI surface until Milestones 13 and 14.
- `set_memory_embedding` validates dimension, finiteness, non-zero norm and
  identity, discards results for outdated versions and bumps the project memory
  revision. It does not change the memory's version or `updated_at`.

## Degradation and safety

- Unconfigured, misconfigured, unreachable or wrong-dimension providers give
  keyword-only results (`semantic_used=False`, sanitized `semantic_error`).
- Vectors are compared only within the same provider and model. The provider is
  not called when the project has no comparable vector.
- The semantic query is an exact scan of the project's compatible vectors, so
  other projects' data cannot crowd results out of an approximate index.
- Only redacted text is sent to a provider. A remote
  `MEMSYNC_EMBEDDING_BASE_URL` receives memory text and search queries.

Automated tests use the deterministic provider and a mocked Ollama transport,
not a live Ollama server.
