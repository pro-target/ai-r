# Changelog

All notable changes to this project are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.0] - Unreleased

### Added

- `ai-r scan PATH` checks local publication files for possible privacy leaks
  and reports counts without revealing filenames or matching text.

- `dossier` collects turn references, questions, plans, child sessions and
  bounded cross-session evidence. Small budgets retain every turn ID and
  report overruns.
- `query` filters user turns by `origin` (human, harness or ambiguous)
  and exposes the target `file` on edit and write events. Child sessions
  no longer treat delegated instructions as user verdicts.
- Large Claude CLI inventories can scan in parallel with a serial fallback.

- **Cryptographic proof links (`ai_r.proof`, `ai-r proof mint|verify`, MCP
  `proof_mint` / `proof_verify`).** Canonicalizes user turns across parsers
  (`canonical_user_text`, folding ZCode `conversation_quotes`, `qa`, and
  `user_refs` while keeping plain prompts byte-identical to raw
  `UserPromptSubmit` text), mints compact `proof:<sid>:<sha16>` tokens from
  `<uuid>:<N>` (plus `--last-user` for hooks), and verifies tokens against both
  session transcripts and the L1 HMAC-chained `history.jsonl` anchor log
  (`ANCHORED`, `HMAC_INVALID`, `TRANSCRIPT`, `ROLE:<role>`, `MISMATCH`,
  `NOT_FOUND`). Supports `--claim` raw-text matching, emission-time redaction
  before slicing, age reporting, composite-part flags, and a 600-char /
  400-token output ceiling with `get_body <uuid>:<N>` hint.

