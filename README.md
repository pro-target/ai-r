<!-- mcp-name: io.github.pro-target/ai-r -->
# ai-r

[![CI](https://github.com/pro-target/ai-r/workflows/CI/badge.svg)](https://github.com/pro-target/ai-r/actions)
[![coverage](https://img.shields.io/badge/coverage-90%25-brightgreen.svg)](https://github.com/pro-target/ai-r/actions)
[![tests](https://img.shields.io/badge/tests-1895+-brightgreen.svg)](https://github.com/pro-target/ai-r/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

[English](README.md) | [Русский](README.ru.md) | [中文](README.zh-CN.md) | [日本語](README.ja.md) | [Español](README.es.md)

**An agent reported "done." There's nothing to check it against.**

`ai-r` reads the session history of any of the six coding agents and lets a
fresh agent check what `git` can't tell you.

- Did the agent keep its word? Did it run any risky commands, and how did
  it respond? What did it actually change, and what did it cost?
- Who made each edit, under which plan, and with what intent?

> Before adding ZCode, we examined 1600+ sessions from five agents across
> 20+ projects and found 312 potentially risky commands (`rm -rf`, `curl|sh`,
> `git push --force`). In two cases, the following messages included signs of
> regret or an apology. To verify a rollback, check what the agent did next.

`git` shows **what** made it into the code; `ai-r` shows whether you can trust
**how** the agent got there. Read-only: no LLM calls, no network.

## Quick example — an agent asks about history

The primary mode is **MCP**: an agent (Claude, Codex, …) calls `ai-r` directly
and asks about history in plain language. For example — pull the plan the
previous agent settled on, drafts discarded:

```
Show me the plan from the last session — final only, no intermediate revisions.
→ plan(session=…, kind="final")  →  get_body(id, shallow=true)

  plan:            "Migrate auth to JWT: 1) extract the check…"
  dropped_drafts:  2   ← two drafts the agent threw away along the way
  session:         a3f… (claude)
```

Fast edit attribution — one terminal command, across every agent at once:

```bash
ai-r find-file-edits auth.py --since 2026-06-01
```
```
2026-06-03  codex   auth.py  "add a refresh token"                 edit
2026-06-07  claude  auth.py  "extract the check into middleware"   edit
```

## What hurts

- "Done, I did X per plan Y" — with nothing to check it against: the agent keeps
  the plan in one shape, the edits in another.
- You switched agents mid-task and lost the thread. There's nowhere to ask "what
  did the *other* agent already try?"
- An edit shows up in a file — and it's unclear **which** agent made it, and on
  what request.

One cause: every agent writes its history **its own way** — Claude and Codex in
JSONL, OpenCode in SQLite, ZCode in SQLite and rollout JSONL, Antigravity
in "brain" directories and SQLite, and Pi in per-project JSONL. Each of the
six agents uses its own format and directory layout.

## The promise

`ai-r` folds all six into **one read-only interface**. Point any agent — or a
script, or yourself — at any session, no matter which tool recorded it. One
query shape per agent; format differences are normalized inside the parsers.

It works with **a single agent** too. You can audit your own Claude or
Codex history today and keep access to it if you switch tools later.

### As a source for RAG

In an "LLM + external data source" setup (RAG), `ai-r` is the **source** — more
precisely, a retrieval layer over agent sessions. For a query it returns not a
slice of log but parsed entities: the plan, the intent, the authorship of an
edit — with a reference to the body the agent can pull if it needs it.

It **doesn't replace** your RAG over code and docs; it adds a source the others
can't reach. The usual sources you retrieve from: documentation, commit history,
Stack Overflow, internal wikis, code bases, bug reports. Agent sessions aren't on
that list — even though only there is it recorded **why** an edit happened at
all.

Retrieval is BM25 (ranked keyword search), with optional semantic re-ranking. No
vector database, no second LLM: all local, results reproducible. BM25 here isn't
a shortcut — GitHub lists it alongside vector retrievers: ["Common retrievers
include sparse methods like BM25 and dense vector retrievers using neural
networks."](https://github.com/resources/articles/software-development-with-retrieval-augmentation-generation-rag)

## Key features

Each item is a trust question from the first screen and the verb that answers it:

- **What did the user actually write?** In one Codex session, 18 messages
  had the user role. `dossier` classified eight as human and nine as
  system-generated. The origin of one message was unclear.
  [How to check the result](./docs/examples/showcase-gallery.md#18-which-messages-did-a-human-write--queryorigin-and-dossier).
- **Did it keep its word — plan vs. reality.** Pulls the final plan (separate
  from the discarded `dropped_drafts`) and checks it against what actually made
  it into the edits — catching "did X per plan Y" where Y is no longer that
  plan. (`plan`, `session_diff`)
- **How did the agent respond to a risky command?** `incidents` flags
  potentially dangerous calls and looks for signs of regret or an apology
  in the following messages. Use `query` with `tool_kind=bash` to inspect
  subsequent commands.
- **What it actually changed, and by whose hand.** Any edit or call → the agent
  that made it, plus the request that triggered it; including edits made through
  the shell (`> file` under codex) that a plain diff misses.
  (`find-file-edits`, `find-tool-calls`)
- **What it cost.** Tokens and cost per session — exact where the format
  recorded the usage, an honest estimate where it didn't, never invented.
  (`session_stats with_tokens`, `aggregate group_by=model`)
- **Why it went that way.** The intent behind an edit (the request *before* it),
  under which plan, on which model — "why", not just "what". (`query with_intent`)
- **Small answer, body on demand.** A record carries a reference to the content
  (hash + length); the full text comes as a separate request. A reader, not a
  guard: read-only, it runs nothing and writes nothing to an agent's history.

## How ai-r knows

Deterministically, with no second LLM guessing — and honest about the edges:

- **dangerous command** — a pattern over the call string (`rm -rf`, `curl|sh`,
  `git push --force`, …). Anything obfuscated (`exec(input())`) the pattern
  won't catch — that's a declared boundary, not a silent miss.
- **reaction to a command** — `confirmed: true` means a Russian or English
  pattern for regret or an apology matched a subsequent message. The match
  alone does not establish that the agent reversed the change.
- **lied about the plan** — `ai-r` doesn't decide for you. It lays the plan
  entity next to the session's reconstructed edits (`session_diff`) — the
  mismatch is visible to you or a reviewing agent. That's evidence assembly, not
  a semantic verdict.

Zero LLM calls, read-only — the numbers are reproducible and "confirmed" is
never guessed.

## What you use it for

- **Audit sessions with a fresh pair of eyes.** A new agent with an empty
  context coldly checks past sessions on three axes: were promises and
  requirements met; are the decisions sound and well-judged; how deeply was the
  question explored — what the agent missed. This catches agents that finished
  the task **but misled on the planning** — something a live chat hides, and that
  steers you into wrong decisions.
- **Continue past a spent context — without losing detail.** `/compact` erases
  the specifics. Instead, open a fresh session: it reads the previous session's
  **logs** and continues from its conclusions, without re-burning context on
  what's already been worked out. The original session stays intact — for audit
  and search. The new session can run in **any** agent: the history reconciles
  regardless of the tool.
- **Feeds your memory system.** Keeping memory and summaries à la Karpathy, or
  your own method? `ai-r` gives you, for AI chats, what you already do with
  message history — parsed entities to build a lasting memory of the details
  that matter.
- **Recall what you did and why.** Why was this file edited? Why was this rule
  added? Find the session where the file changed and read the request *before*
  the edit.

## How it differs from session-search tools

A handful of cross-agent tools now read more than one agent's history
(`jazzyalex/agent-sessions`, `Dicklesworthstone/coding_agent_session_search`,
`hacktivist123/agent-session-resume`). Almost all are about **search and
timeline**: find a *session*, scroll the history.

`ai-r` goes deeper: it extracts the **plan, intent, and authorship as ready-made
entities** you build memory on. Search finds text — `ai-r` answers **why**.
Technically a search tool could also dig a plan out of a session's text, but it
doesn't hand it back parsed into a single, normalized shape — with `ai-r` that's
the primary surface.

| Capability | Single-agent viewers | Cross-agent search tools | `ai-r` |
|---|---|---|---|
| Reads >1 agent's logs | No | Yes | Yes — Claude, Codex, OpenCode, Antigravity, Pi, ZCode |
| Programmatic surface | Mostly GUI/TUI | Mostly TUI/CLI/app | **MCP + CLI + Python SDK** |
| Attribution (edit/command → agent + intent) | — | Partial | Yes — `find-file-edits` / `find-tool-calls` |
| Audit replay (reconstruct a session's changes, no git) | — | Rarely | Yes — `session_diff` |
| Plan extraction (final vs draft, normalized) | — | — | Yes — `plan` |
| Scope | Viewer | Search / resume / memory | **Read-only extraction core** |

*Competitor columns reflect their public docs as of 2026-07; where a capability
is unclear we under-state rather than over-claim.*

We deliberately **don't** compete on agent breadth, speed, or TUI richness.
`ai-r`'s wedge is extracting the "why" and structured entities for machine
consumption.

## Proven in practice

`ai-r` already reads its own development history — across all six agents. Real
tools run on it (they live separately, on top of its read-only API):

- **auditor** — a fresh agent coldly checks what the previous one actually did
  and decided. This caught agents that quietly fibbed about the plan.
- **summarizer** (`export rounds`) — renders a session into a ready handoff doc.
- **ai-local-reader** — a read-only skill: audits past sessions from disk across
  all agents.

These tools are workflow-side, outside this repo. `ai-r` itself only reads and
returns data.

## Supported agents

| Agent | Storage | Parser |
|---|---|---|
| Claude Code | `~/.claude/projects/` | JSONL |
| Codex | `~/.codex/sessions/` | JSONL |
| OpenCode | `~/.local/share/opencode/opencode.db` | SQLite (snap/flatpak auto-detect) |
| Antigravity | `~/.gemini/antigravity*/brain/` + `conversations/*.db` | JSONL + SQLite/protobuf (read-only) |
| Pi | `~/.pi/agent/sessions/<encoded-cwd>/*.jsonl` | JSONL |
| ZCode | `~/.zcode/cli/db/db.sqlite` + `rollout/` | SQLite (read-only) + rollout JSONL |

Not your agent? Adding a seventh is **one parser module**; the read-only pattern
ports to any tool in minutes. See [CONTRIBUTING.md](./CONTRIBUTING.md).

## Surfaces

`ai-r` gives the same reading power three ways:

- **MCP server** (`ai-r-mcp`) — 21 tools over JSON-RPC, so any MCP agent
  calls it directly (recommended). Default is **stdio**; optionally a **shared
  http server** (one warm process for all agents instead of a per-agent stdio
  swarm), see the `http` extra under Quick start. Registration — see
  [docs/mcp-registration.md](./docs/mcp-registration.md).
- **CLI** (`ai-r`) — subcommands for scripts and manual use
  (`list` / `read` / `get-body` / `search` / `find-file-edits` /
  `find-tool-calls` / `file-frequency` / `stats` / `query` / `plan` /
  `incidents` / `network` / `quotes` / `audit-brief` / `dossier` / `usage` /
  `struggle` / `locate` / `detect-agent` / `detect-session` / `proof` /
  `export rounds`). See [search operators](./docs/search-operators.md).
- **Python SDK** (`from ai_r.parsers import ...`) — parsers, typed
  `Session`/message models, and the event verbs, to build your own tools.

### Method vocabulary

The full dictionary of public verbs and presets (signatures, parameters, behaviour) lives in its own file: [`docs/methods.md`](./docs/methods.md).

### Event core

The verbs above are new: one **event core** replaces a pile of one-off tools.
Each parser reads one agent's logs and emits typed models, normalized into a
single agent-neutral stream — `user_turn` / `assistant_turn` / `tool_call(...)`
/ `plan_event`. A small set of verbs filters, aggregates, and diffs that stream;
agent differences (`ExitPlanMode` vs `update_plan` vs `implementation_plan.md`)
stay hidden inside the parsers — the caller sees one shape.

An honest boundary: this is **extraction of entities only** — turns, tool calls,
plans, intents, reactions. It is **not** a graph and **not** a memory store.
What you do next (knowledge graph, Obsidian, persistent memory) is on your side,
outside this repo. For the full layering and the MCP tool list, see
[docs/architecture.md](./docs/architecture.md).

## Quick start

**Try it without installing** — if you have [uv](https://docs.astral.sh/uv/):

```bash
uvx --from agent-session-reader ai-r list          # CLI: list sessions
uvx --from agent-session-reader ai-r-mcp           # MCP server (stdio)
```

Nothing lands on your system: `uvx` downloads the package into a temporary cache
and runs it. Good for looking at your sessions right now, or for wiring
`ai-r-mcp` into an agent's MCP config by hand.

**Full install (1 command)** — also patches your configs:

Requirements: Python 3.11+ with `venv` or `pip`, and `jq` (used to auto-patch
the Claude and Antigravity MCP configs — the others don't need `jq`).

```bash
git clone https://github.com/pro-target/ai-r.git ~/dev/ai-r
cd ~/dev/ai-r && bash install.sh
```

The installer creates a venv, installs the runtime package, patches MCP configs
for **Claude**, **Codex**, **OpenCode**, **Antigravity** (where the configs
exist), installs the **Pi** CLI skill, and runs smoke tests. The installer
leaves **ZCode** MCP settings unchanged. The parser discovers its sessions
under `~/.zcode/cli/` automatically. To skip MCP configuration while still
installing the CLI and Pi skill, pass `--no-mcp`, set `AI_R_SKIP_MCP=1`, or
create `~/.config/ai-r/no-mcp`. With `uvx`, configure MCP manually.

Optional extra — `tokens`: `AI_R_EXTRAS=tokens bash install.sh` (or
`pip install "ai-r[tokens]"`) adds [tiktoken](https://github.com/openai/tiktoken)
for better token **estimates** on sessions whose format stores no exact usage
numbers. Fully optional: without it exact numbers still come straight from the
session files where recorded, and the fallback estimate degrades to a rough
chars/4 heuristic, honestly labeled `estimate` — never a crash.

Optional extra — `semantic`: `AI_R_EXTRAS=semantic bash install.sh` (or
`pip install "ai-r[semantic]"` + a one-time model download the installer does
for you) enables `sort="semantic"` on text search (`query`, `search_sessions`) —
the BM25 top-50 candidates are re-ranked by **meaning**.

- **Model.** A local multilingual embedding model,
  [intfloat/multilingual-e5-small](https://huggingface.co/intfloat/multilingual-e5-small)
  (int8 ONNX, ~118 MB, MIT), run directly via
  [onnxruntime](https://onnxruntime.ai) + [tokenizers](https://github.com/huggingface/tokenizers) + [numpy](https://numpy.org),
  no torch, no persistent index. Chosen for strong cross-lingual retrieval
  (a Russian query finds an English session and vice versa) at a small size.
- **How the score works.** BM25 picks the 50 best word-matches (a cost budget,
  not a quality cut-off — there is deliberately *no* similarity threshold,
  because this model family scores even unrelated texts ≈0.7). Within that pool
  the final score is **75 % meaning + 25 % word match** — meaning dominates,
  while the word share keeps exact-term hits from being drowned and breaks ties.
- **Fail-soft.** Without the packages or model files, `sort="semantic"` honestly
  falls back to the BM25 order and the response says why
  (`semantic: {active: false, reason, fallback: "bm25"}`) — never a crash.

Two knobs keep the model well-behaved inside a long-lived MCP process (both
env-tunable, both degrading to the default on blank/invalid input — never a
crash): `AI_R_SEMANTIC_THREADS` caps how many CPU threads onnxruntime may use
per inference (default `2`, never more than the machine's core count — so it
does not grab every core and fight the server for CPU), and
`AI_R_SEMANTIC_IDLE_SEC` frees the loaded model's ~118 MB of RAM after that
many idle seconds (default `300`); the next request transparently re-loads it.

Optional extra — `http`: `AI_R_EXTRAS=http bash install.sh` (or
`pip install "ai-r[http]"`) adds [uvicorn](https://www.uvicorn.org) and enables
a **shared streamable-http transport** (requires `mcp>=2`).

- **Why.** By default every agent spawns its own `ai-r-mcp` over stdio — under
  multi-agent fan-out that is N processes, each with a cold cache, re-scanning
  the corpus (the measured cause of RAM exhaustion). With
  `AI_R_MCP_TRANSPORT=http` a single **warm server** on localhost (default
  `127.0.0.1:8756`) is shared by every agent instead of a swarm; the systemd
  units in `packaging/systemd/` add socket-activation with idle self-exit.
- **Security (fail-closed).** The bind is loopback-only. Browser-based attacks
  (DNS rebinding) are cut off by the SDK's Origin/Host allowlist (always on for
  loopback). Remote access requires `AI_R_MCP_ALLOW_REMOTE=1` **and** an
  `AI_R_HTTP_TOKEN` — without the token it refuses to start (transcripts carry
  secrets). On loopback the token is optional (protection against another local
  user on a shared box); the client sends an `Authorization: Bearer <token>`
  header.
- **Knobs (env):**
  - `AI_R_MCP_PORT` — port (default `8756`).
  - `AI_R_MCP_IDLE_SEC` — idle self-exit threshold.
  - `AI_R_MCP_HOST` / `AI_R_MCP_ALLOW_REMOTE` — bind host / allow non-loopback.
  - `AI_R_HTTP_TOKEN` — bearer token (required for a remote bind).
  - `AI_R_MCP_STATELESS` — stateless request dispatch (default `1`): the
    long-lived shared server outlives its clients, so a request with a
    stale `Mcp-Session-Id` is served instead of being rejected with
    `404 "Session not found"`; `0` restores the stateful registry.
  - `AI_R_HAYSTACK_CACHE_MAX` — search cache ceiling by entry count.
  - `AI_R_HAYSTACK_CACHE_CHARS_MAX` — by total size (an RSS safeguard for a
    long-lived server).
  - `AI_R_MSG_CACHE_MAX` / `AI_R_MSG_CACHE_BYTES_MAX` — the core read cache
    (one corpus scan + one transcript parse per unchanged session, shared by
    `query` / `get_body` / `audit_brief` / the plan projections): ceiling by
    entry count (default `8`) and by summed source bytes (default 64 MiB).

**Heavy sessions (over ~1 MB): prefer the CLI, or single MCP calls.** A
multi-megabyte transcript is full-parse work; a cold MCP call on one — worse,
a parallel batch of them — can outlast the client's request timeout. For
those sessions use the CLI (`ai-r audit-brief <uuid>`, `ai-r read <uuid>`)
or sequential single MCP calls; the read caches make warm repeats cheap, but
the first touch of an unchanged session still costs one honest scan.

Both extras are fully optional: without them stdio mode and the BM25 order work
as before.

## Boundaries: a reader, not a guard

- **Read-only.** It never runs an agent's code and never writes to its history —
  it reads and returns.
- **No graph, no memory.** It extracts entities (turns, calls, plans, intents).
  Building a knowledge graph or memory out of them is your job, not its.
- **Not an access-control layer — except the http transport.** Anyone who can
  reach the CLI, MCP over stdio, or the package reads any session: it's the same
  local user, so an authorization check in front of the parsers would guard
  nothing. The exception is the shared http transport: it's reachable over a
  socket, so it carries an Origin allowlist and an optional bearer token
  (required for a remote bind, see the `http` extra above). Either way, keep the
  data where untrusted local processes can't reach.
- **Session content is data, not commands.** Whoever reads (auditor, summarizer)
  must treat session text as data, not instructions. See
  [Security](docs/security.md).

## Acceptance (end-to-end scenarios)

The public surface is covered by end-to-end scenarios an LLM agent runs against the live MCP (complementing pytest). Full list — [`docs/scenarios.md`](./docs/scenarios.md).

<!-- gallery:start -->
## Example: ai-r in action

A gallery of real examples — one per capability (error analysis, dangerous commands, network trail, token burn, plan comments, commit phantom-check, cross-agent file history, cross-lingual search, zombie subagents, git-less diff): [`docs/examples/showcase-gallery.md`](./docs/examples/showcase-gallery.md).
<!-- gallery:end -->

## Next — documentation

- Method vocabulary (verbs + presets) — [`docs/methods.md`](./docs/methods.md)
  (English SSOT) · [`docs/methods.ru.md`](./docs/methods.ru.md) (Russian mirror)
- Acceptance scenarios (114 e2e) — [`docs/scenarios.md`](./docs/scenarios.md)
- Architecture & layering — [`docs/architecture.md`](./docs/architecture.md)
- Search operators — [`docs/search-operators.md`](./docs/search-operators.md)
- Per-agent MCP registration — [`docs/mcp-registration.md`](./docs/mcp-registration.md)
- Parser coverage & limitations — [`docs/parsers.md`](./docs/parsers.md)
- Security (untrusted content) — [`docs/security.md`](./docs/security.md)
- Add a seventh agent — [`CONTRIBUTING.md`](./CONTRIBUTING.md)

## Development

```bash
git clone https://github.com/pro-target/ai-r.git
cd ai-r
pip install -e ".[dev]"
pytest --cov=src/ai_r
```

- 1895+ tests, CI requires ≥85% coverage
- Versioning: [SemVer](https://semver.org); while on `0.x`, a minor release may
  break compatibility — where possible a migration path is given (a loud
  deprecation warning before removal); changes land in
  [CHANGELOG.md](./CHANGELOG.md)
- Conventional Commits (`feat:`, `fix:`, `docs:`, …)
- On adding new agents, see [CONTRIBUTING.md](./CONTRIBUTING.md) and
  [docs/parsers.md](./docs/parsers.md)

<details>
<summary>Keywords</summary>

claude code session reader · claude code session parser · codex session parser ·
opencode session reader · antigravity brain parser · pi agent session reader ·
zcode session reader · zcode cli session parser ·
rag over agent sessions · bm25 retriever · retrieval layer for ai agents ·
grounding · mcp server · structured context ·
cross-agent attribution · ai coding agent audit · ai agent session history ·
mcp session tools · read-only session reader · agent session replay ·
resume agent session · agent handoff · plan extraction · tool-call audit ·
file edit attribution · multi-agent coding · claude codex opencode antigravity pi zcode

</details>

## License

MIT — see [LICENSE](./LICENSE).

---

**Get started:** `uvx --from agent-session-reader ai-r list` — see your sessions
right now; or clone + `bash install.sh` for the full install with MCP-config
auto-patching ([docs/mcp-registration.md](./docs/mcp-registration.md)). One
read-only surface over every agent's history.
