# Plan: agent graphs with progress monitoring and node control

## Goal

Let the bot (or the user) run a **graph of agents**: each node is an agent with
its own prompt, role and toolset, and edges pass one node's output to the next.
While a graph runs, every channel can **watch progress** (per-node state,
current tool, iterations, tokens, elapsed time) and **control nodes** (pause,
cancel, retry, skip, approve, edit before it runs).

Today the only multi-agent path is the `helper_agent` tool: one opaque,
blocking `HelperAgent.run()` with no visibility and no control except
cancelling the whole parent turn. This plan generalises that without
weakening its safety rules (no recursion, no forbidden tools in helpers).

## Non-goals (v1)

- Cycles / loops. v1 graphs are DAGs; a bounded "retry until" loop is phase 5.
- Distributed execution. Everything runs in the one bot process, on its loop.
- A visual graph *editor*. The web UI shows and controls graphs; they are
  defined as JSON (by the model through a tool, or by the user via a file/command).

## Decisions

| Question | Decision |
|---|---|
| Who starts graphs | **Model and user.** The model uses `run_agent_graph`, limited to `HELPER_TOOLSET_CHOICES` toolsets. The user uses `/graph run` or the web UI and may also name `shell`, `files` or `mcp:<server>` toolsets. |
| Cost limit | **Iterations only.** `max_total_iterations` + timeouts + `max_concurrent`. No token budget; usage is still recorded and shown. |
| Deleting a conversation with a running graph | **Refused** while any of its graph runs is `running`, `paused` or awaiting approval (like deleting another channel's active conversation). Finished runs stay and their `conversation_id` is set to NULL. |
| First UI for monitoring/control | **Web UI.** In phase 3, the TUI and Telegram/Discord get text status lines and `/graph` commands only. The TUI panel and approval bar come later. |
| Failed dependency (G1) | **Per-dependency `on_fail`**: `block` (default) or `continue`. With `continue`, the downstream node runs with an error note in place of that output. |
| Mandatory approval (G3) | **`GRAPH_REQUIRE_APPROVAL`** = `none` (default), `sinks` or `all` forces approval gates on *model-started* graphs, whatever the spec says. |
| Permissions (G5) | Helpers and nodes with a prompting parent ask through it, in `HelperAgent` itself, so `helper_agent` is fixed too. Detached user-started runs don't prompt: their toolsets are listed when they start. |

Every gap found in [the use-case walkthroughs](agent-graph-use-cases.md) (G1–G13) is folded into the sections below and tagged with its id.

## Concepts

| Term | Meaning |
|---|---|
| **GraphSpec** | Definition: nodes + edges + limits. JSON, validated, versioned (`spec_version: 1`). |
| **Node** | `id`, `role` (title), `prompt` (template), optional `system_prompt`, `toolset` (default `helper`), `max_iterations` (default 30), `timeout_s`, `requires_approval` (bool), `approval_timeout_s` (default 86400) + `on_approval_timeout` (`skip` \| `fail`, default `fail`), `depends_on`. |
| **Dependency** | An entry of `depends_on`: a node id (shorthand for `{"id": …, "on_fail": "block"}`) or `{"id", "on_fail": "block" \| "continue"}` (G1). |
| **GraphRun** | One execution of a spec: run id, status, per-node `NodeRun`s, totals. |
| **NodeRun** | State machine + output, error, timings, iterations, usage, last activity. |
| **GraphEvent** | Small dict published on every state change / tool start / thinking line. |

Prompt templating: `{{inputs.<name>}}` for run inputs and `{{nodes.<id>.output}}`
for upstream outputs (only from declared `depends_on`, checked at validation).
For a failed or cancelled `on_fail: continue` dependency, the template gets
`[node <id> failed: <error>]` instead (G1). A skipped dependency gives
whatever text the user supplied, or `[node <id> skipped]`.
Upstream text is inserted inside `<node_output id="…">` fences with a note
that it is data, not instructions — the same pattern as `<saved_memories>`.

Example:

```json
{
  "spec_version": 1,
  "name": "research-and-write",
  "inputs": {"topic": "string"},
  "nodes": [
    {"id": "search",  "role": "Researcher", "toolset": "web",
     "prompt": "Collect 5 recent sources on {{inputs.topic}}."},
    {"id": "code",    "role": "Code scout", "toolset": "read_only",
     "prompt": "Find where {{inputs.topic}} is handled in this repo."},
    {"id": "write",   "role": "Writer", "toolset": "utility",
     "depends_on": ["search", {"id": "code", "on_fail": "continue"}],
     "requires_approval": true,
     "prompt": "Write a summary using:\n{{nodes.search.output}}\n{{nodes.code.output}}"}
  ],
  "limits": {"max_concurrent": 3, "max_total_iterations": 200, "timeout_s": 1800}
}
```

## Node state machine

```
pending ──deps done──▶ ready ──slot free──▶ running ──▶ succeeded
   │                     │  ▲                 │   ├──▶ failed ──retry──▶ ready
   │                     │  └─approve─ awaiting_approval (requires_approval)
   │                     │                    │   └──▶ cancelled ──retry──▶ ready
   └─ a `block` dep failed/cancelled ─▶ blocked └── pause ─▶ paused ─resume─▶ running
skip (any non-running state) ─▶ skipped (user-provided or empty output, counts as done)
awaiting_approval ── approval_timeout_s ─▶ skipped | failed   (on_approval_timeout)
```

A failed or cancelled dependency with `on_fail: continue` counts as done for
readiness (G1). A node becomes `blocked` only through `block` dependencies,
and a retry or skip upstream unblocks it again.

Run status: `running`, `paused` (no new nodes start; running nodes pause at
their next step), `succeeded`, `failed` (a node failed and nothing else can
proceed), `cancelled`, `interrupted` (process restarted mid-run).

## Architecture

### 1. Spec + validation — `app/core/graph_spec.py` (new)

- Dataclasses `GraphSpec`, `NodeSpec`, `GraphLimits`; `parse_spec(dict) -> GraphSpec`
  raising `ValueError` with a precise message (shown to the model / user).
- Checks: unique ids (`[a-z0-9_-]{1,32}`), `depends_on` refer to existing nodes,
  no cycles (Kahn's algorithm, reuse for topo order), template references only
  to declared deps / inputs, node count ≤ `MAX_GRAPH_NODES` (20),
  `max_concurrent` ≤ `MAX_CONCURRENT_NODES` (4), prompt sizes capped.
- **Toolset safety:** each node's toolset is resolved with
  `tool_calls.resolve_toolset()` and must not intersect `HELPER_FORBIDDEN_TOOLS`
  (same rule as `HelperAgent`). Add `run_agent_graph` and the graph-control tool
  to `HELPER_FORBIDDEN_TOOLS` so a node can never start a graph (no recursion).
  When the graph is started *by the model*, node toolsets must additionally be
  within `HELPER_TOOLSET_CHOICES` (narrow, never widen); only a user-started
  graph (command / web UI) may name other toolsets such as `shell` or `mcp:<server>`.
- **Origin policies** are applied after parsing, by `apply_origin_policy(spec, origin)`:
  - `origin="model"`: `GRAPH_REQUIRE_APPROVAL` sets `requires_approval` on the
    sink nodes (`sinks`) or every node (`all`). The tool result and the panel
    say which gates were added (G3).
  - `origin="schedule"`: specs with `requires_approval` nodes are refused,
    unless the scheduled task sets `auto_skip_approval`, which turns those
    gates into automatic skips (G10).

### 2. Node agent — `app/core/graph_node_agent.py` (new)

`NodeAgent(HelperAgent)` builds on the parent link that `HelperAgent` already
has. The runner passes the starting agent (`CURRENT_AGENT`) as `parent` and the
node's `role` as `name`, so `next_helper_label()` gives unique labels. The
user then sees node activity as `<role> › tool` in every channel for free,
through the parent's `_on_helper_tool_start`, `_on_helper_thinking` and
`_on_helper_tool_result`. `NodeAgent` wraps those report hooks: it also
publishes graph events, so it doesn't replace them.

| Hook | NodeAgent behaviour |
|---|---|
| `_on_thinking` / `_on_tool_start` / `handle_tool_call` | `super()` (reports to the parent), then publish `node_thinking` / `node_tool` / `node_tool_result` and set `last_activity` |
| `_on_response` | publish `node_output_preview` |
| `_should_stop` | `super()` (follows the parent's stop) **or** the node's own pause/cancel flag |
| `_on_no_choices` | bounded backoff (like `BackgroundAgent`), then raise |

A detached run (`wait=false`, or a run started from `/graph run` or the web UI)
has no parent turn to follow. It runs with `parent=None`, so `/stop` doesn't
end it; `/graph cancel` does.

**Permissions (G5).** `HelperAgent._check_permission` asks the parent when
`parent.prompts_for_tools and not parent.auto_approve`. It calls a new
`parent._ask_helper_permission(label, tool, args)`, which for `CliAgent` is
the existing UI prompt labelled `<role> › tool` and serialised by the same
permission lock. Read-only tools still pass without a prompt, and an
"always allow" answer adds to the parent's `allowed_tools`. Because this lives
in `HelperAgent`, it also fixes `helper_agent` helpers, which today never ask
in TUI `ask` mode. Without a prompting parent (the bot, scheduled tasks and
detached runs), nodes don't prompt: a user-started run lists its node
toolsets in the `/graph run` reply, so starting it is the approval. A
model-started detached run is refused while its parent prompts: in `ask`
mode, `wait=false` isn't allowed, because no one would be asked later.

- Set `saves_trajectories = True` so `_note_llm_call` collects `_llm_calls`
  (iterations, latency, usage), but override `_save_trajectory` so the turn is
  stored in `graph_node_runs.trajectory` instead of the `trajectories` table.
- Small additions to `Agent` (kept generic, useful elsewhere):
  - `_on_iteration(iteration, usage)` hook called after each LLM call (no-op
    default) → per-iteration progress and token counters.
  - Check `_should_stop` **before** each LLM call too, not only after tool
    calls. A node pause then takes effect within one step. `/stop` doesn't need
    this, since `_run_stoppable` already cancels the parent's turn task.
- **Pause** is cooperative: `_should_stop` ends the loop at a step boundary,
  and the `NodeAgent` keeps `self.messages`. **Resume** calls `_loop` again on
  the same messages with a short "continue" user message. A pause doesn't
  interrupt a running tool. The `/graph pause` reply and the UI say "pausing
  after the current tool (bash, 1m 20s)", and point to cancel for an immediate
  stop (G7).
- **Hard cancel** reuses the `_run_stoppable` pattern from
  `BackgroundAgent`: the node runs as a task, which is cancelled and waited for
  up to `CANCEL_WAIT_SECS`. A stopped node returns `STOPPED_REPLY` as its
  output, so downstream nodes are blocked, not fed a partial answer. Threaded
  tools are already handled by `_unfinished` in `tool_calls.py`.
- **Inject guidance** (phase 4): a queued user note appended to `messages`
  between iterations (via `_on_iteration`), e.g. "focus on Python 3.13 only".

### 3. Executor — `app/core/graph_runner.py` (new)

`GraphRunner` owns one `GraphRun`:

- `asyncio.TaskGroup`-style scheduler loop: compute ready nodes from the topo
  order, start up to `max_concurrent` `NodeAgent` tasks, `await asyncio.wait(
  FIRST_COMPLETED)`, update states, repeat. A `asyncio.Event` wakes the loop on
  any control command.
- **Run start checks (G9):** every `mcp:<server>` a node names must be
  connected (`mcp_manager`). Otherwise that node fails at once with "MCP server
  <name> is not connected" instead of running without tools. Its `on_fail`
  dependents decide what happens next, and the check is repeated when a node
  is retried.
- **Approval clock (G2):** time in `awaiting_approval` (and in a paused run)
  doesn't count toward the run's `timeout_s`. The run clock stops and its own
  `approval_timeout_s` runs instead; on expiry the node follows
  `on_approval_timeout`.
- Enforces limits: per-node `timeout_s` (`asyncio.wait_for`), run timeout,
  `max_total_iterations` across nodes (the runner checks the sum in
  `_on_iteration` and stops nodes when exceeded). There is no token budget, by
  decision; token usage is recorded per node and shown in the UI only.
- Each node run is wrapped in `restart.turn()` so `/restart` waits for it; while
  `restart.pending()`, the scheduler starts no new nodes.
- Final result = output of the sink node(s) (nodes with no dependents),
  concatenated with headers when there are several; or `spec.output_node`.

`GraphManager` (module singleton, like `mcp_manager`): `start(spec, inputs,
origin) -> run_id`, `get(run_id)`, `list()`, and the control API:

```python
pause(run_id, node_id=None)      # whole run or one node
resume(run_id, node_id=None)
cancel(run_id, node_id=None)
retry(run_id, node_id, *, prompt=None)   # resets node + its descendants
skip(run_id, node_id, output="")
approve(run_id, node_id, *, prompt=None) # optional edited prompt
note(run_id, node_id, text)              # phase 4
```

All control calls validate state transitions and return a human-readable
result (reused verbatim by commands, tool and HTTP API). Keep at most
`MAX_ACTIVE_GRAPH_RUNS` (3) concurrently. `active_for(conversation_id)` serves
the delete refusal. `resolve(run_ref, node_ref)` accepts `g12` or `12`, and a
node id or any unique prefix of one; an ambiguous prefix lists the matches
(G12).

### 4. Events / monitoring — `app/core/graph_events.py` (new)

- In-process pub/sub: `subscribe() -> asyncio.Queue`, `publish(event)`; slow
  subscribers get a bounded queue (drop oldest + a `resync` flag) so a stalled
  WebSocket can't block the runner.
- Event shape: `{"type": "graph", "event": "node_state"|"node_tool"|
  "node_thinking"|"node_progress"|"run_state", "run_id", "node_id", "ts", …}`.
- `snapshot(run_id)` gives full state for a newly connected client (same
  replay idea as `_turn_frames` in the web channel).

### 5. Persistence — `app/infra/graph_store.py` (new, `APP_DB`)

```
graph_specs     (id, name UNIQUE, spec JSON, created_at, updated_at)
graph_runs      (id INTEGER PRIMARY KEY AUTOINCREMENT  -- shown as g<id> (G12),
                 spec JSON snapshot, origin ('model'|'user'|'schedule'),
                 task_id NULL, notified_at NULL, auto_resumed INTEGER DEFAULT 0, inputs JSON, status, origin_channel,
                 conversation_id, result, created_at, finished_at, usage JSON)
graph_node_runs (run_id, node_id, status, attempt, prompt, output, error,
                 started_at, finished_at, iterations, usage JSON,
                 trajectory JSON, PRIMARY KEY (run_id, node_id, attempt))
```

- State is written on every transition (not every event) — cheap and enough to
  rebuild the UI.
- On startup, runs still `running`/`paused` become `interrupted`; `/graph resume
  <run>` restarts unfinished nodes, reusing outputs of succeeded ones.
- **Auto-resume (G10):** an interrupted run with `origin="schedule"` and
  `auto_resumed=0` is resumed once by `ScheduledTasks` on startup, and the flag
  is set. A second interruption leaves it for the user, and the task output
  records `interrupted`.
- Conversation deletion: `delete_conversation_cmd` refuses while the
  conversation has an active run (`GraphManager.active_for(conversation_id)`).
  `ConversationStore.delete()` sets `graph_runs.conversation_id` to NULL for
  finished runs, in the same transaction.
- Saved specs let the user run a named graph again (`/graph run <name> topic=…`)
  and let scheduled tasks run graphs (phase 5).

### 6. Interfaces

**Tools** (`app/tools/agent_graph.py`, toolset `delegate`; added to
`HELPER_FORBIDDEN_TOOLS`):

- `run_agent_graph(spec | name, inputs, wait=true)` validates and starts a
  run. By default it awaits the result, like `helper_agent`. Nodes are
  helpers of the calling agent, so their activity shows in the channel as
  `<role> › tool`, and `/stop` cancels the whole run along with the turn.
  `wait=false` returns the run id at once and detaches the run (see section 2).
- `agent_graph_status(run_id)` — compact per-node table, plus a node's full
  output on request (`node_id`), for the model to poll when `wait=false` and
  to read finished results. (Control stays with the user in v1; the model can
  only start and read.)
- When the result of a run with `wait=true` comes back, the tool result lists
  the gates added by `GRAPH_REQUIRE_APPROVAL` and any `continue` dependencies
  that failed, so the model knows the result is partial (G1, G3).
- `CliAgent._check_permission` prompts for `run_agent_graph` as for any
  non-read-only tool, showing node roles and toolsets.

**Slash commands** (`build_command_registry`, so CLI, TUI, Telegram, Discord,
web all get them): `/graph` with subcommands `list`, `show <run>`, `run <name>
[k=v …]`, `pause|resume|cancel <run> [node]`, `retry <run> <node>`, `skip <run>
<node> [text]`, `approve <run> <node>`, `specs`, `save <name>` (from the last
run). `/graph` with no arguments lists active runs (G12). Run and node
references go through `GraphManager.resolve()` (short ids, prefixes). Replies
are formatted per channel (G13): Telegram and Discord get one line per node
(`✓ triage-1 · ▶ triage-2 (web_fetch) · ⏸ write · ✗ pgvector`) and a short
output preview with a `/graph show g9 <node>` hint; the web and TUI get the
full table. Control subcommands must be handled **outside the message queue**, like
`/stop` — a queued `/graph pause` would wait behind the very turn running the
graph. Implement as an `answered_elsewhere`-style early path in each channel
handler and in the TUI's `run_command`, all calling `GraphManager`.

**Channel progress:**

- **Approval requests (G4)** always also send a status line to the origin
  channel: "g7 › outline is waiting for approval: `/graph approve g7 outline`".
  On the web it links to the panel. This is how a user blocked in a `wait=true`
  turn learns why it's paused.
- **Finished detached runs (G8, G11):**
  - **Notification:** when a run with `wait=false` (or a user-started run)
    ends, the origin channel gets a notification through its mq (status and
    the sink output, cut to fit). It isn't stored in the conversation history,
    so the "every turn stores a reply" pairing stays intact.
  - **Telling the model:** the next turn in that conversation gets a
    `## Finished graph runs` section from `get_default_sys_prompt()` (run id,
    status, the first 300 characters of the result, fenced like
    `<saved_memories>` because node output is untrusted). It lists runs with
    `notified_at` NULL and sets the column once the prompt is built, so the
    model can say "g9 finished" and call `agent_graph_status` for the rest.
- `BackgroundAgent`: per-tool activity already arrives through the helper
  report hooks (`<role> › tool`). Add node state lines (started, awaiting
  approval, done, failed) through the mq. For Telegram/Discord, send these
  instead of every tool line, throttled. Where the platform allows it, edit in
  place, e.g. Telegram `edit_message_text` (phase 3).
- TUI (phase 3, text only; G6): a `Tui` subscriber to the event bus prints
  node state lines into the pane (`print_threadsafe` is not needed; it runs on
  the loop). A status-bar part shows active runs whether or not a turn is
  running (`graph g8 3/5`, `g7 ⏸ approval`). During a `wait=true` turn, the
  busy line shows `graph 2/5 · write: awaiting approval`.
- TUI (phase 3b): a pinned panel
  (toggle with a key, e.g. Ctrl+G) rendering a rich `Tree`/`Table` of nodes;
  approval requests reuse the permission-bar mechanism (`y` approve / `n` skip /
  `e` edit prompt).
- Web (`web_channel.py` + `frontend/`):
  - `GET /api/graphs` (runs list), `GET /api/graphs/{run}` (snapshot),
    `GET /api/graphs/{run}/nodes/{node}` (prompt, output, trajectory download),
    `POST /api/graphs/{run}/control` (`{"action", "node_id", "prompt"?, "output"?}`)
    — HTTP, not the WebSocket queue, for the same reason as `/rename`.
    Covered by `WebAuthMiddleware` (non-GET Origin check applies).
  - WebSocket: forward `graph` events to every tab (broadcast like turn frames)
    and send `snapshot` for active runs on connect.
  - UI: a "Graphs" panel/drawer: DAG drawn as SVG with a simple layered layout
    (topo depth = column, own code, no new vendor dependency), node colour by
    state, spinner + current tool on running nodes, counters (iterations,
    tokens, elapsed). Clicking a node opens a side sheet: prompt, live
    thinking/tool log, output (markdown via existing marked+DOMPurify), and
    action buttons enabled per state (pause/resume/cancel/retry/skip/approve,
    edit prompt before approve/retry).

### 7. Tracing & trajectories

- `NodeAgent.trace_label = "graph-<run>-<node>"` → one trace file per node run.
- The parent turn's trajectory records the `run_agent_graph` call and run id;
  each node's trajectory is in `graph_node_runs` and downloadable from the UI.

### 8. Config

Constants in `graph_spec.py`, optional env overrides via `config.load()`:
`GRAPH_MAX_NODES`, `GRAPH_MAX_CONCURRENT`, `GRAPH_MAX_ACTIVE_RUNS`,
`GRAPH_REQUIRE_APPROVAL` (`none`|`sinks`|`all`; invalid values raise
`ValueError` in `config.load()`). Add them
to `CONFIG_ENV_VARS` in `tests/conftest.py` and to `app/.env.example`.

## Phases

1. **Core engine (no UI).** `graph_spec`, `NodeAgent`, `GraphRunner`,
   `GraphManager`, in-memory only; `_on_iteration` hook and pre-call
   `_should_stop` in `Agent`; `run_agent_graph` tool with `wait=true`;
   forbidden-tool updates; `on_fail` dependencies (G1); permission forwarding
   to a prompting parent in `HelperAgent` (G5, ships first as a standalone fix
   for `helper_agent`). *Exit:* a 3-node DAG runs in parallel/serial order
   in tests with a mocked client.
2. **Control + persistence.** State machine with pause/resume/cancel/retry/
   skip/approve; approval clock and timeout (G2); pause wording (G7); MCP
   checks at start (G9); `graph_store` tables with short ids, and ref
   resolution (G12); `interrupted` on startup + resume; `/graph` commands
   handled outside the queue; restart integration.
3. **Web monitoring + control.** Event bus; web API, WS events and the Graphs
   panel with node actions. Other channels get only text status lines
   (TUI subscriber and status-bar part (G6), throttled Telegram/Discord
   node-state messages, compact bot format (G13)) and `/graph` commands;
   approval requests sent to the origin channel (G4).
3b. **TUI panel.** Node panel (Ctrl+G) and the approval bar in the TUI;
   Telegram edit-in-place.
4. **Richer control.** Edit prompt on approve/retry, inject notes into running
   nodes, `GRAPH_REQUIRE_APPROVAL` (G3), finished-run notification and
   system-prompt section (G8, G11), saved specs (`/graph save`, `/graph run
   <name>`), `wait=false` + `agent_graph_status`.
5. **Extensions.** Scheduled tasks that run a saved graph, with the
   `schedule` origin policy and one auto-resume (G10); conditional edges
   (`when: "contains:APPROVED"` on a dependency) and bounded review loops
   (`max_rounds`); MCP-backed node roles for user-started graphs.

## Tests

- `tests/test_graph_spec.py`: valid spec; duplicate id; unknown dep; cycle;
  bad template reference; forbidden toolset; model-started vs user-started
  toolset rules; limits; dependency shorthand vs `{"id", "on_fail"}`;
  `apply_origin_policy` for `GRAPH_REQUIRE_APPROVAL` none/sinks/all and for
  `schedule` (refused / `auto_skip_approval`).
- `tests/test_graph_runner.py` (mock `app.core.agent.Client` as today):
  topo order and parallelism (`max_concurrent` respected, measured with
  events); upstream output reaches downstream prompt fenced; failure → blocked
  descendants; retry resets descendants; skip unblocks; approval gate waits;
  pause stops at step boundary and resume continues same messages; cancel of a
  node with a hung threaded tool; iteration budget; timeouts; restart pending
  stops new nodes. `on_fail: continue` runs downstream with the error note,
  `block` blocks; approval time is excluded from the run timeout, and
  `approval_timeout_s` skips or fails; a missing MCP server fails the node at
  start; `resolve()` handles `g12`, `12`, prefixes and ambiguous prefixes.
  With a parent: node activity reaches the parent's
  `_on_helper_*` hooks under unique role labels, and the parent's stop cancels
  every running node. Detached: the parent's stop leaves the run alone.
- `tests/test_graph_store.py`: transitions persisted; startup marks
  `interrupted`; resume reuses succeeded outputs; deleting a conversation
  nulls finished runs' `conversation_id`.
- `tests/test_conversations.py` / `test_commands.py`: `/delete` (and
  `ConversationStore.delete()`) refused while the conversation has an active
  graph run.
- `tests/test_agent.py`: `_on_iteration` called; `_should_stop` before call.
- `tests/test_helper_agent_tool.py` / `test_tui.py`: a helper with a
  prompting `CliAgent` parent asks through it (labelled, serialised, read-only
  tools skip, "always" sticks, deny returns the refusal); no prompt with
  `auto_approve` or without a parent; `wait=false` refused in `ask` mode.
- `tests/test_agent.py` (prompt): the `## Finished graph runs` section lists
  unnotified runs once, fenced, and sets `notified_at`.
- `tests/test_scheduled_tasks*.py`: one auto-resume of an interrupted
  scheduled run, none after the second interruption.
- `tests/test_toolsets.py`: graph tools in `HELPER_FORBIDDEN_TOOLS`, not in
  `HELPER_TOOLSET_CHOICES` groups.
- `tests/test_commands.py`: `/graph` subcommands; control path bypasses queue;
  bare `/graph` lists active runs; compact vs full format per channel; pause
  reply mentions the running tool.
- `tests/test_config.py`: `GRAPH_REQUIRE_APPROVAL` values and invalid value.
- `tests/test_web_channel.py`: API endpoints (auth required, Origin check on
  POST), snapshot on connect, events broadcast.
- `tests/test_tui.py`: busy line text, approval bar answers.
- `tests/integration/`: `-p` prompt whose mocked model calls `run_agent_graph`
  and gets the sink output.

## Risks / open questions

- **Cost runaway:** parallel nodes multiply tokens. Mitigated by the global
  iteration budget, `max_concurrent`, the active-run cap, and the permission
  prompt in `ask` mode, which shows the node count. A token budget was
  considered and left out (decision above); revisit if per-iteration cost
  proves too variable.
- **Permission prompts from many nodes (G5):** a model-started graph in TUI
  `ask` mode can queue many prompts. They are serialised and labelled, and
  "a" (always for this tool) or "!" (approve all) answer them in bulk. If that
  still proves noisy, the start prompt could offer "approve all for this run".
- **Prompt injection across nodes:** web/file output flows downstream. The
  finished-runs prompt section carries node output too, so it's fenced and
  capped. Fencing +
  nodes never get memory writes or graph tools; downstream nodes inherit the
  "untrusted output seen" status for the core-memory guard.
- **Threaded tool lock:** threaded tools run one at a time globally
  (`tool_calls` lock), so parallel nodes doing heavy `read_file`/`grep` work
  serialise there. Acceptable for v1; revisit if profiling shows contention.
- **Conversation linkage:** decided: refuse deletion while a run is active,
  and null the link on finished runs. A detached run whose conversation the
  user wants gone must be cancelled first (`/graph cancel <run>`); the refusal
  message says so.
- **Docs:** update `CLAUDE.md` (Architecture: Agent Graphs section; tool list;
  commands list) as each phase lands.