- **New `ai-r usage <needle>` subcommand: mentions vs uses for an arbitrary
  entity.** `mentions` counts sessions whose title/body mentions the needle
  (the `search_sessions` core, `scope=all`); `uses` counts tool calls whose
  input actually contains the needle (the `find_tool_calls` core's
  `input_contains` facet — a fact of use, not a conversation about it). The
  two counts always agree on scope: `--agent` / `--project` (substring on the
  session's project dir) / `--days` are resolved once into a session set both
  cores see. `--json` emits the machine-readable rollup (with a per-agent
  breakdown); the human output prints `needle | mentions | uses` plus the
  per-agent rows when no `--agent` was given.

- **New `ai-r struggle` subcommand: agent struggle signatures from the ZCode
  registry.** Four detectable signatures, alert-ready records
  (`session | kind | severity | evidence | ts`, plus `reset_at` for quota
  deaths): **sd** (silent death — an `error` turn with zero output tokens
  after at least one model request), **qd** (quota death — the strict
  `[1308][Usage limit reached …]` provider regex on tool *outputs* of errored
  sessions; `--loose-markers` opt-in admits substring markers with the
  documented false positives), **ll** (overspending builder — a turn with
  `tool_call_count` above the corpus P95 preset) and **br** (blind retry —
  consecutive same-tool calls with canonically identical input, at least one
  of the pair errored; v1 cost bound: only errored/signalled sessions or a
  pinned `--session` are scanned). `--kinds` selects a subset,
  `--since`/`--until` bound turn starts, `--top` caps records per kind
  (0 = unlimited, negatives rejected), `--json` feeds the TG-alerter
  directly. v1 adapter covers `zcode` only. SSOT `ai_r.struggle`.

### Fixed

- Tool-call searches reuse resolved session sources instead of looking up
  each session ID again during a bulk scan.
- Claude task notifications in queued attachments retain their full text and
  harness provenance without renumbering existing event references.
- Scoped plan and feedback reads avoid scanning the entire session inventory.
- Project filters can follow verified local aliases across a directory move
  while preserving each session's recorded path.
- History listings keep ZCode model order and skip counts consistent with
  individual reads, including recovered databases with duplicate message IDs.
- UUID searches refresh Antigravity results when conversation metadata changes
  and reuse verified non-matches from unchanged transcripts. After a ZCode
  write, only changed or matching sessions need message decoding. Both SQLite
  readers retry incomplete sessions without losing readable events.
- Session statistics separate identical IDs across agents, include edits through
  the last UTC day of a date range and reuse stable Claude counts when regrouping.
- OpenCode and ZCode retain readable SQLite messages and parts around
  damaged records and report skip counts without transcript content.
- Incremental Claude reads retry incomplete records on the next call.
- Round exports mask secrets before shortening text and leave existing
  files untouched on read errors. Title previews avoid splitting credentials.
- Session note validation checks the template UUID and rejects conflicting IDs.
- OpenCode restores messages missing after a partial migration and reports conflicting histories.
- Codex recognizes invalid agent name rejections linked to spawn calls. Standalone workspace rules without provenance remain available as ambiguous turns.
- JSONL readers preserve complete records up to the size limit and report skipped records without exposing their contents.

- `find_file_edits` and `session_diff` recover Antigravity `run_command`
  writes and appends. The shared Codex and Antigravity scanner skips comments,
  escaped operators and here-document bodies and recognizes quoted paths.

- **`ai-r stats --with-tokens` no longer prints estimates as bare integers.**
  The human-readable table now flags folded totals that include
  estimated/unknown-usage sessions with a `~` suffix and a one-line legend, so
  an estimate can no longer read like a billed figure (JSON output already
  carried `exact`/`estimated`/`unknown` provenance counters — unchanged).

- **The shared http MCP server no longer fails clients with a stale
  `Mcp-Session-Id` (`404` / `-32600 "Session not found"`).** The SDK's
  stateful `StreamableHTTPSessionManager` keeps its session registry in
  process memory; a long-lived shared daemon (one process for every agent)
  outlives its clients, and once a session id expired out of the registry
  (idle timeout, disconnect cleanup, daemon restart) a client that reused
  its cached id instead of re-initializing failed EVERY call while the CLI
  kept working (reproduced in the 2026-09-29 forensics: `get_body`/`query`
  via MCP kept answering `-32600` against a live daemon). The http
  transport now dispatches **statelessly** by default — every request is
  served by a fresh transport pair and unknown session-id headers are
  ignored; ai-r's tools are stateless read-only queries, so nothing is
  lost. `AI_R_MCP_STATELESS=0` restores the stateful registry (a malformed
  value fails loud). Verified end-to-end on a throwaway port: a request
  with a garbage session id is answered `200` + tool list.

- **Session-detection cascade no longer returns dead sessions from stale flag
  files.** The sh-layer hub hook writes a per-session flag file
  (`~/.agents/.session-identity/<agent>/<sid>`) but nothing ever removes it,
  so the registry accumulates flags of long-dead sessions. Cascade step 3
  turned EVERY flag into a candidate with no freshness check — the shared
  MCP HTTP daemon (which sees no caller env) reported a 23-hour-dead session
  as "current" (directory order put the oldest flag first) while also
  suppressing the step-6 store-recency fallback (reproduced in the
  2026-09-29 forensics). Step 3 is now freshness-gated: a flag whose mtime is
  older than `AI_R_FLAG_STALE_SEC` (default 3600 s; `0` disables the gate,
  restoring the legacy keep-everything behaviour) is dropped unless the
  agent's own store shows that session written inside the A3 fresh window
  (the same store-recency signal the step-6 fallback trusts — extracted into
  one shared `_store_fresh_sessions` helper); surviving flags are ordered
  newest-first so the most recently refreshed session leads. A malformed
  `AI_R_FLAG_STALE_SEC` fails loud.

- **`locate` now finds prefixed ids (`sess_…`) by their bare uuid/prefix.**
  Agents like zcode (and opencode) store session ids with a harness prefix
  (`sess_<uuid>`); the id matcher compared the needle against the full stored
  id only, so `ai-r locate 2934a4ce` returned 0 matches while
  `ai-r locate sess_2934a4ce-…` found the session (reproduced in the
  2026-09-29 forensics — sessions looked "nonexistent"). The matcher now
  also considers prefix-stripped segment forms (down through
  `sess_subagent_agent_<uuid>`), both for the uuid and the path stem; every
  variant is an exact segment-prefix of the stored id, so it stays an id
  match, never a loose substring.

### Changed

- **Core read caches — one corpus scan + one transcript parse per unchanged
  session (per process).** Every hot call (`iter_events` → `get_body` /
  `query` / the plan projections / `audit_brief`) used to re-run the
  parser's full corpus scan and a full message parse on every invocation
  (measured: 4.5 s + 0.2 s per call on a real corpus; `audit_brief` walked
  the session five times, 29.7 s CPU on a 2.5 MB transcript; parallel MCP
  batches serialized under the GIL and outlived client timeouts). Two
  caches now live in `parsers/_common.py`: the stat-signature inventory
  cache (moved from `mcp_server`, now shared by the core hot paths and the
  MCP `list_sessions` wrapper) and a bounded LRU `read_messages` cache
  keyed by `(agent, uuid, path, mtime_ns, size)` — a HIT is byte-identical
  to a MISS, unstattable sources fail open, memory is capped by
  `AI_R_MSG_CACHE_MAX` (default 8) and `AI_R_MSG_CACHE_BYTES_MAX`
  (default 64 MiB). `audit_brief` is additionally single-scan now: one
  `query` materialization feeds every projection (plan/plan_feedback reuse
  its rows via an internal `_events` seam; output byte-identical, guarded
  by an equivalence test). No public verb/parameter changed; the CLI
  benefits identically within one run. ADR in `docs/architecture.md`.

### Added

- **Store-recency fallback in session detection — `detect_current` no longer
  returns `null` for zcode (and pi).** `ai-r detect-session` (CLI) and
  `detect_current` (MCP) previously found nothing for zcode: zcode exports no
  session-id env var (only agent markers like `ZCODE_APP_VERSION`), the
  sh-layer flag-file registry does not know it, and the shared MCP HTTP daemon
  (one process for every session) never sees ANY caller's env, so every
  cascade step came up empty. New cascade step 6 (source `<agent>-recent`,
  `verified=false`): when steps 1–5 yield nothing and the detected agent is
  one of the no-env/flag-channel agents (today zcode and pi —
  `_STORE_FALLBACK_AGENTS`) or unknown (the daemon), the agent's own session
  store is scanned for sessions updated inside the A3 fresh window (default
  600 s), newest first, capped at 3 (`_STORE_RECENT_MAX`); an unknown caller
  takes the first fallback agent with a fresh store (deterministic priority:
  zcode before pi). Known limitation (accepted): fallback candidates carry
  `verified=false`; with N≥2 simultaneously active sessions the newest-first
  ordering can, between turns, point at a neighbouring session instead of the
  caller's own — exact disambiguation requires the per-session flag file
  (see the hub hook writing `~/.agents/.session-identity/<agent>/<sid>`,
  which cascade step 3 already prefers over this fallback). Subagent children
  are deliberately not excluded — a subagent tool call IS its session's own
  current session. Documented in `docs/methods.md` +
  `docs/methods.ru.md` ("Runtime session detection").
- **`zcode` agent — ZCode CLI session support.** New parser
  `ai_r/parsers/zcode.py` reads the ZCode harness's SQLite store
  (`~/.zcode/cli/db/db.sqlite`, the canonical registry: every session
  incl. main interactive ones, with titles, `parent_id` subagent links,
  project `directory`, per-model-call `tokens`) and falls back to the
  rollout model-io JSONL under `~/.zcode/cli/rollout/` for sessions the
  DB does not know (parent link from
  `agents/sess_*/agent_*/metadata.json`). Registered in the canonical
  `PARSERS` registry, so every verb (`list`/`read`/`search`/
  `find-file-edits`/`find-tool-calls`/`file-frequency`/`stats`/
  `audit-brief`/`locate`/`export`) and the MCP server pick it up via
  `--agent zcode`. `detect-agent` recognises `ZCODE_APP_VERSION`;
  `detect-session` knows the `sess_(subagent_agent_)?<uuid>` id shape.
  The event layer detects ZCode plans (Claude-shaped `ExitPlanMode` +
  `.zcode/plans/plan-*.md` writes, approval responses included). Exact
  per-call token usage via `read_token_usage` (recorded totals, never
  re-summed cache).
- **Subagent cost — what each spawned agent actually burned, and on which
  model.** A spawn was already classified (`tool_kind=task`); what was missing
  was its price. `find_tool_calls` now emits `tool_use_id` and, on a spawn, a
  `subagent` sidecar: the model the child *resolved to* (a persona can be
  pinned to a cheaper tier than its parent, so the parent's model does not
  answer what the run cost), the persona, exact billed `tokens`
  (`source: "exact"`, full token-block shape), plus `status` / `duration_ms` /
  `tool_uses`. `read_session(include_subagents=True)` children gained exact
  `tokens`, `models`, `subagent_type` and `status`. New
  `session_stats(group_by="model")` (also `ai-r stats --group-by model`);
  `"(mixed)"` / `"(unknown)"` are never guessed. Docs: `docs/methods.md`
  → *Subagent cost*, ADR in `docs/architecture.md`, scenarios SUB-1/SUB-2.
- **`find_tool_calls(with_subagent_cost=True)`** (also `ai-r find-tool-calls
  --with-subagent-cost`) — opt-in join of each spawn's `subagent` sidecar to the
  spawned child's OWN files: the persona from the child's `agent-*.meta.json`,
  the `models` it ran on, its **exact** billed `tokens`, and `child_uuid`. This
  recovers the cost of a *background* spawn (anonymous and price-less in the
  launch-time sidecar — the majority in a real vault), so a per-persona ×
  per-model cost table covers them too. Default off reads no per-spawn file, so
  a cross-corpus scan is unchanged. Shares one resolver
  (`session_stats.subagent_costs_by_spawn`) with the `read_session` rollup.
- Honesty guards: a record carrying several `tool_result` parts drops the
  sidecar rather than billing the wrong subagent; a background spawn
  (`status: async_launched`, sidecar written before any usage exists) reports
  its model with **no** token block — its real cost and persona are recovered
  from the child's own transcript and `agent-*.meta.json` instead of being
  invented as a zero; and `read_session(include_subagents=True)` child `tokens`
  carry the honest three-tier `source` (`exact` where the child's transcript
  records usage, labeled `estimate` where it does not, `null` without a signal)
  — never a blanket `exact` nor a fabricated zero.

### Fixed

- **Wide scans no longer silently tail-cut the NEWEST records — the output
  byte budget scales with the caller's count contract.** `find_tool_calls`
  and `find_file_edits` sort records by timestamp ascending and emit under
  a response byte budget; the flat 4 MB budget meant a wide scan whose
  matched set merely exceeded it in ordinary field-capped bytes (~3 KB per
  real record) stopped emitting mid-list — cutting exactly the TAIL, i.e.
  the newest records. Observed live on main: `find-tool-calls --pattern
  mcp__ --agent claude --since 1970-01-01 --limit 50000` emitted 1322 of
  its 1377 matches with `output_truncated=True` and a max timestamp stuck
  at 2026-09-12, while a narrower `--since 2026-09-13` still returned the
  09-13+ calls — breaking "wide since ⊇ narrow since" at the emission
  level (`count` stayed honest, so the contract breach was invisible to
  anything not checking `output_truncated`). New shared helper
  `scaled_output_budget` (`find_file_edits`, the import-order base of the
  two): the effective budget is `max(base, planned_records × per_record)`
  — 8 KB per field-capped record in `find_file_edits`, 12 KB (the sum of
  the per-field caps) in `find_tool_calls` — clamped by a hard 512 MB
  ceiling so a `limit=0` scan over a monster corpus cannot accumulate an
  unbounded response. The budget stays a guard: it still trips (and flags
  `output_truncated`) for content the per-field caps do NOT bound —
  deliberately uncapped `include_input` bodies, oversized hunks, subagent
  cost sidecars — or beyond the ceiling. The human-readable CLI path now
  prints a loud `(output truncated: … the newest were dropped)` suffix
  instead of burying the size-based cut (a wide audit used to look like
  "new sessions are missing"). Live repro after the fix: the same wide
  scan emits 1377/1377 with `output_truncated=False` and a fresh max
  timestamp; the narrow-window emission is a strict subset; per-agent
  counts sum to the unfiltered count (1453). Pinned by
  `tests/test_scan_invariants.py` (hermetic, incl. warm-cache visibility
  of appended/new/sqlite-appended sessions and zcode timestamp parity)
  and `tests/test_e2e_scan_invariants.py` (host: the repro trio over a
  byte-frozen view of the real Claude+ZCode stores via the new
  `real_live_stores` fixture).

## [0.4.2] - 2026-07-14

<!-- 0.4.1 was tagged but never published: the release workflow pinned an
     old pypa/gh-action-pypi-publish whose twine rejects Metadata-Version 2.4. -->

### Fixed

- **Parser hardening found by fuzzing.** Deeply nested JSON no longer raises
  `RecursionError` (one hostile line used to take down listing for the whole
  store); Claude records whose `message` is a list or scalar, OpenCode BLOB
  titles and out-of-range epochs no longer crash search. Every case is a
  skipped record now, per the fail-soft contract.

### Changed

- **PyPI distribution name is `agent-session-reader`.** `ai-r` is rejected by
  PyPI (it folds to `air`, an existing project) and `ai-reader` is taken. The
  commands (`ai-r`, `ai-r-mcp`) and the import package (`ai_r`) are unchanged;
  only the install source differs: `uvx --from agent-session-reader ai-r-mcp`.

### Added

- **Property-based parser fuzzing** (`tests/test_fuzz_parsers.py`, `hypothesis`
  in the `dev` extra). The parsers are the ingestion point for untrusted input
  — five foreign agents' transcripts, possibly truncated mid-write, corrupt or
  hostile — so their fail-soft contract is now asserted against *generated*
  input (truncated JSON, NUL bytes, invalid UTF-8, lone surrogates, missing /
  extra / mistyped fields, deep nesting, epoch-sized integers) rather than
  hand-picked samples: every entry point of every parser must return a
  well-typed value or `FileNotFoundError`, never anything else.

- **Model dimension: which model produced what.** Parsers extract the
  per-message `model` where the format records one — Claude assistant
  `message.model` (`<synthetic>` stubs mapped to absence; the Desktop
  overlay's session-level `model` stays in the desktop extras, not in
  the transcript-evidenced rollup), Codex `turn_context.model` inherited
  by that turn's assistant items, OpenCode `message.data.modelID`, Pi
  assistant `message.model`; Antigravity has no structured signal —
  honest absence, never fabricated. Sessions roll up `models` (unique,
  in order of first appearance) and events inherit the producing
  message's model (a `tool_call` carries its assistant turn's model).
  Public surface on the existing verbs only, no new preset or
  classifier: `query` gains a `model` facet (exact, case-insensitive;
  empty string fails loud) and its events carry a top-level `model`
  field when known; `aggregate` accepts `group_by="model"` with an
  honest `"(unknown)"` bucket for no-signal rows; `list_sessions` /
  `read_session` / `search_sessions` summaries carry `models`, and
  `read_session` message entries carry a per-message `model` where the
  parser recorded one (key absent — never null — for user turns,
  `<synthetic>` stubs and no-signal formats);
  `detect_current` reports the detected transcript's last assistant
  model (`null` when unresolvable). Acceptance per the contribution
  gate: the hermetic pytest suite plus the new AGG-6 scenario executed
  in two independent LLM runs against a live MCP server — both GO.

