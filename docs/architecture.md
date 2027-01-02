# Architecture

`ai-r` is a 2-layer package. Each layer has exactly one
responsibility and depends only on the layer below it.

```
┌──────────────────────────────────────────────────────────────┐
│ Layer 1: Public API                                          │
│   • ai-r CLI  (src/ai_r/cli/)                      │
│   • ai-r-mcp  (src/ai_r/mcp_server.py)             │
│   • Python SDK     (importable: ai_r.parsers)           │
└──────────────────────────────────────────────────────────────┘
                          │
                          ▼
┌──────────────────────────────────────────────────────────────┐
│ Layer 2: Core parsers                                        │
│   src/ai_r/parsers/                                     │
│   • claude.py     — JSONL                                    │
│   • codex.py      — JSONL                                    │
│   • opencode.py   — SQLite (with snap/flatpak detection)     │
│   • antigravity.py — brain JSONL + SQLite/protobuf metadata  │
│   • pi.py          — JSONL session tree                      │
│                                                              │
│   Shared schema: Session, AgentName                          │
└──────────────────────────────────────────────────────────────┘
```

`ai-r` is a **read-only** session reader. There is no access
layer in front of the parsers: any caller that can reach the CLI,
the MCP server, or the Python package can read any session. Treat
the host's session directories as trusted-and-local — the tool does
not gate who may read what. What the reader's *caller* does with
session content is a separate concern: see
[Security — untrusted session content](security.md).

## Layer 1 — Public API

Three entry points:

### `ai-r` (CLI)
The CLI resolves each `get-body` ID through the event core. A single ID
returns one object. A batch preserves input order and reports missing
events alongside successful results. The CLI maps a session-scoped
`find-tool-calls --pattern '.*'` to a search without a name filter.
The shared search core resolves a single session directly per parser,
even without an agent hint.

Exit codes:
- `0` — success
- `1` — usage / argument error
- `3` — `FileNotFoundError` (session missing)

### `ai-r-mcp` (MCP server)
Stdio JSON-RPC. Twenty-one tools in four groups:
- 7 classic tools: `list_sessions`, `read_session`, `search_sessions`,
  `find_file_edits`, `find_tool_calls`, `session_stats`, `session_diff`.
- 5 event-core verbs: `query`, `get_body`, `aggregate`, `diff`,
  `detect_current`.
- 7 presets: `plan`, `incidents`, `network`, `quotes`, `audit_brief`,
  `locate`, `dossier`.
- 2 proof-link tools: `proof_mint`, `proof_verify`.

`find_file_edits.py` and `session_diff.py` share the static redirect scanner in
`src/ai_r/shell_edits.py`. It reads Codex shell calls and Antigravity
`run_command` arguments without execution. Both session types use a single
message scan to retain structured edits alongside redirects. The event
`diff` resolver uses the same scanner when resolving a shell target.
The scanner skips compound words such as `report".bak"` and paths with unquoted escapes to avoid reporting partial filenames.

`list_sessions` and
`read_session` are paginated (`limit`/`offset`, `limit=0` = uncapped)
and report a `truncated` flag when more pages remain. Errors are
returned as dicts (MCP prefers
structured errors to raised exceptions); a missing session returns
`{"error": "not_found", ...}`, an unknown agent or invalid argument
returns `{"error": "invalid_argument", ...}`.

