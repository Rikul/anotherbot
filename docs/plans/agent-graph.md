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

## Concepts

| Term | Meaning |
|---|---|
| **GraphSpec** | Definition: nodes + edges + limits. JSON, validated, versioned (`spec_version: 1`). |
| **Node** | `id`, `role` (title), `prompt` (template), optional `system_prompt`, `toolset` (default `helper`), `max_iterations` (default 30), `timeout_s`, `requires_approval` (bool), `depends_on: [node ids]`. |
| **GraphRun** | One execution of a spec: run id, status, per-node `NodeRun`s, totals. |
| **NodeRun** | State machine + output, error, timings, iterations, usage, last activity. |
| **GraphEvent** | Small dict published on every state change / tool start / thinking line. |

Prompt templating: `{{inputs.<name>}}` for run inputs and `{{nodes.<id>.output}}`
for upstream outputs (only from declared `depends_on`, checked at validation).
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
     "depends_on": ["search", "code"], "requires_approval": true,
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
   └─ upstream failed/cancelled ─▶ blocked     └── pause ─▶ paused ─resume─▶ running
skip (any non-running state) ─▶ skipped (user-provided or empty output, counts as done)
```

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
  the same messages with a short "continue" user message.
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
`MAX_ACTIVE_GRAPH_RUNS` (3) concurrently.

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
graph_runs      (id, spec JSON snapshot, inputs JSON, status, origin_channel,
                 conversation_id, result, created_at, finished_at, usage JSON)
graph_node_runs (run_id, node_id, status, attempt, prompt, output, error,
                 started_at, finished_at, iterations, usage JSON,
                 trajectory JSON, PRIMARY KEY (run_id, node_id, attempt))
```

- State is written on every transition (not every event) — cheap and enough to
  rebuild the UI.
- On startup, runs still `running`/`paused` become `interrupted`; `/graph resume
  <run>` restarts unfinished nodes, reusing outputs of succeeded ones.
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
- `agent_graph_status(run_id)` — compact per-node table, for the model to poll
  when `wait=false`. (Control stays with the user in v1; the model can only
  start and read.)
- `CliAgent._check_permission` prompts for `run_agent_graph` as for any
  non-read-only tool, showing node roles and toolsets.

**Slash commands** (`build_command_registry`, so CLI, TUI, Telegram, Discord,
web all get them): `/graph` with subcommands `list`, `show <run>`, `run <name>
[k=v …]`, `pause|resume|cancel <run> [node]`, `retry <run> <node>`, `skip <run>
<node> [text]`, `approve <run> <node>`, `specs`, `save <name>` (from the last
run). Control subcommands must be handled **outside the message queue**, like
`/stop` — a queued `/graph pause` would wait behind the very turn running the
graph. Implement as an `answered_elsewhere`-style early path in each channel
handler and in the TUI's `run_command`, all calling `GraphManager`.

**Channel progress:**

- `BackgroundAgent`: per-tool activity already arrives through the helper
  report hooks (`<role> › tool`). Add node state lines (started, awaiting
  approval, done, failed) through the mq. For Telegram/Discord, send these
  instead of every tool line, throttled. Where the platform allows it, edit in
  place, e.g. Telegram `edit_message_text` (phase 3).
- TUI: busy line shows `graph 2/5 · write: awaiting approval`; a pinned panel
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
`GRAPH_MAX_NODES`, `GRAPH_MAX_CONCURRENT`, `GRAPH_MAX_ACTIVE_RUNS`. Add them
to `CONFIG_ENV_VARS` in `tests/conftest.py` and to `app/.env.example`.

## Phases

1. **Core engine (no UI).** `graph_spec`, `NodeAgent`, `GraphRunner`,
   `GraphManager`, in-memory only; `_on_iteration` hook and pre-call
   `_should_stop` in `Agent`; `run_agent_graph` tool with `wait=true`;
   forbidden-tool updates. *Exit:* a 3-node DAG runs in parallel/serial order
   in tests with a mocked client.
2. **Control + persistence.** State machine with pause/resume/cancel/retry/
   skip/approve; `graph_store` tables; `interrupted` on startup + resume;
   `/graph` commands handled outside the queue; restart integration.
3. **Web monitoring + control.** Event bus; web API, WS events and the Graphs
   panel with node actions. Other channels get only text status lines
   (TUI busy line, throttled Telegram/Discord node-state messages) and
   `/graph` commands.
3b. **TUI panel.** Node panel (Ctrl+G) and the approval bar in the TUI;
   Telegram edit-in-place.
4. **Richer control.** Edit prompt on approve/retry, inject notes into running
   nodes, saved specs (`/graph save`, `/graph run
   <name>`), `wait=false` + `agent_graph_status`.
5. **Extensions.** Scheduled tasks that run a saved graph; conditional edges
   (`when: "contains:APPROVED"` on a dependency) and bounded review loops
   (`max_rounds`); MCP-backed node roles for user-started graphs.

## Tests

- `tests/test_graph_spec.py`: valid spec; duplicate id; unknown dep; cycle;
  bad template reference; forbidden toolset; model-started vs user-started
  toolset rules; limits.
- `tests/test_graph_runner.py` (mock `app.core.agent.Client` as today):
  topo order and parallelism (`max_concurrent` respected, measured with
  events); upstream output reaches downstream prompt fenced; failure → blocked
  descendants; retry resets descendants; skip unblocks; approval gate waits;
  pause stops at step boundary and resume continues same messages; cancel of a
  node with a hung threaded tool; iteration budget; timeouts; restart pending
  stops new nodes. With a parent: node activity reaches the parent's
  `_on_helper_*` hooks under unique role labels, and the parent's stop cancels
  every running node. Detached: the parent's stop leaves the run alone.
- `tests/test_graph_store.py`: transitions persisted; startup marks
  `interrupted`; resume reuses succeeded outputs; deleting a conversation
  nulls finished runs' `conversation_id`.
- `tests/test_conversations.py` / `test_commands.py`: `/delete` (and
  `ConversationStore.delete()`) refused while the conversation has an active
  graph run.
- `tests/test_agent.py`: `_on_iteration` called; `_should_stop` before call.
- `tests/test_toolsets.py`: graph tools in `HELPER_FORBIDDEN_TOOLS`, not in
  `HELPER_TOOLSET_CHOICES` groups.
- `tests/test_commands.py`: `/graph` subcommands; control path bypasses queue.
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
- **Prompt injection across nodes:** web/file output flows downstream. Fencing +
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