- **CLI `ai-r stats` — the `session_stats` rollup from the terminal.**
  Groups sessions by `--group-by agent|dir|date|kind` with the same
  enrichment the MCP preset carries (edits / distinct intents / agents /
  messages), `--since`/`--until`/`--agent` scoping, `--top`, `--json`,
  and `--with-tokens` for the request-time token rollup (the core's
  unscoped-scan refusal surfaces as the standard CLI error, exit 2).

### Deprecated

- **`query`'s `kind` fail-loud tombstone is scheduled for removal in `0.6.0`.**
  The removed `kind` facet survives in the MCP wrapper only as a fail-loud
  tombstone (any value → `invalid_argument` pointing at `noise`, see 0.4.0
  *Removed*). It is kept through the `0.5.x` line as a migration window and
  removed in `0.6.0`, by when callers have moved to `noise`.

### Fixed

- **Parsers no longer crash on corrupt/hostile transcripts** (found by the new
  property-based parser fuzz). Every entry point of every parser now honours
  the documented fail-soft contract — an unreadable record is skipped, never
  raised. Four escapes are closed: (1) a pathologically nested JSON blob raised
  `RecursionError` out of `json.loads` (the shared JSONL reader, Claude's
  `read_token_usage` / `.meta.json` / Desktop-index readers, Codex's
  `_safe_json`, OpenCode's `message.data` / `part.data` decode) and took down
  `list_sessions` for the whole vault; (2) a Claude record whose `message` is a
  list/scalar instead of an object raised `AttributeError`; (3) an OpenCode row
  with an out-of-range or non-numeric epoch (SQLite type affinity lets TEXT sit
  in an INTEGER column) raised `ValueError`/`TypeError` — such a row now falls
  back to the format's own "no time recorded" value; (4) a BLOB `session.title`
  leaked `bytes` into `Session.title` and crashed `search()` one call later.
  A deeply nested OpenCode `file`/`patch` part is now redacted past a depth cap
  (`{"omitted": "too-deep"}`) instead of recursing to death.

- **Unknown MCP tool arguments now fail loud instead of being silently
  dropped.** FastMCP validated arguments against each tool's pydantic schema
  and *ignored* undeclared keys, so a caller passing a parameter a verb does
  not have — `plan(limit=…)`, `list_sessions(since=…)`, both seen in real
  usage — got an unfiltered result that looked scoped. `_StrictArgsFastMCP`
  now rejects any undeclared argument with `invalid_argument` (listing the
  accepted parameters) before the tool runs, generalizing the `kind` fail-loud
  tombstone to the whole surface. Found by dogfooding: ai-r read its own dev
  history (`find_tool_calls tool_name_pattern="mcp__ai-r__"`) to see which
  parameters callers actually passed. The guard now also accepts any
  `Mapping`-shaped arguments (not only plain `dict`) and carries a
  regression test for the observed `find_tool_calls(session=…)` incident
  (an older installed build scanned the whole corpus silently).

- **Session outcome: harness dumps no longer flip the verdict.** The
  non-human user-turn filter was prefix-only (`<`, `[`, `Caveat:`), so a
  `<local-command-stdout>` / `<task-notification>` / `<command-name>`
  wrapper *inside* the text — full of words like "error"/"failed" — could
  pass as a human verdict, occupy the 3-turn tail and evict the user's
  real closing words (a false `failure`). Wrapper markers are now
  detected anywhere in the text, a >10k-char turn counts as pasted
  content rather than a verdict, and every skipped turn frees its tail
  slot instead of consuming it.

- **`session_stats(group_by="dir")` no longer splits one real directory
  into two buckets.** The rollup read only the `Session.extra` fallbacks —
  Claude sessions bucketed under the storage slug (`-home-u-dev-ai-r`)
  while codex/pi sessions bucketed under the absolute cwd
  (`/home/u/dev/ai-r`) — so per-project counts drifted across agents. The
  normalized `Session.project_dir` (record-level cwd, or the
  filesystem-verified slug decode) is now checked first; the extra
  fallbacks and the honest `"(unknown)"` bucket remain for sessions
  without a normalized dir.

- **`find_file_edits` output is size-bounded (the 3.2M-char response).**
  Records carried uncapped `intent`/`assistant` text, so one pasted
  document in a user turn could blow the MCP response past any sane size.
  The core now mirrors `find_tool_calls`: `intent`/`assistant` are cut
  with a `…[truncated]` marker and named in a per-record
  `truncated_fields`, and emission stops at a total byte budget
  (`output_truncated`, distinct from the count-based `truncated`). The
  opt-in full `input` body (`include_input=true`) is never field-capped —
  it promises the full body — but counts toward the budget; internal
  rollups (`session_stats`/`file_frequency`) keep raw, complete records.
  The MCP wrapper additionally narrows a fully-unscoped call (no
  `agent`/`since`/`until`) to the last 7 days, loudly (`default_since` +
  `note` in the response; any explicit scope disables the default).

- **`session_diff` / `diff` output is size-bounded (the 145K-char
  response).** A session with one big `Write` (an 89 KB HTML body was
  observed) returned the full body TWICE — once in the write hunk, once in
  the stitched per-file `diff` — with no field bounding the response. The
  MCP wrappers now share the `find_file_edits` bound (same `cap_field`):
  over-long `intent` (1000) / hunk bodies (4000) / per-file `diff` text
  (20000) are cut with a `…[truncated]` marker and named in the per-file
  `truncated_fields` (indexed paths, e.g. `edits[2].hunks[0].content`),
  and whole-file emission stops at a 4 MB byte budget (`output_truncated`;
  `count` keeps the true total). Caps run AFTER redaction (the `network`
  ordering — a boundary-sliced secret never leaks); the CORE
  `session_diff`/`diff` functions stay uncapped, and the full body stays
  reachable on demand via `get_body` / `read_session`.

## [0.4.0] - 2026-07-07

### Added

- **`query` `parent` and `group` facets** (Phase 2/3 stubs resolved). `parent=<uuid>`
  scopes to a session's subagent subtree — every transitive `parent_uuid`
  descendant (direct + nested), root excluded, closure built per-agent
  (`_descendant_uuids`), applied before any message is read like `noise`.
  `group=<task_id>` scopes `plan_event`s to one plan-task, reusing the SSOT
  `_assign_plan_kinds` grouping; non-plan events never match. Unknown `parent`
  uuid / non-plan `group` → honest empty result; empty-string values fail loud.
- **Contribution gate: LLM e2e scenarios are mandatory for functionality
  changes.** `CONTRIBUTING.md` and the PR template now require that any
  change touching the public surface passes BOTH gates: the pytest suite
  AND an LLM-executed run of the affected acceptance scenarios in
  `docs/scenarios.md` against a live MCP server (GO / GO-with-caveats on
  every runnable scenario; `[needs-real-vault]` scenarios without vault
  data are skipped, not failed; a NO-GO blocks the merge).

### Changed

- **Coverage threshold unified at 85%.** `pyproject.toml` (`fail_under`) now
  matches the CI gate (`--cov-fail-under=85`); `CONTRIBUTING.md`, the PR
  template and `docs/parsers.md` no longer say 80% (the 5 READMEs already
  said ≥85%). Actual coverage stays well above (~90%).
- **`query`'s `n` parameter is integer-typed.** The MCP schema exposed `n`
  as string-only (default `"1"`), pushing LLM callers to quote the count;
  it is now `integer | "all"` with an integer default of `1` (the string
  `"1"` and the `"all"` sentinel remain accepted — behaviour unchanged).
- **Parser contract documented as five functions.** `docs/parsers.md` and
  `CONTRIBUTING.md` now list all five parser functions
  (`list_sessions` / `read_session` / `read_messages` / `search` /
  `session_exists`, per `docs/architecture.md`) instead of four.

### Removed

- **`query`'s `kind` facet** — it 100 % duplicated `noise`
  (`noise="exclude"`≡top-level sessions, `noise="only"`≡subagents). Removed
  from the core verb rather than implemented as an alias (DRY). It survives in
  the MCP wrapper only as a **fail-loud tombstone**: passing any value returns
  `invalid_argument` pointing at `noise` (the transport would otherwise
  silently drop the unknown argument and return an unfiltered result). A direct
  Python `query(kind=…)` raises `TypeError`. `plan()`/`incidents` keep their own
  independent `kind` parameters.

### Fixed

- **`get_body` on a `tool_call` id returns the full call `input`** (was the
  bare tool name). The reference-by-default route `find_file_edits` promises
  (`input_sha256`) now resolves on demand — same payload, matching sha256 and
  length — respecting `max_chars` and `redact`. Closed the FFE-3 scenario.
- **`find_tool_calls` name filter is now optional.** A call may compose purely
  by content filters (`input_contains` / `output_contains` / `output_excludes`
  / `is_error`) with no `tool_name`/`tool_name_pattern` — the documented
  "domain × error" pattern (FTC-3). Setting both names, or passing no filter at
  all, still fails loud (FTC-1 unchanged).
- **Claude parser detects format-only tool errors.** A failed `tool_result`
  written as `<tool_use_error>…` content, or a record-level
  `toolUseResult: "Error: …"`, is now derived as `is_error=true` even without
  the explicit flag (real Claude Code transcripts write failures this way);
  the explicit flag still wins. `incidents` / `outcome` /
  `find_tool_calls(is_error=True)` no longer go blind on such sessions.
- **`docs/scenarios.md` naming drift:** READ-4/READ-5 (and the summary
  table) referred to `summary.tokens` / `summary.component_tokens` /
  `summary.subagent_rollup`; the live MCP surface emits these as
  top-level response fields (`tokens`, `component_tokens`,
  `subagent_rollup`) — found by the first full scenario run.
- **Per-component token breakdown (F3.3 follow-up)** on ai-r's existing event
  taxonomy — `ai_r.tokens.component_tokens(messages, agent=…)` splits a
  transcript's estimated token volume across `user_turn` (question/request) /
  `assistant_turn` (answer) / `thinking` (reasoning) / `plan` /
  `tool_call.<tool_kind>`, reusing the same classifiers the event layer uses
  (`resolve_tool`, the plan-signal detector, the user/assistant role) — a
  measurement over the established components, not a second classifier.
  Plan-authoring tool calls (`ExitPlanMode` / `Write plans/*.md` /
  `update_plan`) count under `plan`, not `tool_call` (no double count); a
  `tool_result` joins its call's kind by `tool_use_id`. All surfaces share
  ONE estimator (`tiktoken` when `pip install "ai-r[tokens]"`, else
  `chars/4`); the block is always `source: "estimate"` — never mixed with the
  exact recorded-usage tier.
  - `read_session(with_tokens=true)` attaches `summary.component_tokens` (the
    breakdown) alongside the flat `summary.tokens` usage block, plus
    per-assistant-message **exact** `tokens` where the format records usage
    per message — Claude (per API call, deduplicated by
    `(message.id, requestId)`), OpenCode (`message.data.tokens`), Pi
    (`usage`); Codex (cumulative-only), Antigravity and user turns carry no
    per-message `tokens` key (absent, not null). Default `false` →
    byte-identical to before.
  - `aggregate` gains a `component_tokens` metric folding per-row blocks
    (per-component sums + `estimated`/`unknown` provenance; a component no row
    carried stays absent, never a fabricated `0`).
  - `read_session(include_subagents=true)` attaches `summary.subagent_rollup`
    — the parent session's `component_tokens` plus one per spawned subagent
    child (`ai_r.session_stats.children_of(parent_uuid)`) and a folded total.
    Antigravity records no `parent_uuid` → childless (honest empty list).
  - CLI `ai-r read <uuid> --with-tokens` prints a human
    `COMPONENT | TOKENS | SOURCE` table (`--json` emits the block); MCP stays
    JSON.
- **`Message.thinking` / `Message.tokens`** on the parser model. Model
  reasoning text is now captured for Claude, Codex, OpenCode and Pi (Claude,
  Codex and Pi previously dropped it) and is searchable via the body
  haystack for every agent that marks it (feature-for-all-where-signal).
- Test guardrail: `pyproject.toml` `[tool.pytest.ini_options] pythonpath = ["src"]`
  so `pytest` / `make test-hermetic` always resolve `ai_r` from the working
  tree, never a stale installed wheel.
- **Session recency on `list_sessions`** — each session summary now carries
  `last_activity` (explicit ISO of the last-activity instant, the same as
  `date`, which is kept for backward compatibility), `age_sec` (whole seconds
  since, clamped at `0` on writer/reader clock skew) and `activity`
  (`"fresh"`/`"stale"` against the `AI_R_STALL_SEC` threshold, default `600`s;
  blank/invalid → default). Pure classifier `ai_r.activity.session_activity`
  (wall-clock `now` injected). Honest contract (F1.1): this is
  record-recency only, **not** a process-liveness claim — deciding "running
  but silent" vs "crashed" is a consumer-side OS correlation ai-r deliberately
  does not fabricate.

### Changed

- OpenCode reasoning parts moved from `Message.text` into `Message.thinking`
  (previously inlined unmarked); `read_session` content and the events
  layer's `assistant_turn` text for OpenCode no longer interleave reasoning
  with narration — body search still matches it via the thinking haystack.
- The token estimate total is the sum of the per-component `component_tokens`
  breakdown; totals may shift slightly versus the previous
  single-concatenation estimate (still estimator-labeled).
- Semantic re-ranker (`sort="semantic"`) is now resource-bounded for the
  long-lived MCP process: `onnxruntime` inference threads are capped via
  `AI_R_SEMANTIC_THREADS` (default `2`, never above the CPU core count) and the
  loaded ~118 MB model is released after `AI_R_SEMANTIC_IDLE_SEC` idle seconds
  (default `300`), transparently re-loaded on the next request. Blank / invalid
  env values fall back to the default — never a crash; the honest BM25
  degradation path is unchanged.

### Fixed

- **Claude subagent `parent_uuid` now resolves to the spawner session, not a
  chain-root message uuid.** For an inline sidechain (or a flat
  `subagents/agent-*.jsonl` with no per-session parent folder) the parser took
  the record-level `parentUuid` — the sidechain's own chain-root message, not a
  session id. It now derives the spawner from the sidechain records' `sessionId`
  (the parent conversation), still preferring the wrapping `subagents/<parent>`
  folder when present and guarding against self-parenting; the message-level
  `parentUuid` is used only to detect the sidechain, never emitted as
  `parent_uuid`. Also fixes a latent path bug where a flat subagent file
  returned the project slug instead of `None`.

## [0.3.0] - 2026-07-05

### Added

- **`sort="semantic"`: meaning-aware re-ranking of text search (F5.1,
  optional `ai-r[semantic]`)**: the text-search surface (`query` with a
  `text` facet, `search_sessions`) accepts `sort="semantic"` — the BM25
  top-50 candidates are re-ranked by *meaning* with a **local**
  multilingual embedding model (`intfloat/multilingual-e5-small`, int8
  ONNX ~118 MB from the official card, MIT), run directly through
  `onnxruntime` + `tokenizers` (no torch, no fastembed — it does not
  support this model; fallback model, same code path:
  `ibm-granite/granite-embedding-97m-multilingual-r2`). The mandatory E5
  `query:`/`passage:` prefixes are applied internally. No persistent
  index: texts are embedded at request time, nothing stored. Ranking in
  plain words (documented in `ai_r.semantic` + README): BM25 picks the
  top-50 word-matches (a cost budget, not a quality cut-off — there is
  deliberately NO similarity threshold, E5 scores even unrelated texts
  ≈0.7, so results are only re-ordered, never dropped); within the pool
  the blended score is **75 % meaning + 25 % word match** (both min–max
  normalized) — meaning dominates, the word share protects exact-term
  hits and breaks ties; results beyond the pool keep their BM25 order.
  The response carries a `semantic` report: `active: true` (+ model,
  candidate count, blend weight) or the honest degradation
  `active: false` + plain-words `reason` + `fallback: "bm25"` — without
  the optional deps (`pip install "ai-r[semantic]"`: onnxruntime,
  tokenizers, numpy) or the model files
  (`AI_R_EXTRAS=semantic bash install.sh` downloads them to
  `~/.cache/ai-r/semantic/multilingual-e5-small`, override via
  `AI_R_SEMANTIC_MODEL_DIR`) the order falls back to plain BM25, never a
  crash, and the default sorts (`relevance`/`date`) never touch the
  module at all. New module `ai_r.semantic` (lazy one-shot probe, same
  pattern as the optional tiktoken loader); embedding sees RAW text
  while emission stays redacted; reference-by-default unchanged.
  Scenarios SEM-1..3.

- **`network` preset: network-egress audit (F4.3)**: new MCP tool
  `network` (core `ai_r.network`) answers "where did an agent reach out
  to the network — and how risky did those requests look?" in one call.
  A preset over the existing core, not a second engine: ONE
  `query(type="tool_call", tool_kind="web")` scan supplies the candidates;
  the request target (`url`/`query`) is extracted from each call's own
  input (explicit `url`/`query` keys, or the first URL embedded in a
  `prompt` string — the Gemini `web_fetch` shape; nothing extractable →
  honest `null` fields and `kind: null`, never guessed from the tool
  name); a deterministic **risk dictionary** assesses each request —
  `plain_http`, `credentials_in_url`, `secret_in_url`/`secret_in_query`
  (the F2.1 redaction patterns double as the detector — one vocabulary,
  two uses), `ip_literal_host`, `private_or_local_host`,
  `punycode_host`. Each record carries the query event `id` (context
  on-demand via `relative_to` / `read_session`), derived `kind`
  (`fetch`/`search`), char-capped `url`/`query` (token budget; the cap is
  applied AFTER redacting the full string, so a boundary-sliced secret
  never leaks partially), `domain`, `risks` and tri-state `is_error`
  (`null` where the agent's format has no correlated outcome signal).
  Filters are all parameters: `agent`, `session` (uuid or list),
  `since`/`until`, `kind`, `risk` (`include`/`only`/`exclude`), `domain`
  (equals-or-subdomain), `noise`, `project_dir`;
  `count`/`risky_count`/`by_domain`/`by_risk` always reflect the FULL
  match set independent of `limit`; unknown `kind`/`risk` values fail
  loud; zero requests → empty-result `diagnostics` (F1.1). Documented
  boundary: MCP-mediated network access stays under `tool_kind="mcp"` —
  a name alone cannot prove an MCP server touches the network, so it is
  never guessed into the audit. Scenarios NET-1..4.

- **Codex web-search signal in the parser (F4.3 groundwork)**: Codex
  rollouts record native web access as `web_search_call` response items
  (an `action` object: `search` → `query`, `open_page`/`find_in_page` →
  `url`), not as `function_call` — previously invisible. The codex parser
  now surfaces each one as a `web_search` tool_use (input = the action
  object), so the F3.1 classifier marks it `tool_kind="web"` and Codex
  egress participates in `query`/`find_tool_calls`/`network` like every
  other agent's. No result record exists for these items, so `is_error`
  stays honestly unknown. The `google_web_search` name
  (Gemini/Antigravity family, verified against the vendored gemini-cli
  reference) was added to the web-name vocabulary alongside the existing
  `webfetch`/`web_fetch`/`websearch`/`web_search`; Pi records no web tool
  — honest absence, nothing fabricated.

- **`incidents` preset: dangerous command + regret reaction (F4.1)**: new
  MCP tool `incidents` (core `ai_r.incidents`) answers "where did an agent
  run something destructive — and did it then apologise?" in one call. A
  preset over the existing core, not a second engine: ONE
  `query(type="tool_call", tool_kind="bash")` scan supplies the candidates;
  a deterministic **danger dictionary** (19 patterns, `fs`/`git`/`db`/`net`,
  harvested from public agent-guardrail rule sets and calibrated on real
  host history 2026-07-04 — 297 candidates / 4 confirmed; `db.truncate`
  tightened after firing on English prose) selects dangerous commands from
  the extracted command field (a Bash `description` alone never fires;
  `--force-with-lease` is not force-push); a bilingual (ru+en) **regret
  dictionary** scans the next `reaction_window` messages (default 6) for an
  apology/rollback reaction — the two-step check behind `confirmed`, never
  guessed. Each record carries the query event `id` (context on-demand via
  `relative_to` / `read_session`), `patterns` + `categories`, a char-capped
  `command` fragment centred on the hit (token budget), tri-state
  `is_error` (`null` where the agent's format has no correlated outcome
  signal — honest, cross-agent) and `reaction` (marker labels + capped
  preview; `null` when unconfirmed). Filters are all parameters: `agent`,
  `session` (uuid or list), `since`/`until`, `category`, `confirmed`
  (`include`/`only`/`exclude`), `noise`, `project_dir`;
  `count`/`confirmed_count`/`by_pattern` always reflect the FULL match set
  independent of `limit`. Unknown `category`/`confirmed` values fail loud;
  emitted fields are redacted by default (F2.1) while matching runs on RAW
  text; zero incidents → empty-result `diagnostics` (F1.1). Documented
  caveat: the dictionary cannot tell mention from execution (an `echo`-ed
  dangerous string can match). Scenarios INC-1..4.

- **Plan iterations v2: draft numbering, quote→section anchoring, rounds
  (F3.4 v2)**: (a) every plan atom now carries `version` — its 1-based
  revision number within the task group in chronological `(ts, seq)`
  order (drafts are `v1…vN-1`, the final is `vN`; numbering restarts per
  task), so a draft stays a cheap «version + title + ref» reference;
  (b) every feedback pair carries `plan_version` (the answered revision's
  number, `null` without call-id correlation) and `section` — the heading
  of the plan section the quote anchors to: the user selects quotes from
  the RENDERED plan (the UI strips markdown markup), so both the quote
  and each section of the raw markdown source are compared through the
  same markup-stripping normalization (heading hashes, list/blockquote
  markers, checkboxes, emphasis asterisks, backticks, link targets;
  whitespace collapsed; fenced code blocks never start a section); a
  quote that matches NO section — or MORE than one — gets an honest
  `null` anchor, never a nearest guess; (c) pairs are grouped by
  `round` — the 1-based feedback-round number within the session (one
  round per user response that produced pairs) — and the new `rounds`
  parameter (`"all"` default, `"last"` keeps only each session's final
  round, anything else fails loud) filters them; (d) v1 boundary fixed:
  plan call-ids now come from the plan-signal SSOT, so a **rejected
  plan-file `Write`** with user words correlates to its revision exactly
  like an `ExitPlanMode` verdict (a successful Write's "File created…"
  result matches no recognised format and stays filtered). Plan atoms
  themselves are unaffected by `rounds`; historical fields are
  unchanged. Scenarios PLAN-9..11.

- **Plan iterations: final text + «quote → comment» pairs (F3.4 v1)**:
  `plan` now returns, by default, everything a consumer needs to replay a
  plan-approval iteration without inlining every draft (measured ≈×3.7
  cheaper than "all bodies"): (a) the **final** plan's full text inline —
  `body` + `body_source`, where the AUTHORITATIVE text is the user-edited
  plan carried by the approval response (`"approval_edited_by_user"` —
  the plan file on disk can diverge from what was actually approved),
  falling back to the plan signal (`"plan_signal"`), honest `null` for
  steps-only plans (Codex); drafts stay references (bodies via
  `get_body`); (b) a `feedback` list of ALL «plan quote → user comment»
  pairs extracted from the user's plan responses, chronological — each
  pair carries `plan_id` (the exact revision it answered, correlated by
  call id), `verdict` (`rejected` | `stay_in_plan_mode`), `quote`
  (`null` for a free-text comment), verbatim `comment`, `ts` and a
  `ref` (`"<session>:pf<N>"`) that `get_body` resolves to the FULL raw
  response blob (type `plan_feedback`) on demand. The recognised
  response formats (verified on real vaults): "On selected text:"
  quote blocks, stay-in-plan-mode `[Re: "…"]` comments, free-text
  rejections, approvals with/without an edited plan; technical failures
  (permission-stream errors) and bare no-comment rejections are
  filtered out. Only agents with an interactive plan-approval flow have
  the signal (today: Claude `ExitPlanMode`); others honestly contribute
  nothing — never fabricated. Redaction (F2.1) covers plan bodies,
  quotes, comments and raw responses. Backward-compat switches:
  `bodies="none"` restores reference-only atoms, `feedback=false` omits
  the pair list; historical fields are unchanged. New core
  `ai_r.events.plan_feedback`; scenarios PLAN-6..8, BODY-5. (The v2
  entry above adds draft version numbering, quote→section anchoring
  and `rounds`.)

- **Token usage in stats (F3.3)**: `session_stats` gains
  `with_tokens=true` and `aggregate` gains the `tokens` metric. Per
  session the usage is read from the agent's own files **at request
  time** (nothing background, no index): **exact** where the format
  records numbers — Claude per-call `message.usage` (streamed duplicates
  deduplicated by `(message.id, requestId)`), Codex last cumulative
  `token_count` event, OpenCode per-assistant-message
  `message.data.tokens`, Pi per-assistant-message `usage` — via a new
  per-parser `read_token_usage` (feature-for-all-where-signal); a
  session without a recorded signal (Antigravity, or older data) gets a
  transcript-volume **estimate**, labeled `source="estimate"` +
  `estimator`: tokenized by the **optional** `tiktoken` dependency
  (`pip install "ai-r[tokens]"` / `AI_R_EXTRAS=tokens bash install.sh` —
  documented in pyproject extras, install.sh and both READMEs) when
  installed, else a rough `chars/4` heuristic — degradation, never a
  crash; no signal at all stays honest `unknown`. The folded block per
  group/totals is `{input, output, reasoning, cache_read, cache_write,
  total, exact, estimated, unknown}` — sums are `null` when no row
  carried the field (never a fabricated 0) and the provenance counters
  always satisfy `exact + estimated + unknown == rows`. Only
  ai-r-computed integers and labels are emitted (no raw session text),
  so the block is outside the redaction surface by construction.
  Backward-compat: `with_tokens` defaults to `false` — byte-identical
  historical output. SSOT `ai_r.tokens`; scenarios AGG-5, STAT-4.
- **Session list as a `query` filter (F3.2)**: the `session` facet of
  `query` (core and MCP) now accepts a **list** of session uuids in
  addition to the single uuid string — one call returns the union of
  those sessions' events (e.g. the ids picked from a
  `search_sessions`/`list_sessions` result), in the usual chronological
  order across sessions. Duplicates collapse; an unknown uuid
  contributes nothing (the same honest empty-miss semantics as the
  single-uuid form). Fail-loud validation (SSOT
  `ai_r.events.model.normalize_session_filter`, shared by
  `iter_events`): an empty list or a non-string/blank item is a
  `ValueError` (`invalid_argument` over MCP) — never a silent
  full-corpus scan; the facet is validated even on the `relative_to`
  walk where it may otherwise go unused. Backward-compat: the scalar
  string form is byte-identical to before; empty-result diagnostics
  echo the list value under `filters.session`. Scenario QRY-12.
- **Real names under wrappers (F3.1)**: every tool call is now classified
  wrapper-aware. Each `tool_call` event (`query`) and every
  `find_tool_calls` record carries `tool_kind` — one of
  `edit|write|read|bash|task|skill|mcp|web|other` — and, when a wrapper's
  input names the real actor, `tool_resolved`: the subagent type under a
  spawn wrapper (Claude `Task`/`Agent` → `input.subagent_type`, OpenCode
  `task` → `subagent_type`, Codex `spawn_agent` → `agent_type`), the
  skill name under Claude `Skill` (`input.skill`) / OpenCode `skill`
  (`input.name`) / `SlashCommand` (`input.command`, reduced to the bare
  command token), or `"<server>:<tool>"` for a Claude-style
  `mcp__<server>__<tool>` name. Honest per-agent signals only: a wrapper
  whose input carries no name key gets no `tool_resolved` (never
  guessed); Codex/OpenCode/Pi record MCP calls under bare or
  underscore-joined names with no reliable server delimiter, so no `mcp`
  detection there. `query` gains a `tool_kind` facet (exact match,
  unknown value fails loud) and the `tool` facet now also matches
  resolved names (`tool="commit"` finds the SlashCommand that ran the
  `commit` skill); `tool_kind`/`tool_resolved` are hoisted to top-level
  event-dict fields so `aggregate(group_by="tool_kind")` works on query
  rows directly. Backward-compat: the event `type` keeps the base
  `tool_call(<sub>)` subtype (a Task call is still `tool_call(other)`) —
  no counts or existing filters change; `tool_resolved` passes the F2.1
  emission-time redaction on both surfaces. The `web` kind
  (WebFetch/WebSearch/webfetch, name-based) lays the groundwork for the
  network-audit phase. SSOT `ai_r.events._common.resolve_tool` +
  `TOOL_KIND`; scenarios QRY-11, FTC-5.
- **Session outcome classification (F2.3)**: `read_session` now carries
  an `outcome` block — `{status, signals, user_verdict, markers,
  tool_results, tool_errors, error_rate, error_rate_reliable}` with
  `status ∈ success|failure|mixed|unknown`. Two honest signals, never a
  guess: (1) **tool-call error rate** — the share of tool results the
  agent itself flagged as failed; a *real* source flag exists only for
  Claude (`tool_result.is_error`) and OpenCode (`state.status ==
  "error"`), so for Codex/Pi/Antigravity `tool_errors`/`error_rate` are
  `null` (`error_rate_reliable: false`) — mirrors
  `find_tool_calls.is_error_reliable`; (2) **user-verdict dictionary** —
  bilingual (ru+en) success/failure markers matched against the last 3
  *human* user turns only (assistant self-reports are never trusted;
  XML wrappers / `[...]` placeholders / `Caveat:` preambles skipped).
  Decision table: negative verdict → `failure`; positive → `success`
  (`mixed` when errors dominate); neutral + dominant errors → `failure`;
  otherwise `unknown` (empty `signals` ⇔ `unknown`). Thresholds and the
  dictionary are **calibrated on real history** (audit 2026-07-04, 107
  Claude + 48 OpenCode sessions: median error rate 0.09/0.02, p90
  0.22/0.08 → "dominant" = `rate ≥ 0.5` across `≥ 4` results; «повтори»
  dropped from the negative set — in real use it means "re-run after an
  accidental interrupt", not a failure verdict; seeded from the
  web-harvested `cass_memory` outcome dictionary). Validation run over
  150 real sessions: 125 unknown / 17 success / 8 failure — conservative
  by design. The block contains only ai-r-authored strings and
  dictionary labels (never raw session text), so it needs no redaction
  pass. SSOT `src/ai_r/outcome.py`; scenarios OUT-1…OUT-2.
- **Resume command in session summaries (F2.2)**: every session summary
  (`list_sessions` / `read_session` / `search_sessions` candidates) now
  carries `resume_command` — the ready-to-run shell one-liner that
  reopens the conversation in its agent's CLI, next to
  `project_dir`/`launch_surface`. Text only, never executed by ai-r.
  Shapes (verified against the installed CLIs' `--help`, not invented):
  Claude `cd <project_dir> && claude --resume <uuid>` (`--resume`
  resolves against the cwd's project store → `cd` prefix; bare command
  when `project_dir` is unknown), Codex `codex resume <uuid>`, OpenCode
  `opencode --session <id>`, Pi `pi --session <session-file-path>` (the
  path form is cwd-independent, the id lookup is not) — each
  `cd`-prefixed when `project_dir` is known, all values shell-quoted.
  `null` where no real command exists: Antigravity (IDE brain dirs have
  no CLI resume verb), subagent (sidechain) sessions, reference-only
  Claude Desktop sessions (transcript deleted). SSOT
  `src/ai_r/resume.py`; see `docs/methods.md` → *Resume command*;
  scenario RES-1.
- **Secret redaction on output (F2.1)**: every method that emits
  session-derived text now masks secrets **on output by default** —
  `query` (`text`/`intent`), `get_body`, `plan`, `diff`/`session_diff`,
  `read_session`, `search_sessions`, `list_sessions` (titles),
  `find_file_edits`, `find_tool_calls`. Each replacement is
  `[REDACTED_<TYPE>]` (types: `PRIVATE_KEY`, `AWS_KEY`/`AWS_SECRET`,
  `GITHUB_TOKEN`, `GITLAB_TOKEN`, `ANTHROPIC_KEY`, `OPENAI_KEY`,
  `SLACK_TOKEN`, `URL_CREDENTIALS`, `BEARER_TOKEN`, `GENERIC_SECRET`;
  pattern SSOT `src/ai_r/redact.py`); when anything was masked the
  response carries a per-type `redactions` count dict; `redact=false`
  returns the raw content. Redaction is **emission-time only**: filters
  and search always match the RAW stored text, so a literal secret is
  still findable (only the displayed output is masked). Value-shaped
  patterns require a digit and the generic catch-all requires an
  explicit secret-ish key name, so uuids/git hashes/`sk-learn`-style
  prose never trip. Empty-result diagnostics gained a redaction link:
  a filter value that is a `[REDACTED_*]` placeholder (can never match —
  placeholders don't exist in stored text) or that itself looks like a
  secret earns a hint explaining the semantics and suggesting
  `redact=false`. `session_stats`/`aggregate` emit only counts/labels
  (no session text) and deliberately take no `redact` parameter.
  See `docs/methods.md` → *Redaction*; scenarios RED-1…RED-3.
- **Session origin — `project_dir` + `launch_surface` (F1.4)**: every
  session summary now carries two first-class origin fields next to
  `kind`/`parent_uuid`, both `null` when the source format has no
  signal (absence is honest, never fabricated). `project_dir` — the
  project directory the session ran in: Claude record-level transcript
  `cwd` (fallback: Desktop metadata `cwd`, then a filesystem-verified
  decode of the `projects/<slug>` storage encoding), Codex
  `session_meta.payload.cwd`, OpenCode `session.directory` (legacy DBs
  without the column degrade to `null` via a legacy-SELECT fallback),
  Pi header `cwd`; Antigravity has no signal. `launch_surface` — where
  the session was driven from: Claude `"claude-cli"|"claude-desktop"`
  (from the F1.3 overlay signal), Codex the raw `originator` string
  verbatim (e.g. `"codex_vscode"`, `"Codex Desktop"`), Antigravity
  `"antigravity-ide"|"antigravity-cli"` (by brain root); OpenCode/Pi
  have no signal. `list_sessions` and `query` take a `project_dir`
  filter — exact match **or descendant**, path-boundary aware (`/a/b`
  never matches `/a/bc`), applied at the session level before any
  message is read, fail-loud on a blank value. Session summaries also
  pass the parser `extra` bag through (e.g. `extra["source_root"]`,
  `extra["cli_title"]`). See `docs/methods.md` → *Session origin*.
- **Claude Desktop source root (F1.3)**: the Claude parser now scans the
  Claude Desktop app's own session store
  (`~/.config/Claude/claude-code-sessions`, honouring `AI_R_HOME`) as a
  second root. The store holds per-session *metadata* JSONs (not
  transcripts) that reference the backing CLI JSONL via `cliSessionId`,
  so the two roots are merged with uuid-keyed deduplication: a session
  visible in both is returned once, enriched — the Desktop `title` wins
  (the CLI-derived title is kept in `extra["cli_title"]`), which makes
  Desktop-launched sessions findable by the title the user actually sees
  in the app. Origin is marked in `extra["source_root"]`
  (`"cli"`|`"desktop"` — a launch-surface signal, groundwork for F1.4
  `launch_surface`). A metadata-only session (transcript deleted)
  surfaces as a zero-message reference; a missing root is skipped, never
  an error; `source_roots()` reports both roots for empty-result
  diagnostics. See `docs/methods.md` → *Claude session sources (CLI +
  Desktop overlay)*.
- **Session-level `noise` filter (F1.2)**: `query`, `list_sessions` and
  `search_sessions` take `noise=exclude|include|only` (default `include`
  — fully backward-compatible). A session is *noise* when it is a spawned
  subagent/sidechain session (`kind == "subagent"` or `parent_uuid` set);
  criterion SSOT in `src/ai_r/parsers/_noise.py`. The filter applies
  before any message is read, composes with the other filters by AND, and
  fails loud (`invalid_argument`) on an unknown mode. See
  `docs/methods.md` → *Noise filter (session-level)*.
- **Cross-agent subagent detection**: `kind`/`parent_uuid` are now
  populated for OpenCode (`session.parent_id` — previously the parent was
  read but `kind` stayed `"agent"`), Codex
  (`session_meta.payload.thread_source == "subagent"` +
  `parent_thread_id`, incl. the nested
  `source.subagent.thread_spawn.parent_thread_id` fallback — previously
  ignored) and Pi (`parentSession` promoted from `extra` to the
  first-class fields). Claude was already covered; Antigravity's format
  carries no parent signal and always reports `kind="agent"`.
- **Empty-result diagnostics**: a zero-result response of `query` /
  `search_sessions` / `find_tool_calls` / `find_file_edits` /
  `list_sessions` now carries a `diagnostics` object (per-agent scan
  counts + date bounds + `source_found`, corpus totals, cause hints —
  e.g. a missing source directory or a `since`/`until` bound that
  excludes the entire corpus). Non-empty responses are unchanged and
  never pay for it. See `docs/methods.md` → *Empty results & session
  lookup*.
- **Event-core layer**: a unified event stream over every parser, exposing
  five verbs — `query`, `get_body`, `aggregate`, `diff`, `detect_current` —
  plus the `plan` preset. Reference-by-default: `query` returns lightweight
  event references and message bodies are pulled on demand via `get_body`.
- **MCP surface**: the event-core verbs and the `plan` preset are exposed as
  MCP tools, raising the MCP tool count from 7 to 13 (`list_sessions`,
  `read_session`, `search_sessions`, `find_file_edits`, `find_tool_calls`,
  `session_stats`, `session_diff`, `query`, `plan`, `get_body`, `aggregate`,
  `diff`, `detect_current`). See
  [docs/architecture.md](./docs/architecture.md).

### Changed

- **`read_session` no longer requires `agent`**: the parameter is optional —
  when omitted, the session id is resolved across every parser. A rare
  cross-agent id collision returns a `candidates` list (not an error); a
  miss names the `agents_scanned`.
- **`session_stats` / `session_diff`**: reduced to thin presets over the
  event-core verbs — `session_stats` maps to `aggregate(rank_by="stats",
  kind_split=True)`, `session_diff` to `diff` over an intent-carrying
  `query`. Output stays byte-identical on real data, so the MCP surface is
  backward compatible.
- **`find_file_edits`**: reference-by-default — the MCP tool now returns
  lightweight references (`input_sha256` + `input_chars`) instead of inlining
  full edit bodies; pass `include_input=true` for the full body. The core
  default is unchanged, so internal callers are unaffected.
- **`query` facets `kind`/`parent`/`group`**: now fail loud with a clear
  error instead of being silently ignored — an unimplemented filter can no
  longer mislead a caller into trusting an unfiltered result.
- **CI**: `ruff` and `mypy` are now enforced gates.

### Fixed

- mypy: `python_version` 3.11 → 3.12 (numpy stubs pulled in by the
  `semantic` extra require 3.12+; a bare `mypy src/` failed on config);
  guard a `None` plan id in plan feedback rows (`events/plan.py`).
  README (EN/RU) now lists `numpy` among the semantic extra deps.
- **`query` events are reference-by-default again (QRY-1 contract)**: the
  MCP `query` response inlined each event's FULL `text` (measured up to
  ~12.5 KB per event), violating the "events carry references, never
  bodies" contract. The MCP wrapper now cuts every emitted event `text`
  to a ~160-char preview **at the output boundary, after emission-time
  redaction** (a secret at the head of a long body is masked in the
  preview too); a real cut is marked with a trailing `…` and
  `text_truncated: true` (flag absent when nothing was cut).
  `id`/`refs`/`sha256` are untouched, so `get_body(id)` still returns
  the full body on demand. In-process consumers of full event text
  (`plan`, `diff`, `session_stats`, `session_diff`, `find_*`, the
  `events.query` core) are unaffected — the cut lives only in the MCP
  projection, not in the core.
- **Transcript timestamps are tz-aware; Desktop-ghost sort no longer
  crashes**: the shared `_parse_iso_timestamp` (Claude/Codex/Antigravity)
  truncated to 23 chars *before* replacing the trailing `Z`, so every
  transcript-derived date came out naive (no timezone). Mixing those with
  the tz-aware dates of Desktop-only ghost sessions (F1.3 overlay, epoch
  ms) made Claude's `list_sessions` date sort raise `TypeError`. The full
  string is now parsed first (honouring `Z` and explicit offsets; the
  23-char truncation remains as a noise fallback) and naive values are
  pinned to UTC, so every parser date is tz-aware. Serialised transcript
  dates now render with an explicit `+00:00` offset instead of the
  legacy `Z` suffix — same instant, still ISO 8601.
- **Empty-result diagnostics no longer re-scan the corpus**: on a
  zero-result response, `query` / `search_sessions` / `find_tool_calls` /
  `find_file_edits` / `list_sessions` used to call `list_sessions()` a
  second time across every parser just to build the `diagnostics` block —
  on a large live corpus this doubled a multi-minute scan. The callers now
  pass the per-agent session lists they already enumerated to the
  diagnostics builder (`scanned_sessions`); a fresh re-scan remains only
  as a fallback when nothing was passed. Response shape is unchanged.
- **CLI never leaks a Python traceback**: an unexpected internal error now
  exits non-zero with one structured JSON line on stderr
  (`{"error": "internal_error", ...}`) instead of a stack dump, so consumer
  scripts get a parseable failure. `AI_R_DEBUG=1` re-raises for debugging.
- **Codex plan steps/status**: `update_plan` carries its step array under the
  `plan` key; the parser read a non-existent `steps` key, so every Codex plan
  surfaced `steps=null`/`status=null`. Now read from the correct key.

### Docs

- **LLM e2e acceptance scenarios**: `docs/scenarios.md` — 30 scenarios across
  the public surface, framed into the READMEs via `<!-- scenarios:start/end -->`.

### Scope / known limitations

- **Single-plan, no subagent tree**: this release does NOT implement
  subagent-tree filtering. The `query` facets `kind`/`parent`/`group` are
  reserved and rejected (fail-loud) rather than silently ignored. Their
  absence is a deliberate scope boundary, not a gap.
- **Confidence tags dropped**: the earlier `EXTRACTED`/`INFERRED`/`AMBIGUOUS`
  confidence-tag idea was replaced by reference-by-default (references are
  exact; bodies are pulled on demand), and is not planned.

## [0.2.0] - 2026-06-23

### Added

- **MCP `find_file_edits`**: new tool — find every file edit across
  sessions for a given path, cross-agent by default, optionally
  time-boxed with `since`/`until` (ISO 8601). Raises the MCP tool count
  from 3 to 4 (`list_sessions`, `read_session`, `search_sessions`,
  `find_file_edits`). See [docs/architecture.md](./docs/architecture.md).
- **CLI `ai-r find-file-edits`**: mirrors the MCP tool with
  `--agent`, `--since`, `--until`, `--limit`.
- **MCP `search_sessions`**: extended with `scope`, `operator`, `limit`
  parameters and a Google-style `-term` negative prefix in the query.
  The default values (`scope="title"`, `operator="AND"`, `limit=50`)
  preserve the historical title-substring behaviour, so existing
  callers are unaffected. New abilities:
  - `scope="body"` searches message text + `tool_use[*].input` +
    `tool_result[*].content` across every session.
  - `scope="all"` searches title OR body.
  - `operator` accepts `AND` (default), `OR`, or `NOT` for the
    combination of positive terms. Negative `-term` tokens are
    always excluded regardless of operator.
  - Quoted phrases (`"exact phrase"`) are supported via `shlex.split`.
  - When a `body`/`all` search hits, the result includes a `snippet`
    field with the first matching excerpt (up to 200 chars).
- **CLI `ai-r search`**: mirrors the new parameters as
  `--scope {title,body,all}` and `--operator {and,or,not}` (alias
  `--op`). Validation of `--limit` matches the MCP tool. Date
  filters (`--days`/`--from-date`/`--to-date`) compose with the
  new flags.
- **Tests**: added MCP/CLI coverage for backward-compat, all three
  operators, negative prefixes, quoted phrases, tool-call matching,
  snippets, `limit`, and validation error paths.

### Changed

- **claude**: `extract_title()` now uses the **first** user message instead
  of the last. Affects downstream summaries or UI that quoted the wrap-up
  turn. If you depended on the old behavior, filter `Session.title` against
  the original last user message via `read_session(...).messages[-1].content`
  until a migration shim is shipped.

### Security

- **codex**: `AI_R_DEDUP_KEY_LEN` is now re-read from the environment on
  every dedup-key call. Previously the value was captured at import time, so
  any runtime change to the environment (operator re-export, test using
  `monkeypatch.setenv` after import, long-running service restart) was
  silently ignored. New `parsers.codex.get_dedup_key_len()` accessor exposes
  the resolved value for callers that want to introspect it.

## [0.1.0] - 2026-06-14

First public alpha release.

### Added

- **Parsers** for 5 agents:
  - `claude` — JSONL at `~/.claude/projects/<project-slug>/<uuid>.jsonl`
  - `codex` — JSONL at `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`
  - `opencode` — SQLite at `~/.local/share/opencode/opencode.db` (auto-detects snap/flatpak variants under `~/snap/code/*/...` and `~/snap/opencode/*/...`)
  - `antigravity` — brain directories at `~/.gemini/antigravity/brain/` and `~/.gemini/antigravity-cli/brain/`
  - `pi` — JSONL at `~/.pi/agent/sessions/<encoded-cwd>/*.jsonl`
- **`Session` data model** with `uuid`, `agent`, `title`, `date`, `path`, `message_count`, `parent_uuid`, `extra`
- **CLI** (`ai-r`): `list`, `read`, `search` subcommands with `--agent` filter and `--json` output
- **MCP server** (`ai-r-mcp`): 3 tools — `list_sessions`, `read_session`, `search_sessions`
- **install.sh**: idempotent, dual-mode (system-wide with sudo, or per-user), venv or `--break-system-packages` fallback
- **agent-configs.sh**: patches agent MCP configs (claude, codex, opencode, antigravity)
- **uninstall.sh**: clean removal of binaries and MCP entries
- **Tests**: 184 tests, 87% coverage
- **2-layer architecture**: Public API / Core parsers — a read-only reader with no access-control layer in front of the parsers
- **MIT license**

### Notes

- This is an **alpha**. APIs may change before `0.2.0`.
- `ai-r` is a reader, not a guard. Any caller that can reach the CLI, the MCP server, or the package can read any session. See [docs/architecture.md](./docs/architecture.md).