### Python SDK
`ai_r.parsers.*` is importable. See [README.md](../README.md#usage)
for the canonical example.

## Layer 2 — Parsers

Every parser exports the same five functions:

```python
def list_sessions(base_dir: str | None = None) -> list[Session]: ...
def read_session(uuid: str, base_dir: str | None = None) -> Session: ...
def read_messages(uuid: str, base_dir: str | None = None) -> list[Message]: ...
def search(query: str, base_dir: str | None = None) -> list[Session]: ...
def session_exists(uuid: str, base_dir: str | None = None) -> bool: ...
```

`base_dir` is the testing hook — when omitted, parsers honour
`$AI_R_HOME` (treated as the user's `$HOME`) and fall back to
`~`. **This is the only side-effecting test seam**; do not add
others.

Path resolution per agent:

| Agent | Source of truth |
|---|---|
| Claude | `~/.claude/projects/<slug>/<uuid>.jsonl` |
| Codex | `~/.codex/{sessions,archived_sessions}/**/rollout-*.jsonl` and `rollout-*.jsonl.zst` |
| OpenCode | `~/.local/share/opencode/opencode.db` (or snap variants) |
| Antigravity | `~/.gemini/{antigravity,antigravity-cli,antigravity-ide,antigravity-backup}/brain/<uuid>/` + `conversations/<uuid>.db` (`.pb` / `conversation_summaries.db` / `subagents/<uuid>.json` fallbacks, dedup by `uuid`) |
| Pi | `~/.pi/agent/sessions/<encoded-cwd>/<timestamp>_<uuid>.jsonl` |
| ZCode | `~/.zcode/cli/db/db.sqlite` and rollout files |

OpenCode compares visible message IDs and roles in source order within each
SQLite database. The v2 reader batches metadata checks. A shorter v2 prefix
can be extended with legacy messages without reusing shared IDs. A newer,
completed legacy copy of the last shared assistant message can replace an
unfinished copy at that boundary. Conflicting histories keep v2. Session
metadata records recovery or divergence. Token accounting excludes replaced
rows and uses a v2 aggregate only when it can be attributed to the prefix.

OpenCode and ZCode count invalid JSON objects separately for SQLite
messages and parts. A warning gives the parser name and both counts.
Valid parts survive. Corrupt parts alone cannot create an empty turn.
OpenCode reuses read-only connections within a worker thread while the
source stamp and reuse window remain valid. Each worker closes its cached
connections on exit.
Claude incremental reads checkpoint each consumed line and retry an
incomplete final record from its first byte.

Codex inventory and fast ID lookup share discovery and modification-time
ordering in `parsers/_codex_files.py` across both roots. For a tie,
plain JSONL precedes Zstandard. If decoding stops partway through the
newest copy, a complete copy of the same session ID can take its place.
Message streams from different copies are never concatenated.
`parsers/_jsonl_stream.py` streams compressed data through Python's `compression.zstd`
when available, or the local `zstd` command otherwise. Discovery does
not unpack archives to disk. A missing decoder or a broken stream
interrupts the scan and prevents caching a verified negative search.

The shared JSONL reader keeps complete records within its decoded character
budget. A partial final record at the limit is discarded. A warning reports
counts of malformed, non-object and oversized records and whether the total
limit was reached. It contains neither file paths nor transcript contents.

The rounds exporter masks message text before deriving shortened fields.
Title length limits stop before a recognized secret if the cut would split it.
The note validator checks the template UUID header and the Session ID in
a Session section. Conflicting declarations fail identity validation.

Claude discovery and exact lookups check for empty project directories
before sorting candidate paths and tracking directory identities. A project
containing only an empty `memory/` directory is skipped for that scan.
Nonempty directories still participate in nested subagent discovery.
The one-shot CLI uses an optional parser-specific `list_sessions_cli` reader.
For Claude, a single pool of up to ten spawned processes checks batches of
project directories (4,096 or more) and parses large inventories (at least
two files totaling 32 MiB or more). Ordered results preserve ties and
parent reconstruction. Small inputs, daemon workers and environments
without multiprocessing use serial reads. No directory snapshot persists
across calls. The MCP server keeps its existing in-process cache.

The `Session` and `Message` models are shared; see
[`src/ai_r/parsers/models.py`](../src/ai_r/parsers/models.py).

ZCode replays sliding input snapshots and deltas by absolute message offset.
A full snapshot resets the conversation. Missing positions do not create
placeholder messages. For an assistant turn without text, a recorded
`error.data.message` supplies the text while the structured error remains
in `Message.extra`. Existing text takes precedence.

OpenCode resolves both native and Snap defaults under `AI_R_HOME` when set.
Explicit database paths retain priority. ZCode user messages preserve the
source in `extra.semantics` and normalize `real_user` to `human`, and
`system` or `agent_runtime` to `harness`. Unknown event origins stay unset.

### Session source diagnostics

`parsers/_history.py` records JSONL losses during the existing scan and checks
SQLite message and part rows with the history decoder. SQLite inventory reads
payloads to validate them, including recovered OpenCode tails. Single-session
checks restrict the query to the requested IDs. The CLI and MCP expose the
same `Session.completeness` before pagination. The first full SQLite scan
reads every payload. A bounded process-local cache reuses completed inventory
checks for the same file and WAL. File replacement and uncheckpointed writes
invalidate the cached checks.

ZCode also reuses a completed inventory across processes. The private
`zcode-inventory` directory under `~/.cache/ai-r` (or `AI_R_HOME`) stores
session IDs, counts, model identifiers, diagnostic codes and a fingerprint
of the database and WAL. Titles, paths and conversation text stay in the
source. The first scan and any changed database require full validation.
`parsers/_zcode_inventory.py` decodes model IDs with the same JSON reader as
single-session reads. It splits large databases into disjoint row ranges
read by up to fourteen processes. When the database exceeds the requested
SQLite mapping and is at most 4 GiB, the reader advances OS read-ahead hints
as part ranges finish. Each estimated window spans at most 1 GiB. Other
sizes retain a single hint. Hints are optional and never determine which
rows SQLite reads. Each worker retains the first occurrence of each model
per session in its range. The merge orders them by timestamp and message ID.
Parts belong to the session of their owning message. A missing primary key,
an unusable message ID, a source change during the scan or a worker failure
selects the serial reader. `_local_index.py` validates the inventory format
and generation, and shares the size limit, ownership checks, checksum and
atomic replacement with the UUID index.

### Search deadlines

The CLI and MCP transport route session searches through
`src/ai_r/_search_timeout.py`. It passes arguments on stdin, starts one
interpreter and reaps it on timeout. The budget covers worker startup
and search. A timed search has its own caches and cannot reuse a warm
server cache. Direct Python calls without a budget remain in process.

### Session boundaries and tool results

The CLI groups body requests by session. `events/_body.py` resolves each group
against one snapshot of events and messages, indexed by event ID for the
duration of that request. Both OpenCode storage formats share the extraction
of tool output and error text. Scoped quote searches use the selected sessions
for empty-result diagnostics. A block check rejects impossible matches before
the exact longest-match comparison.

The Codex parser skips inherited history only after matching the child and
parent headers. Child events start at the child's settings marker. Only one
opposite-format mirror of the same full user text is suppressed per pair.
The `parsers/_codex_selection.py` decoder handles both selection formats.
`_quote_records.py` orders, limits and redacts the resulting quote records.
Inline selections and response annotations remain part of the original text
for proof verification. Both Codex user record formats share the envelope
parser. The quote preset retains individual comments and exposes the shared
request separately with the same redaction and length cap as comments.
The Codex parser uses `parsers/_codex_forms.py` to link asynchronous forms
after mirror suppression. A matching acknowledgement and a unique subsequent
user reply must agree on the call ID, every question position and title.
The reply carries `qa` and its original call ID in `extra.qa_tool_use_id`.
The dossier uses that ID to link the answer to the question. Proofs hash the
original inline reply once. No synthetic message or decision is added.
After compaction, Codex reconciles unique local `response_id` usage with
`thread_token_usage` before replacing a short cumulative snapshot. Conflicts
without corroboration fall back to a labeled estimate or unknown. Legacy
logs without request records retain the cumulative counter. Guardian usage
and other threads are excluded.
Agent messages and task failures carry their native type in message metadata.
`parsers/_codex_content.py` separates visible text from encrypted parts.
For a Codex agent message with visible text, the event keeps delivery metadata
outside the content hash. `events/_projection.py` copies it into the query row
and masks addresses at the same boundary as other emitted strings. Ordinary
assistant turns retain their existing shape. An encrypted part alone creates
no additional turn. This preserves existing event IDs and hashes.

Codex recognizes invalid names, thread limits and occupied agent paths
as refusals for the matching pending `spawn_agent` call. A matching string
in an unrelated tool output has no such meaning.
Codex and Pi use the shared `_tool_link` helper for both sides of a tool
exchange. The event layer and `find_tool_calls` join on `tool_use_id`.
A single-agent, single-session lookup reads the session directly. Empty
results retain corpus diagnostics. One-shot CLI listings skip the process-local
inventory cache and its extra filesystem walk.

The network preset selects web and MCP calls in one query pass. It keeps
the original event IDs and applies the same risk and redaction rules to
known MCP URL tools. Other MCP calls contribute only to the unclassified
count for the selected corpus. The internal tool index links each event
to its original input even when date filters remove earlier calls in the
same message. Unknown MCP names require no second read. Domain redaction
precedes aggregation and pagination.

ZCode selection side chats keep `extra.forked_from` outside the subagent
cost tree. Antigravity retains system-authored failure notifications from
the mailbox envelope alongside task calls.

### UUID validation

Every parser validates the requested `uuid` before touching the
filesystem: path separators (`/`, `\`), whitespace, and `..`
(Claude) are rejected with `ValueError`. This keeps `read_session`
scoped to a single session identifier — no path traversal.

## Event core & cross-cutting modules

Above the parsers, a normalized **event core** (`src/ai_r/events/`) folds
every agent's messages into one agent-neutral `Event` stream
(`user_turn` / `assistant_turn` / `tool_call` (+ `tool_kind`) / `thinking` /
`plan_event`). The five event verbs (`query`, `get_body`, `aggregate`,
`diff`, `detect_current`) and the presets (`plan`, `incidents`,
`network`, `quotes`, plus the stage-4 auditor presets `audit_brief` —
`src/ai_r/audit_brief.py` — and `locate` — `src/ai_r/locate.py`) are thin
readers over that stream — `query` is the workhorse;
a preset wires a fixed chain of base verbs, never a second engine.

For a tool call, `events/plan.py` resolves the original call in its session.
The optional result lookup requires a single call and a single result with
the same non-empty tool ID. The default input and opt-in output share
redaction and character limits. Antigravity classifies source records during
its existing metadata scan. Its `record_counts` separates messages, results,
system records and other entries. The legacy `message_count` remains the
source record total. `parsers/_antigravity_records.py` orders steps within
each run and associates results with calls. A repeated user step zero starts
a new run. When the initial zero is missing, a later zero after another user
step also starts a run unless timestamps place it at or before the first user
step. Generated call IDs distinguish repeated steps. Explicit
result IDs reserve their calls within a response before positional matching.
The summary and message reader share that matching rule. A duplicate ID or
an unmatched call prevents the final response from appearing complete.
A malformed result ID leaves the result unlinked and counts as an invalid
payload. A terminal system failure can set `stop_reason` even when delivery
of the notice has status `DONE`.
ZCode uses the recorded error text when a failed tool has empty output.

The **model dimension** rides on that same taxonomy, not beside it: parsers
extract the producing model where the format records one (`Message.model`,
rolled up per session as `Session.models`; Claude assistant
`message.model` with the `<synthetic>` stub mapped to `null`, Codex
`turn_context.model`, OpenCode `message.data.modelID`, Pi assistant
`message.model`, Antigravity `MODEL/PLANNER_RESPONSE.model` — legacy
`overview.txt` brains without it stay `null`), every event
inherits the model of the message behind it (a `tool_call`/`plan_event`
carries its assistant turn's model), and the surface reuses the existing
verbs — a `model` facet on `query`, `group_by="model"` on `aggregate`, a
`models` list on session summaries, the current model on
`detect_current`. No new event type, preset or classifier; absence is
honest (`null`/`[]`, the `"(unknown)"` aggregate bucket), never guessed.

Several cross-cutting modules sit beside the core:

| Module | Responsibility |
|---|---|
| `privacy_scan.py` | `cli/commands/scan_cmd.py` runs a local publication check on an explicit path. The scanner reuses secret detection from `redact.py`, counts home paths, dialogue labels and optional literal terms, and reports incomplete reads separately. No MCP tool or automatic session discovery. |
| `redact.py` | Secret redaction on every emitting surface (title, message content, intent, qa) as `[REDACTED_<TYPE>]`, with a `redactions` type→count report. On by default. |
| `activity.py` | A3 session **recency**: the pure `session_activity` classifier (`now` injected, never read) → `age_sec` + `activity` (`fresh`/`stale` vs `AI_R_STALL_SEC`). An honest statement about the last written record only — deliberately NOT a process-liveness claim (F1.1). |
| `liveness.py` | Session **process-liveness** (see ADR below): fuses the `claude agents --json` pid registry (TTL-cached, sampled once per `list_sessions`) with `/proc` probes into `session_liveness` (`fresh`/`paused`/`zombie`/`dead`, honest `null` without a pid signal). The OS-derived complement to `activity.py`'s recency — Claude only, best-effort, never fabricated. |
| `user_refs.py` | User-attachment classification (see ADR below): the `USER_REF_KIND` dictionary + the extractors that fold a `user_turn`'s structured/text references into `{kind, target, origin}` for the `user_ref` facet + `user_ref_kinds` aggregate. Marks the pointer only — never fetches or sanitizes the referenced content. |
| `tokens.py` | Token accounting: `session_tokens` (exact where the agent records usage, a labeled estimate otherwise, honest `source=None` without signal) + `component_tokens` breakdown over the event taxonomy. `rollup_component_tokens` is the SSOT fold for a parent + its spawned children — it drops the parent's double-counted `task` bucket when children are present and reports `total: None` (never a fabricated `0`) when nothing is measurable; both rollup callers (`read_session(include_subagents)` and the CLI) share it. |
| `semantic.py` | Optional relevance re-rank (see ADR below): re-ranks the BM25 top-50 with a local ONNX embedding model. Strictly opt-in, fail-soft to BM25. |
| `serve.py` | MCP transport selection (see ADR below): `stdio` by default, opt-in shared `streamable-http` server with idle self-exit and systemd socket-activation support. Pure predicates (`resolve_transport`, `should_exit_idle`, `systemd_listen_sockets`) + a thin uvicorn runner. |

## Decisions

### ADR: no access-control layer

ai-r is a local, single-user tool that reads session files owned by
the host user. There is **no access-control / authorization layer by
design**: any caller that can reach the CLI, the SDK, or the MCP stdio
server already operates as the host user with full filesystem access to
those session files, so a caller-authorization gate ("may this caller
read this session") would guard nothing.

Identity ("which session is mine") is an **orthogonal** concern,
handled by `session.py` multi-candidate detection, not by authorization.

The separate content-trust concern (what a reader's caller does with
session text) is covered in [Security](security.md) and is unaffected
by this decision.

- **Amendment (v0.3.0) — the shared HTTP transport is the one exception.**
  The "no auth guards nothing" reasoning holds only while every caller is
  already the host user (CLI / SDK / stdio). The opt-in `streamable-http`
  transport breaks that premise: it is reachable over a socket, so a
  co-resident user or a browser page (DNS-rebinding) is a caller that is
  *not* the session owner. There the transport **does** carry access
  control — see the http-transport ADR below (SDK DNS-rebinding/Origin
  allowlist, always on for loopback; opt-in bearer token `AI_R_HTTP_TOKEN`,
  **required** — fail-closed — for any non-loopback bind). stdio and local
  callers stay auth-free by design; the exception is scoped to the socket.

### ADR: semantic re-rank as an optional extra

Earlier design deliberately shipped **no semantic embeddings** — relevance
was BM25 only, with no `torch` dependency and no persistent index. v0.3.0
revisits that stance and adds an **opt-in** semantic re-rank; this ADR records
the reversal and its boundaries.

- **What changed.** `sort="semantic"` (in `query` / `search_sessions`)
  re-ranks the BM25 **top-50** candidates with a local multilingual embedding
  model (`multilingual-e5-small`, ONNX via `onnxruntime` — no `torch`). BM25
  stays the primary retriever; the embedder only reorders a shortlist.
- **Why.** Cross-lingual recall: a Russian query over English sessions (and the
  reverse) is exactly where lexical BM25 is weakest. Re-rank buys that without a
  heavyweight stack.
- **Boundaries.** Strictly optional (`pip install "ai-r[semantic]"` + a one-time
  model download). No `torch`, no background daemon, no persistent index.
  Resource-capped: `AI_R_SEMANTIC_THREADS` (default 2) and idle model release
  (`AI_R_SEMANTIC_IDLE_SEC`, default 300 s, ~118 MB freed). The idle release is
  driven by the shared http server's existing idle loop (`serve.py`), not by an
  opportunistic pull on the request path (a request-path release can never free
  a model that is idle *because no request is arriving*, and only forces a
  redundant reload); a `threading.Lock` guards the shared model handle because
  the sync MCP tools run in a worker thread that races that loop. A4 is
  therefore meaningful for the long-lived http transport; stdio is short-lived
  per-agent with no persistent server to reclaim.
- **Fail-soft.** Missing package/model → `{active: false, reason, fallback:
  "bm25"}`; it degrades to plain BM25 order, never crashes.
- **Zero-LLM invariant preserved.** The embedder computes vector similarities;
  it generates no text and makes no model/network API call. The "no generative
  model in the read path" invariant holds — this is retrieval math, not an LLM.

### ADR: plan signals bind by file order, not timestamp

Earlier the `plan` preset ordered a session's plan revisions by **timestamp**
(the order `query` returns `plan_event`s in) and indexed the per-revision
signals (body / steps / version / final) by that ordinal. This ADR records the
reversal to **file (append) order** and why.

- **What broke.** Timestamps in a transcript are not guaranteed monotonic (a
  resumed or clock-skewed session can write a later revision with an *earlier*
  `ts`). When they were non-monotonic, the ts-ordinal pointed `plan()` at a
  *different* revision's body/steps/version, and `plan_feedback` disagreed with
  `get_body` (which already resolved by file order) — a silent
  wrong-revision result, invisible to tests because every fixture was
  monotonic.
- **What changed.** Plan signals and version/final kinds now key on the
  trailing `seq` of the event id (`"{session}:{seq}"`), a monotonic file-order
  index assigned as messages are read — the same order the signal detection
  itself walks. `plan()`, `plan_feedback()` and `get_body()` therefore always
  agree.
- **Boundary.** Public verb signatures are unchanged; this is an internal
  ordering-correctness fix. A non-monotonic-timestamp regression test now
  guards it.

### ADR: shared http transport (one server, not a per-agent stdio swarm)

The MCP server originally ran **stdio only**. Under stdio, every agent — and
every *subagent* — spawns its own `ai-r-mcp` process, each with a cold,
per-process cache, so N concurrent agents re-scan the whole session corpus N
times. On a real multi-agent fan-out this exhausted host RAM (swap thrash →
compositor starvation → graphical artifacts); a session audit measured ten
`ai-r-mcp` instances alive at once, two of them pinned at 20 % CPU. This ADR
records adding an optional shared transport as the fix.

- **What changed.** `AI_R_MCP_TRANSPORT=http` runs a single long-lived
  `streamable-http` server (localhost, default `127.0.0.1:8756`, path `/mcp`)
  that every agent connects to over HTTP instead of spawning its own process.
  One process → one warm cache → the corpus is scanned once, not per agent.
- **Cache must hold the corpus.** The warm-scan win is real only if the
  body-search haystack cache can hold every session; a cap below the corpus
  size makes a full-corpus `scope="body"` search thrash the LRU and re-parse
  every file. Measured on a ~1492-session corpus: at the old 256 cap the
  "warm" repeat was as slow as cold (1x); with the cap above the corpus it is
  ~17× faster (~150 s → ~9 s). The cap default is raised to 2048 and tunable
  via `AI_R_HAYSTACK_CACHE_MAX`; per-entry size stays bounded by
  `_HAYSTACK_CHARS_CAP`. Independent of the cache, the transport's other win —
  N resident processes collapsing to 1 (measured: 4 cold servers ≈ +1.2 GB
  RSS) — holds unconditionally.
- **Idle-off + respawn.** The server self-exits after `AI_R_MCP_IDLE_SEC`
  (default 900 s) with no in-flight and no recent request, and it accepts a
  systemd socket-activation fd (`LISTEN_FDS`/`LISTEN_PID`), so a `.socket` unit
  keeps the listener and respawns the service on the next connection — zero
  resident processes when idle. Idle-exit never fires while a request is in
  flight (active-request counter).
- **Boundaries.** Bind is localhost-only and **fail-closed**: `resolve_host`
  refuses a non-loopback `AI_R_MCP_HOST` unless the operator sets
  `AI_R_MCP_ALLOW_REMOTE=1` to opt in deliberately. `uvicorn` is imported
  lazily and shipped as the optional `ai-r[http]` extra, so stdio users need
  nothing new. The activity wrapper is raw-ASGI (not Starlette
  `BaseHTTPMiddleware`) so it never buffers the long-lived streaming responses
  streamable-http relies on.
- **Transport auth (v0.3.0).** The bind guard is not the only defense — a
  loopback bind is still reachable by any co-resident user and by a browser
  page via DNS-rebinding, and transcripts carry secrets. Two SDK-native
  controls now apply: (1) the `mcp` SDK's DNS-rebinding/Origin protection is
  pinned to the resolved host/port allowlist (always on for the loopback
  default; when `AI_R_MCP_ALLOW_REMOTE=1` the real host:port + http/https
  origins are added, never a blanket `*`); (2) an opt-in bearer token
  (`AI_R_HTTP_TOKEN`, constant-time compared via `hmac.compare_digest`, `401`
  otherwise) — **required, fail-closed, for any non-loopback bind** (remote
  without a token is a hard refusal). This raises the SDK floor to
  `mcp>=2,<3` (the line that ships `MCPServer.streamable_http_app` taking
  `stateless_http` / `transport_security` kwargs +
  `TransportSecuritySettings`).
- **Haystack cache correctness.** The warm-scan cache keys on
  `(agent, uuid, source identity, mode)`. The identity includes device, inode,
  size, modification and change times of the file and its SQLite WAL when present.
  A changed identity evicts the stale key
  (one live version per session, no dead-key pileup / LRU thrash), and
  eviction is bounded by **both** entry count (`AI_R_HAYSTACK_CACHE_MAX`) and
  total characters (`AI_R_HAYSTACK_CACHE_CHARS_MAX`) so a long-lived shared
  server cannot grow unbounded RSS. A single oversize session stays servable.
- **Concurrency — sync tools must not block the loop (amendment).** A shared
  server only pays off if it serves N agents *at once*, but the tool functions
  are synchronous corpus scans and mcp 1.x ran a sync tool **inline on the
  event loop** (`func_metadata.py`: `return fn(**args)`). So a single in-flight
  read/search froze the loop and starved every other connection until uvicorn's
  keep-alive dropped it (`not connected` under N parallel readers) — the shared
  cache was already thread-safe (`_haystack_cache_lock`), but the tools never
  actually ran concurrently. Fix (mcp 1.x): `_StrictArgsFastMCP.call_tool`
  offloaded a sync tool's dispatch to a worker thread. Since the mcp 2.x
  migration the SDK does this itself (`FuncMetadata.call_fn` runs a sync tool
  via `anyio.to_thread.run_sync`), so the override no longer offloads — the
  spec (worker-thread dispatch, N calls in flight at once) is pinned by
  `tests/test_mcp_concurrency.py`; and `timeout_keep_alive` is raised to
  `AI_R_MCP_KEEPALIVE_SEC` (default 120 s, above the max expected tool
  duration) so a briefly-idle connection is not dropped. **stdio serves one
  request at a time, so the worker hop is a behavioral no-op there**
  (back-compat preserved).
- **Back-compat / fail-closed.** `stdio` stays the default — existing sessions
  are unaffected until they opt in, with no mid-session break. An unrecognized
  `AI_R_MCP_TRANSPORT` is a hard error, never a silent fallback to the wrong
  transport.

### ADR: core read caches — one scan, one parse per unchanged session

An explicit agent filter on `read_session` also scopes child enumeration.
A single session ID in `query` can be probed directly without assembling
the full inventory. Empty responses use the signature-checked inventory
for both corpus size and UUID diagnostics, as do empty tool searches.

Direct queries and tool searches resolve each requested session once per
parser. The message cache accepts that resolved session so adapters can
read the selected file or database row without a second lookup.

Codex, Claude and Antigravity reuse process-local transcript summaries
across inventory refreshes. Each cache keeps one version per path and
prunes disappeared paths on discovery. A fixed entry limit would evict
the entire working set on successive scans of a larger archive. Keys
include device, inode, modification and change times in nanoseconds, and
size. Antigravity checks every transcript candidate in priority order.
Claude sidecars and Antigravity companion metadata are applied separately
so changes to parent links do not require parsing the transcript again.
Codex header probes can reuse the UUID from a summary with the same stamp.
Interrupted reads are retried. These caches hold metadata only and returned
sessions own their mutable fields.

Every hot core call (`iter_events` → `get_body` / `query` / the plan
projections / `audit_brief`) used to re-run the parser's full corpus scan
(`list_sessions`) AND a full transcript parse (`read_messages`) on every
invocation. Measured on a real corpus (455 sessions): 4.5 s scan + 0.2 s
parse per call; `audit_brief` alone walked the session five times (29.7 s
CPU on a 2.5 MB transcript); a parallel MCP batch of such calls serialized
under the GIL into ~100–120 s wall each and outlived every client timeout.
This ADR records the fix: repeat reads are now cached per process.

- **What changed.** Two caches in `parsers/_common.py`: (1) the
  **inventory cache** — the last `list_sessions` result per agent,
  revalidated by a stat-only signature of the parser's `source_roots()`
  (moved from `mcp_server`, which kept a private copy used by exactly one
  wrapper; the core hot paths and the MCP `list_sessions` now share one
  entry per agent); (2) the **message LRU** — `read_messages` results keyed
  by `(agent, uuid, path, mtime_ns, size)`. Alongside, `audit_brief` was
  restructured to a **single-scan** pass: one `query` materialization feeds
  the user/tool rows directly and hands its `plan_event` rows to
  `plan`/`plan_feedback` via the internal `_events` seam (the budget ladder
  and every output shape unchanged — equivalence is guarded by
  `tests/test_audit_brief_single_scan.py`).
- **Freshness = the stat key.** A HIT must be byte-identical to a MISS: any
  change (new/removed file, mtime bump, same-mtime size change) alters the
  signature/key and forces a fresh scan/parse. Per-file stats, never
  directory mtimes — appending to a live session file must not freeze it
  out of freshness. For OpenCode the shared SQLite DB bumps mtime on any
  write, invalidating every OpenCode entry at once (correct: any session
  may have grown). Fail-open, never fail-stale: unstattable roots/paths
  bypass the cache and read directly; failures are never cached.
- **Bounded memory, newest kept.** The message LRU is capped by entry count
  (`AI_R_MSG_CACHE_MAX`, default 8 — a parsed transcript costs several
  times its source size as objects, so the default covers the audit batch
  pattern, not the corpus) and by summed source bytes
  (`AI_R_MSG_CACHE_BYTES_MAX`, default 64 MiB); the single newest entry is
  never evicted (haystack semantics). The inventory cache needs no
  eviction: its key space is the agent registry (≤ 6 entries).
- **Thread discipline.** Same as the haystack cache: one lock guards the
  cheap dict touch; the scan/parse runs outside it; a concurrent
  double-parse of the same content is harmless (last writer wins, both
  fresh), and one object identity per key is served afterwards.
- **Boundaries.** The shared in-memory caches live in one process. Directory
  links below a source root disable reuse when the signature walk cannot
  verify their descendants. ZCode inventory and UUID membership also have
  separate, versioned disk indexes.

### Edit statistics

`_edit_scan.py` supplies the time bounds and resolved Claude sources used
by `find_file_edits.py` and `session_stats.py`. Duplicate Claude IDs resolve
to the same file as an individual read. Across agents, the session key
includes both agent and ID.

`_stats_edits.py` folds uncapped edit records into counts and distinct
intent ordinals. For a Claude-only scan, regrouping in one process can
reuse one bounded result under the same inventory generation, date bounds
and path filter. A change during the scan allows one retry. Interrupted
reads and unverified inventories cannot populate this cache. The cached
facts contain no transcript bodies or intent text.

### UUID text searches

`events/_uuid_index.py` reuses per-session candidates for a full UUID in
`query(text=...)` without a session filter. It indexes case-insensitive
substrings, including overlaps in
the full event text and tool arguments. A later search skips unchanged
sessions with no match. It can reuse the last matching events for each
session. Ordering, filters, limits, redaction and previews remain in `query`.

The event LRU is process-local with a 96 MiB estimated weight budget.
`events/_uuid_store.py` persists only session IDs, UUID memberships, source
fingerprints and a checksum. Files are private, replaced atomically and
limited to 32 MiB each. The index lives under `~/.cache/ai-r/uuid-index`
(relative to `AI_R_HOME` when set), or in `AI_R_UUID_INDEX_DIR`.
The first plain UUID query prepares it. The next process reads matching
events from their original sources. A damaged index is rebuilt. Each
parser has its own extraction version, so a change in searchable fields
can invalidate one agent's memberships independently.

Unscoped UUID searches check inventories and build matching events concurrently
with up to four threads. Codex and ZCode start first. Each worker reports its
own read interruptions. The reader merges the results in the original agent order.
The MCP and CLI query wrappers use the same per-request interruption check.
They retain available events and signal an interrupted read separately from
preview truncation and empty-result diagnostics.
On a cold search, `parsers/_uuid_probe.py` checks UTF-8 bytes before decoding
events. It keeps possible matches, including Unicode escapes for UUID
characters. It checks each chunk directly and joins only the 35-byte prefix
and suffix around a boundary. Compressed
rollouts are read through the Zstandard decoder. A negative check is valid
only for this UUID and the verified source generation. A different UUID
can still find events in the same file. The normal parser confirms every hit.
Claude and Antigravity probe files in parallel and propagate interrupted reads.
Claude keeps duplicate stems for canonical selection. Antigravity checks all
transcript copies and the external implementation plan before excluding a brain.
Codex skips unchanged non-matches by file fingerprint before reading the
header. Up to six threads probe files concurrently, with duplicate selection
in discovery order. A replacement between the header and the probe marks the
read interrupted and triggers a fresh read without excluding other copies.
Codex starts header reads at 8 KiB. The shared stream grows to 64 KiB before
the normal 1 MiB chunks, limiting text decoding beyond the header. For
rollouts of at least 4 KiB, the UUID
probe checks the same bytes as the header reader and continues on the open
stream. It retains 35 bytes across reads and opens each compressed miss once.
For a large Codex candidate, the summary and message readers share one
record stream. A completed projection can retain its summary and matching
events in the bounded process cache. Reuse requires the same file generation,
session ID and UUID query. Event reuse checks the summary date. A replacement
during projection triggers a fresh summary read. A later change to a probed
file, including a miss or an older copy, marks the scan interrupted and
retries selection once. The same retry covers new rollouts discovered after
the initial directory walk. Only successful probes with the same file fingerprint
are reused within that retry. A second change resolves the affected session IDs
again. Only the selected copy contributes events to the result.
The final source signature is also checked after event projection, including
on a cache hit. A change marks the query interrupted. For Codex, a change
detected at this check triggers one more selection before emitting events,
even if a damaged file prevented saving a complete index. The new selection
replaces the earlier results and reuses probes with unchanged file stamps.
An interrupted probe keeps the candidate for canonical reading. Older
compressed copies with an unverified tail still contribute read diagnostics. Codex
validates changed files independently when the
active rollout grows. Claude excludes the same auxiliary directories from
UUID signatures as from discovery. Large Claude project trees and Antigravity
session directories use bounded parallel stat calls in deterministic order.
Antigravity builds metadata indexes only
for roots with candidates. It ranks copies only for duplicate IDs that
survive the UUID probe. A transcript candidate needs no parent or workflow
index. Metadata-only candidates retain the full eligibility check. A plan
without a transcript can gain a title from a parent outside the session
directory. In that case the search bypasses cached membership. Only the
canonical reader reports errors in selected transcripts and plans.
ZCode reads spawn metadata once for a full inventory. Unscoped UUID searches
skip that directory for both database sessions and rollouts. Parent and noise
filters still use the full inventory.
For databases of at least 32 MiB, OpenCode and ZCode check message and part
payloads by owner, including both OpenCode layouts. A change to the database
or its WAL triggers a new check. Unreadable rows remain eligible for parsing.
For standard rowid tables, read-only workers probe disjoint message and part
ranges. The parent resolves candidate parts through their message IDs and
checks the database and WAL generation before accepting exclusions. Unsupported
schemas and failed workers use a complete serial check. OpenCode checks its
additional tables separately. When half or more of the database pages are
free, the probe skips the optional file-wide read-ahead hint. SQLite still
reads every relevant row.
Smaller databases use separate fingerprint maps per database in the
private index directory. A matching database and WAL generation permits
reuse. After a write, the reader hashes the source rows for each session,
including SQLite value types, before skipping unchanged non-matches.
The hash follows message ownership for legacy parts and includes ZCode
part order and tool usage. OpenCode also covers legacy tails.
The fingerprint reader can hash ZCode message and part rows in fixed ranges,
combining per-session digests in range order and retrying serially on worker
failure. The reader checks that the database and WAL remained stable before
using the exclusions. Nonstandard
ownership comparisons can require a full read. An unreadable JSON row
keeps its session eligible for retry while other verified memberships
remain reusable. After canonical source selection,
unchanged non-matches can skip message decoding even when another transcript
changes. Antigravity includes sibling conversation metadata in the source
signature because it can change which copy wins. Interrupted inventory
or message reads cannot certify absence.
An explicit inventory request uses the complete listing.

### ADR: `query` Phase-2/3 facets — `parent`/`group` landed, `kind` removed

- **What changed.** The `query` verb's stubbed forward-compat facets (which
  previously fail-loud-raised on any value) are resolved. `parent` (session
  subtree) and `group` (plan-task) are implemented; `kind` is removed from the
  core `query` and kept in the MCP wrapper **only as a fail-loud tombstone**
  (see below).
- **`parent`** — a session-level filter (like `noise`/`project_dir`, applied in
  `iter_events` before any message is read): keep events of every session that
  is a transitive `parent_uuid` descendant of the given uuid. Closure is built
  per-agent via `ai_r.events.model._descendant_uuids` (`parent_uuid` never
  crosses agents), cycle-safe, and the root session itself is excluded (its own
  events are reachable via `session=<uuid>`). An unknown uuid → honest empty
  result; an empty-string value fails loud.
- **`group`** — an event-level `plan_event` filter applied after collection:
  keep only plan_events whose `task_id` equals the value, reusing the SSOT
  `_assign_plan_kinds` grouping (no second grouper). Non-plan events never match
  a `group` filter; an empty-string value fails loud.
- **Why drop `kind`.** It 100 % duplicated `noise` (`noise="exclude"`≡top-level,
  `noise="only"`≡subagents; `is_noise()` = `kind=="subagent" or parent_uuid`).
  A second facet over the same signal violates the project's DRY rule, so the
  redundant facet was removed rather than implemented as an alias.
- **`kind` tombstone (fail-loud, not silent).** Simply deleting `kind` from the
  MCP wrapper is unsafe: the MCP transport silently drops a truly-unknown
  argument, so a stale client passing `kind="subagent"` would get an
  **unfiltered** result — a silent wrong answer, exactly what the project's
  "never silent" rule forbids. So the wrapper keeps a `kind` parameter that
  returns `invalid_argument` for any value, pointing the caller at `noise`. The
  core `query` (Python API) has no `kind` at all (a direct call raises
  `TypeError`).
- **Tombstone lifespan.** The `kind` tombstone is kept through the `0.5.x` line
  and removed in `0.6.0` — a bounded fail-loud window giving callers time to
  migrate to `noise`, after which the dead parameter leaves the hot path.
- **Boundaries / invariants.** Both facets are ignored on the `relative_to`
  walk (the anchor pins one session), consistent with `noise`/`project_dir`;
  validation still runs up-front so a malformed value fails loud even there.
  `iter_events` gained a `parent` parameter. `plan()` and `incidents` keep their
  own independent `kind`/`group` parameters — different verbs, unaffected.

### ADR: fail-loud on unknown MCP arguments (surface-wide)

- **What.** `mcp_server.mcp` is a `_StrictArgsMCPServer` subclass (mcp 2.x
  `MCPServer`; was `_StrictArgsFastMCP` on mcp 1.x); its `call_tool`
  rejects any argument key absent from the called tool's declared schema with
  `{"error": "invalid_argument", …}` (listing the accepted parameters) *before*
  the tool runs. Unknown *tool names* fall through to the base class; declared
  arguments are never short-circuited.
- **Why.** The SDK builds a pydantic model per tool from its signature and
  pydantic **silently drops** unknown keys, so an invented/mistyped parameter
  produced a successful-looking but **unfiltered** result — the same "never a
  silent wrong answer" failure the `kind` tombstone (ADR above) was created to
  avoid, but `kind` covered only one facet. This closes the class for every
  tool with one transport-seam check (`set(arguments) − schema.properties`),
  not a per-tool guard.
- **How it was found.** A self-referential usage audit — ai-r reading its own
  development history (`find_tool_calls tool_name_pattern="mcp__ai-r__"`, 236
  calls) — surfaced two real phantom-parameter calls (`plan(limit=…)`,
  `list_sessions(since=…)`) that had returned unfiltered results with no error.
  This is exactly the "why / was-it-needed" audit the project sells, applied to
  the project itself.
- **Boundaries.** Deterministic, no data read on rejection. Pure helper
  `_unknown_tool_args` is unit-tested; `tests/test_mcp_strict_args.py` covers
  the phantom cases and declared-argument passthrough.

### ADR: mcp 2.x migration (FastMCP → MCPServer)

- **What.** The dependency floor moves `mcp>=1.9.0` → `mcp>=2,<3`
  (`pyproject.toml`). `mcp 2.x` renamed `mcp.server.fastmcp.FastMCP` →
  `mcp.server.mcpserver.MCPServer` and moved the conversion seam: `call_tool`
  now returns a protocol `CallToolResult` (built via `FuncMetadata.call_fn` /
  `convert_result`) instead of the raw tool value. `_StrictArgsFastMCP` became
  `_StrictArgsMCPServer(MCPServer)`; the unknown-argument guard is unchanged
  (same `invalid_argument` envelope, checked before dispatch), but the error
  dict is wrapped with `tool.fn_metadata.convert_result` so the wire payload is
  byte-identical to a tool returning it.
- **Removed seam.** mcp 2.x runs sync tools on a worker thread itself
  (`FuncMetadata.call_fn`: `anyio.to_thread.run_sync`), so the mcp 1.x
  `_call_tool_blocking` / `anyio.run` offload hack is deleted; the spec it
  pinned (off-loop + concurrent sync dispatch) stays enforced by
  `tests/test_mcp_concurrency.py` against the SDK path.
- **http wiring.** `streamable_http_app()` takes `stateless_http` /
  `transport_security` per call (no `mcp.settings` pinning in 2.x), so
  `serve.apply_http_settings` now *returns the app kwargs* instead of mutating
  settings; `run_http` passes them to `mcp.streamable_http_app(**kwargs)`.
  The in-memory test transport `mcp.shared.memory.create_connected_server_and_client_session`
  is gone; tests use `mcp.client._memory.InMemoryTransport` + `ClientSession`.
- **Boundaries.** No tool surface changed: same tools, signatures, docstrings
  and payloads. Pinned by `tests/test_mcp_strict_args.py` (unwrap the
  `CallToolResult` JSON text) and `tests/test_serve_stateless.py`.

### ADR: `user_ref` — a user-attachment dimension over `user_turn` (Q1)

"What the user attached to a turn" — files, urls, images, IDE-injected context —
is a new dimension recorded on the existing `user_turn` event, not a new event
type or a second classifier. This ADR records the addition and, critically, the
reader/consumer boundary it deliberately does NOT cross.

- **What changed.** Each `user_turn` event gains a `user_ref` entry in `refs`
  per attached thing: `{kind, target, origin}`. `kind` ∈
  `file|url|image|attachment|ide_context` (`USER_REF_KIND` in
  `ai_r/user_refs.py`); `origin ∈ structured|text` distinguishes a real
  content-part (`structured` — the user definitely attached it) from a
  prose-mined reference (`text` — a `<doc path>`/`<ide_*>` block, a bare URL, an
  `@mention`). The surface reuses the existing verbs — a `user_ref` facet on
  `query` (`any` / a kind / a `target` substring), plus hoisted `user_refs` /
  `user_ref_kinds` row fields so `aggregate(group_by="user_ref_kinds")` works
  directly. No new event type, verb or preset.
- **Why.** An audit for "what context did the human actually bring in" was
  previously invisible — attachments were flattened into prose or (OpenCode)
  miscounted as a tool_use. The dimension surfaces intent-of-input on the same
  taxonomy the rest of the reader speaks.
- **Per-agent honesty.** Structured signals only where the format records them:
  Claude `image` parts + text-mined refs; OpenCode a `file` content-part on the
  user role (a bug-fix — it used to be classified as `tool_use`); Codex
  `input_image`; Antigravity lifts structured `media` items on `USER_INPUT`
  (`mime_type`/`uri`; legacy `overview.txt` brains carry none and fall back to
  text-only); Pi carries no structured attachment signal, so it contributes
  only the text path (honestly empty when the prose carries none,
  never fabricated). `ide_context` is tagged distinctly because an
  `<ide_opened_file>` / `<ide_selection>` injection is weaker evidence than a
  deliberate attachment. A URL inside a fenced code block is not extracted.
- **Boundary — mark, do not fetch or sanitize (the load-bearing decision).**
  `target` is a POINTER only. ai-r records THAT a reference exists; it never
  follows it, never reads the referenced file/url, never sanitizes its content.
  Following the pointer is the consumer's job — and a consumer that does so MUST
  wrap the fetched bytes through `ai_r.security.sanitize_session_text()`, because
  external content pulled from a `target` is the maximum-injection tier and
  compounds the untrusted-source chain (see [Security](security.md)). The
  `target` string itself is redacted on emission (F2.1 `redact_text`) like any
  other text/intent — that is the only transformation ai-r applies to it.
- **Invariants.** Additive to `refs`; the `user_turn` event `sha256`/identity is
  unaffected; a turn with no attachment keeps the base shape (no empty
  `user_ref`). SSOT `ai_r.user_refs`.

### ADR: thinking is opt-in, not silently in the searchable body (Q2)

Earlier, captured model reasoning (`Message.thinking`) was folded into the
body-search haystack automatically — "reasoning is now part of the searched
body". This ADR records the reversal to **opt-in** and why.

- **What changed.** Thinking is no longer in the default search or output.
  `search_sessions` / `query` (text haystack) / `read_session` / `get_body` take
  `include_thinking` (default `false`); `true` restores the old
  reasoning-in-search behaviour. A new `assistant_turn.has_thinking` boolean
  hint + a `query(has_thinking=…)` facet let a consumer find turns that HAVE
  reasoning and pull it on demand.
- **Why.** Two reasons. (1) **Separation of drafts from conversation** — an audit
  for what was actually said/done should not be polluted by a model's internal
  scratchpad; reasoning is a different kind of text and now stays a distinct
  field, opt-in. (2) **Budget** — the reasoning of a large session can dwarf its
  prose, so folding it into every default search inflated the haystack an auditor
  pays for. Reachable-on-request is the right default for a signal that is
  usually noise to the "what happened" question.
- **Boundaries.** `include_thinking=true` on `read_session`/`get_body` adds a
  SEPARATE `thinking` field alongside `content`/body — reasoning is never merged
  into the conversation text. Some agents stream reasoning as a separate, text-less
  record (common in Claude, the norm in Codex); rather than lose the per-turn hint
  there, the parser folds an orphan reasoning record's `thinking` onto the adjacent
  answer message (`fold_orphan_thinking` in `ai_r.parsers._common`), preserving
  `message_index`, so `has_thinking` / `read_session` / `get_body` surface reasoning
  uniformly for Claude / Codex / OpenCode / Pi / Antigravity (`MODEL/PLANNER_RESPONSE.thinking`;
  legacy `overview.txt` Antigravity brains carry no reasoning signal and report
  `has_thinking=False`). The one residual gap is a reasoning
  record with no following answer text before the next user turn (a rare tail),
  which stays capture- and search-only. `component_tokens.thinking` accounts for the
  volume regardless.
- **Fail-soft / invariants.** `has_thinking` is a hint, explicitly **not** part
  of the event `sha256` (adding it changes no identity), and the query row emits
  it only when `True`. The default (`include_thinking=false`) output is
  **byte-identical** to before the flag existed — `read_session` never inlined
  thinking into `content`, so the default projection is unchanged; only the
  opt-in path adds the extra field. SSOT `Message.thinking` + the
  `include_thinking` plumbing in `ai_r.events` / `ai_r.mcp_server`.

### ADR: subagent cost — a price on the existing `task` call, not a new taxonomy

ai-r could say a subagent was spawned (`tool_kind=task`, `resolve_tool`), but not
what it *cost*. The parent transcript carried the answer all along — a
record-level `toolUseResult` sidecar with the child's resolved model and its
exact billed usage — and the parser dropped it, keeping only
`{content, is_error, tool_use_id}` from the tool result. "Which subagent burned
the budget, and on which model" therefore required hand-parsing JSONL.

- **What changed.** The sidecar is normalised onto the EXISTING tool-result entry
  as `subagent` (`model` / `agent_type` / `tokens` / `status` / `duration_ms` /
  `tool_uses`) and surfaced by `find_tool_calls` alongside a new `tool_use_id`.
  `read_session(include_subagents=True)` children gained `tokens`, `models`, and
  a joined `subagent_type`/`status`. `session_stats` gained `group_by="model"`.
- **The child join is opt-in (`with_subagent_cost`), because it costs disk.** The
  parent-side sidecar answers "what did this spawn cost" for a COMPLETED spawn,
  but for a background spawn it was written at launch and names neither the
  persona nor the tokens — and background spawns are the majority (measured:
  701 of 981 sidecars `async_launched`, none carrying `agentType` or `usage`).
  Recovering those requires reading the child's own transcript + meta, one small
  file per spawn. On a single `read_session` that is already paid; on a
  cross-corpus `find_tool_calls` scan it would be a per-spawn I/O storm nobody
  asked for. So `find_tool_calls` keeps the join behind `with_subagent_cost=True`
  (default off = the parent sidecar verbatim, byte-identical to before, zero
  extra reads), and both callers route through ONE resolver —
  `session_stats.subagent_cost_facts` / `subagent_costs_by_spawn` — rather than a
  second, drifting copy of the persona/token join (the DRY rule this repo
  enforces). The child is the source; the parent sidecar is the fallback for a
  child that cannot be joined (not yet on disk, meta corrupt), and only a child's
  `exact` tokens are lifted into `find_tool_calls`' billing field — an estimate
  is never merged there.
- **Child tokens follow the honest three-tier `source` ladder — `exact` is NOT
  guaranteed per child.** `read_session` rollup children carry
  `session_tokens(child)`, which is `exact` only where the child's transcript
  records usage; a truncated or reference-only child yields a labeled `estimate`,
  and a signal-less one `source: null`. On the real corpus a single parent's
  rollup returned children `{exact: 8, estimate: 2}`. The emitted field was
  always honestly labeled — this ADR (and the docs) simply stopped *claiming*
  a blanket `exact` the code never promised, because a project selling honest
  measurement cannot ship a spec that reports `estimate` as `exact`. A
  regression test seeds a usage-less child and asserts the rollup marks it
  `source != "exact"` (not a fabricated `exact`, not a zero).
- **Why a dimension, not a second classifier.** The spawn is already classified
  by `resolve_tool`; cost is a new *measurement* over that call, exactly as
  `model` was a dimension over the event taxonomy rather than a parallel one.
  Building a separate "subagent registry" would have duplicated the classifier
  the project already trusts (the DRY rule this repo enforces).
- **Why `model` is the load-bearing field.** A subagent may resolve to a model
  DIFFERENT from its parent's — a persona can pin a cheaper tier. So the parent's
  model does not answer what a child cost, and a child still running the parent's
  model is precisely the signal that an unpinned persona is burning the expensive
  tier. This is the measurement that makes a model-pinning policy auditable
  instead of aspirational.
- **Honesty guards.** The sidecar is record-level while one record may carry
  several `tool_result` parts; with more than one, attribution would be a guess,
  so the sidecar is **dropped** rather than billed to the wrong subagent (fail
  closed). Ordinary tools also carry a `toolUseResult` (often a plain string) —
  only a subagent-shaped payload is lifted. `tokens.source` is always `"exact"`:
  billed usage, never an estimate mixed into the same field.
- **Background spawns (fail-soft) — and why the persona comes from the CHILD.**
  A background spawn writes its sidecar at launch (`status: async_launched`),
  before the run exists: it names a model but carries neither usage nor
  `agentType`. These are the MAJORITY of spawns in a real vault, so a design
  that read the persona from the parent's sidecar would leave most children
  anonymous — an adversarial review of this very change measured 0 of 54
  children named. The persona is therefore read from the child's own
  `agent-*.meta.json` (`extra.subagent_type`, alongside the `toolUseId` /
  `spawnDepth` that file already supplied), and the exact tokens from the
  child's own transcript. The parent sidecar is the FALLBACK, not the source.
  Absence still stays absence — a background spawn's `subagent.tokens` is
  omitted rather than reported as zero, because "free" and "not yet measured"
  are different claims. SSOT `_subagent_sidecar` + `_read_subagent_meta`
  (`ai_r.parsers.claude`) + the rollup in `ai_r.mcp_server`.
- **What is NOT claimed.** `total` is the harness's `totalTokens` where present.
  In the corpus checked it equals the sum of the `usage` components in every
  completed spawn (280 of 280), so no claim is made that it captures rounds
  `usage` misses — it is simply the number the harness bills, preferred over a
  locally recomputed sum. Where a sidecar records `usage` but no `totalTokens`
  (never seen in the corpus, but not forbidden by the format) the sum is the
  documented fallback, and where it records neither there is **no** token block
  at all. `tests/test_claude_subagent_cost.py` pins all three branches, so a
  later "simplification" to a locally recomputed sum turns the suite red instead
  of silently changing what every cost report means. Numbers are ints: a JSON
  `true` is not a token count (a bool is an `int` in Python — the parser rejects
  it explicitly, and a regression test seeds a bool-poisoned sidecar).
- **Measured, not assumed.** The two claims this design rests on were checked
  against the real corpus at the time of the change: background spawns are the
  majority (701 of 981 sidecars are `async_launched`, and none of them carries
  `agentType` or `usage`), and every child's own `agent-*.meta.json` names its
  persona (1191 of 1191). That is why the persona is read from the child and the
  parent sidecar is only the fallback — the reverse would leave ~72 % of spawns
  anonymous.

### ADR: `audit_brief` + `locate` — auditor presets (stage 4, token-lean reading)

Auditing a session through the raw surface costs a hand-built chain
(`read_session` + `query` + `plan` + token math) and an unbounded amount of
output; finding a half-remembered session costs a manual walk over five
agents' stores. Both are the exact shape the project preset rule exists for:
a frequent chain **with an algorithm inside** (deterministic selection + a
token budget), so each became one call rather than a documented example.

- **`audit_brief` (`src/ai_r/audit_brief.py`)** — a budgeted one-call session
  digest. The baked chain reuses only existing projections: ONE
  `query(session=…)` scan (user turns + tool rows), `aggregate` folds for the
  tool/file footprint, `plan`/`plan_feedback` for the decision trail,
  `ai_r.tokens` for the token breakdown — no new event taxonomy, no second
  classifier (the DRY rule this repo enforces). The algorithm inside is the
  **budget ladder**: the digest is measured on its ACTUAL serialized JSON and
  tightened in a fixed order (tool-error details → per-file list → plan
  bodies/feedback texts) until it fits `budget_chars`. **User turns are the
  auditor's ground truth and are never truncated** — when they alone exceed
  the budget the response says so (`over_budget: true` + a note naming the
  full projections) instead of silently clipping them. The session-scoped
  file footprint reads the edit/write rows' existing `file` refs rather than
  the `find_file_edits` core, because that core has no session facet (it
  scans the corpus by `path` substring) — the classifier is reused, not
  duplicated.
- **`locate` (`src/ai_r/locate.py`)** — session lookup across every agent by
  full uuid, id prefix, or case-insensitive title substring. A thin preset
  over the per-parser `list_sessions` inventory (zero new scanning code):
  deterministic match (uuid/path-stem prefix = `id`, title substring =
  `title`), rank by last activity descending, and per match the location
  facts plus the ready-to-run `read_command` / `resume_command` (F2.2 —
  text only, never executed). `readable` is an honest local-content claim:
  a reference-only stub (Desktop metadata without a transcript) is listed
  but marked not readable. Zero matches → closest-title suggestions +
  diagnostics, never a fabricated match.
- **`locate --web` v1 is honest-scope by decision.** A local tool cannot
  enumerate claude.ai's cloud store, so v1 reports only web sessions KNOWN
  LOCALLY: materialized hook-export files (`$SW_HOME/web-sessions`) and
  `~/.claude.json → projects[*].lastSessionId` teleport stubs — the latter
  explicitly marked `content_local: false` (the id is known, the transcript
  is not on this machine; absence is honest, never fabricated). The fuller
  source — a per-repo teleport-picker sweep — requires driving the CLI under
  a PTY and is a documented follow-up, deliberately NOT built into a read-only
  reader now.
### ADR: process-liveness as an OS-signal complement to recency, not a rewrite of it

`activity` (A3 recency) is deliberately silent about the *process*: a session
file cannot show whether its producer still runs, so F1.1 forbids ai-r from
turning "nothing written for a while" into "crashed". That honesty left a real
gap for a supervising poller — a *stale* session is either paused-but-alive or
dead, and the transcript cannot tell them apart. The consumer was told to
"correlate `activity == stale` with an OS pid check" themselves; a recurring
operational lesson ("stale ≠ dead") showed that inference kept getting
re-derived by hand instead of being answered once, at the source.

- **What changed.** A new `liveness` field on `list_sessions` summaries and
  `detect_current` answers exactly that, from a *verifiable* OS signal rather
  than the agent's own say-so (a self-declared status could lie; `/proc`
  cannot). It fuses two signals: the `claude agents --json` pid registry (a
  first-party map of running Claude sessions → pid) and `/proc` probes on that
  pid — process present (`/proc/<pid>/comm` readable) and holding open fds
  (`/proc/<pid>/fd` non-empty; the kernel closes every fd when a process goes
  defunct, so an empty fd table is the zombie signature). The verdict:
  `fresh`/`paused` (alive, recency fresh/stale), `zombie` (present, I/O dead),
  `dead` (registry named a pid `/proc` no longer shows), `null` (no pid signal).
- **Why a complement, not a replacement.** `activity` stays the pure recency
  classifier (F1.1 unchanged, `activity.py` untouched); `liveness` layers the
  process verdict on top and *reuses* the recency label to split `fresh` vs.
  `paused`. Building liveness by mutating `activity` would have re-fabricated
  the very claim F1.1 forbids. The pure core `session_liveness(activity,
  pid_alive, io_alive)` stays hermetically testable; only the resolver touches
  `/proc`/the registry (DRY: pid presence reuses `session._pid_comm_starts_with`
  with the empty prefix rather than a second `/proc` reader).
- **Why honest `null`, and why only Claude.** Only Claude exposes a pid
  registry, so every non-Claude session reports `null` — no signal, never a
  guess. Absence *from* the registry is also `null`, never `dead`: the registry
  is not assumed exhaustive, so `dead` is emitted only when a concrete pid
  turned out gone. Everything is best-effort — a missing `claude` CLI, a
  timeout, a non-zero exit or unparseable output all collapse to `null`, never
  an error — and the registry is sampled once per `list_sessions` call
  (TTL-cached ~2.5 s), not once per session, so a listing spawns the subprocess
  at most once. SSOT `ai_r.liveness.session_liveness` + `resolve_session_liveness`.

### ADR: Antigravity v1.5+ parity — brain JSONL + read-only SQLite/protobuf metadata without external dependencies

Earlier Antigravity support treated `~/.gemini/antigravity*/brain/<uuid>/` as a
markdown/overview scratchpad, leaving subagent hierarchy, `project_dir`, tool
results (`is_error`), exact tokens, `model`, `thinking`, and structured `media`
attachments blank. Antigravity v1.5+ stores full structured sessions across two
companion layers; this ADR records bringing the parser to full parity while
keeping the zero-external-dependency core and read-only invariants intact.

- **What changed.** Four roots under `~/.gemini/{antigravity,antigravity-cli,antigravity-ide,antigravity-backup}/`
  are scanned and deduplicated by `uuid`, pairing the transcript layer in
  `brain/<uuid>/.system_generated/logs/` (`transcript_full.jsonl` >
  `transcript.json` > `transcript.jsonl` > `overview.txt`) with the metadata
  companion `conversations/<uuid>.db` (`trajectory_metadata_blob` where
  `id='main'`, falling back to `conversations/<uuid>.pb`,
  `conversation_summaries.db`, and
  `<parent_brain>/.system_generated/subagents/<uuid>.json`). From `.db`/fallbacks
  come `project_dir` (`file://` workspace URI in `f1.1`/`f7` or `workspaceUris`),
  session `created_at` (`f2`), and subagent hierarchy (`f5`=`parent_uuid`,
  `f6`=`root_uuid`, `f8.1`=`subagent_type`, `f8.2`/`f8.3`=`title`/`prompt`,
  `f17`=`spawn_depth`). From `MODEL/PLANNER_RESPONSE` and `USER_INPUT` come
  per-call and per-message exact tokens (`input_tokens`, `output_tokens`,
  `cache_read_tokens`), `model` (`Message.model` / `Session.models`), `thinking`
  (`Message.thinking` / `has_thinking`), per-step `created_at`, `USER_INPUT.media`
  attachments (`user_ref`), the full tool vocabulary (`edit_file`,
  `replace_file_content`, `multi_replace_file_content`, `write_file`,
  `write_to_file`, `read_file`, `view_file`, `run_command`, `invoke_subagent`,
  `search_web`, `read_url_content`), and authoritative tool outcomes
  (`ERROR_FLAG_RELIABLE_AGENTS`). `resume_command` stays honestly `null`
  (Antigravity has no CLI resume-by-UUID flag).
- SQLite metadata queries in `parsers/_sqlite_metadata.py` read committed
  changes from the live write-ahead log. If SQLite cannot open a checkpointed
  database in a read-only directory, the parser can retry the query using
  a short-lived immutable connection. It checks the file identity, size,
  timestamps and absence of journal and shared-memory files before and after
  the query. A detected change invalidates the result.
- **Why stdlib `sqlite3` (`mode=ro`) + a ~60-line protobuf wire decoder (no
  `protobuf` dependency).** Both `trajectory_metadata_blob.data` in `.db` and raw
  `.pb` files encode a small set of stable protobuf wire tags (varints and
  length-delimited strings/submessages). Adding Google's `protobuf` runtime +
  generated descriptors to read ~10 scalar/string fields would pull a heavy wheel
  and version-skew surface into the stdlib-lean parser layer for a single agent.
  Opening `.db` via SQLite URI `mode=ro` with a short `0.5s` timeout guarantees
  strict read-only access without stalling on live IDE writes, while a compact
  pure-Python wire-format reader decodes varint/length-delimited fields
  deterministically, skips unknown field numbers, and fails soft on unsupported
  wire types without crashing.
- **Why sorting by `step_index` before positional correlation is mandatory.**
  `transcript_full.jsonl` flushes steps as they *finish*, so on-disk line order is
  **non-monotonic in `step_index`** (in observed sessions tool-result steps `2..8`
  sit on disk *before* the `MODEL/PLANNER_RESPONSE` at `step_index=1` that
  invoked them), and neither `tool_calls[*]` (`{name, args}`) nor `MODEL/GENERIC`
  carries a `call_id`. Records must therefore be sorted by `step_index` before
  assembling messages: a `PLANNER_RESPONSE` at `S` with `N` `tool_calls` then
  binds positionally to the next `N` tool-result steps (`MODEL/GENERIC`, marking
  `status in ("ERROR", "INVALID")` or non-empty `error` as `is_error=True`),
  which also stops `MODEL/GENERIC` payloads from being mis-emitted as assistant
  text.
- **Fail-soft & legacy `overview.txt` degradation.** `transcript_full.jsonl` is
  preferred over `transcript.jsonl` (which carries `truncated_fields`), while
  raw byte-sliced `logs/chunks/*` are avoided when the full log exists; truncated
  streaming tails or malformed JSON lines are skipped per-line without aborting
  the session. Legacy `overview.txt`-only brains without `.db`/`.pb` companions
  or step-level metadata degrade honestly to `project_dir=None`,
  `parent_uuid=None` (`kind="agent"`), `models=()`, `thinking=None`, and
  `source="estimate"` tokens — never crashing and never fabricating missing
  signals.

### ADR: Share user-turn provenance across selection, outcomes and audit inventories

`origin.py` classifies user messages once per consumer from parser metadata
and the shared marker rules. The event layer enriches references after the
legacy hash is computed to preserve existing evidence links. The derived
classification is outside that hash. The query origin filter applies before
the walk count or ordinary limit. File grouping reuses the event path.

`dossier.py` consumes query events and parsed messages. It compares child
inventory with recorded task calls and, for Claude, the subagent directory.
Other agents have a null filesystem count. Recorded project paths and
lexical file parents provide root hints. The preset never opens a repository
named by a tool input. `cli/commands/dossier_cmd.py` and the MCP wrapper
expose the same JSON. Short bodies, previews and optional question or plan
details are dropped in stages before reporting any remaining budget excess.

`dossier_chain.py` traverses mentions in both directions. It prioritizes
explicit links, then recent sessions. The sample covers up to 24 additional
sessions and 5,000 events, scans up to 65,536 characters per text or input,
and retains up to 1,024 edges and 64 related sessions. These bounds do not
limit the time spent enumerating the underlying session store. The order
uses first-event timestamps and flags contradictory mentions. The caller
decides whether a newer reader continued the work.

Project-scoped CLI, MCP and event scans use `project_paths.py` to match recorded directories through verified local aliases. See [session origin](methods.md#session-origin-project_dir--launch_surface).
