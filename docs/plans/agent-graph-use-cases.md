# Agent graphs: use-case walkthroughs

Four scenarios traced through [`agent-graph.md`](agent-graph.md), step by step,
to check the design against real flows. Each one ends with the **gaps** it
exposed. All gaps are now folded into the plan (G1 and G3 confirmed as
proposed); the table at the end shows where each one went.

| # | Use case | Started by | Channel | Mode | Exercises |
|---|---|---|---|---|---|
| 1 | Product comparison report | model | web | wait=true | parallel nodes, approval gate, failure handling, delete refusal |
| 2 | Pre-merge code review | user | TUI | detached | user-only toolsets (`shell`), permissions, pause/retry |
| 3 | Nightly digest | scheduled task | Telegram delivery | detached, no human | saved specs, MCP, restart, no one to approve |
| 4 | Long job steered from a phone | model | Telegram (+ web) | wait=false | control from a bot, cross-channel view, result delivery |

---

## 1. Product comparison report (model-started, web UI)

> **User (web):** "Compare Qdrant, Weaviate and pgvector for a 10M-vector
> workload, and check which one our repo's `search/` code would fit best. I
> want to see the draft outline before the final write-up."

**Step 1: the model builds a graph.** It calls `run_agent_graph`:

```json
{
  "spec_version": 1, "name": "vector-db-compare",
  "nodes": [
    {"id": "qdrant",   "role": "Qdrant researcher",   "toolset": "web", "prompt": "…"},
    {"id": "weaviate", "role": "Weaviate researcher", "toolset": "web", "prompt": "…"},
    {"id": "pgvector", "role": "pgvector researcher", "toolset": "web", "prompt": "…"},
    {"id": "repo",     "role": "Code scout", "toolset": "read_only",
     "prompt": "Summarise how search/ stores and queries embeddings."},
    {"id": "outline",  "role": "Outliner", "toolset": "utility",
     "depends_on": ["qdrant", "weaviate", "pgvector", "repo"], "requires_approval": true,
     "prompt": "Draft an outline from:\n{{nodes.qdrant.output}}\n…"},
    {"id": "report",   "role": "Writer", "toolset": "utility", "depends_on": ["outline"],
     "prompt": "Write the report following {{nodes.outline.output}} …"}
  ],
  "limits": {"max_concurrent": 4, "max_total_iterations": 150, "timeout_s": 1800}
}
```

**Step 2: validation (§1).** It passes: ids are unique, there are no cycles,
templates only reference declared deps, and `web`, `read_only` and `utility`
are all in `HELPER_TOOLSET_CHOICES`, as a model-started graph requires. If the
model had asked for `"toolset": "shell"`, it would get a `ValueError` naming
the allowed choices back as the tool result and could fix its spec.

**Step 3: permission.** The web channel's `BackgroundAgent` never prompts, so
the run starts at once. (In the TUI's `ask` mode, `CliAgent` would prompt here,
showing the 6 nodes and their toolsets.)

**Step 4: the run.** `GraphManager.start()` creates run `g7` with
`origin_channel=web` and the current `conversation_id`. The scheduler starts
4 nodes, which is the `max_concurrent` limit: the three researchers and
`repo`. Each is a `NodeAgent` with `parent` set to the web agent, so the chat
shows `Qdrant researcher › websearch_text`, and so on, through the existing
helper hooks. Meanwhile the event bus feeds the **Graphs panel** (§6, web): 4
nodes pulse blue and 2 are grey (pending). `repo` finishes first. Its
`read_file`/`grep` calls queue behind the global threaded-tool lock, but that's
quick.

**Step 5: a node fails.** The `pgvector` researcher hits `timeout_s` because
a slow site hangs `web_fetch`, so it goes to `failed`. Under the plan as
written, `outline` becomes `blocked`, then `report` does, and the run
`failed`, even though three of the four inputs are fine.

**Step 6: what the user does.** They click the `pgvector` node and press
**Retry**, adding to the prompt "skip sites that are slow; use the official
docs". The node and its descendants reset, `pgvector` reruns and succeeds, and
`outline` becomes ready. The alternative is **Skip** with a hand-written note
("assume pgvector is fine to 5M only").

**Step 7: approval gate.** `outline` reaches `awaiting_approval`. The web
panel shows an amber node with **Approve / Edit & approve / Skip**. The
parent's turn is still blocked inside `run_agent_graph` (wait=true), so the
chat shows only the busy dots. The user edits the prompt ("put cost first")
and approves. The POST goes to `/api/graphs/g7/control` over HTTP, so it isn't
stuck behind the turn.

**Step 8: the result.** `report` is the only sink, so its output becomes the
tool result. The parent model replies with the report. The run is
`succeeded`, and its trajectory is downloadable per node.

**Step 9: deleting the conversation.** If the user had tried `/delete` on this
conversation during step 7, it would be refused under the Decisions table:
"a graph run (g7) is still active; `/graph cancel g7` first."

**Gaps found**

- **G1. Failure ends the run.** A failed leaf blocks every descendant even when
  the downstream node could work with partial input. A per-dependency policy is
  needed.
- **G2. The approval wait counts against `timeout_s`.** If the user steps away
  for 30 min, the run times out while it's waiting for *them*. Time spent
  awaiting approval should pause the run clock and have its own timeout.
- **G3. The model decides `requires_approval`.** The user asked to "see the
  outline first", and the model honoured it this time. Nothing makes approval
  mandatory, though, if the user wants approval gates on every model-started
  graph.
- **G4. The parent turn is blocked with no chat feedback.** While a node waits
  for approval, the chat shows only the busy dots. The approval request should
  also appear in the chat, as a status line with a link to the panel.

---

## 2. Pre-merge code review (user-started, TUI, detached)

> The user keeps a saved spec, `code-review`, and runs it before merging:
> `/graph run code-review base=main`

**Spec (saved earlier with `/graph save`):**

| Node | Toolset | Depends on | Notes |
|---|---|---|---|
| `diff` | `read_only` | — | `git_diff` against `{{inputs.base}}` |
| `security` | `read_only` | diff | review for injection, secrets, authz |
| `correctness` | `read_only` | diff | logic bugs, edge cases |
| `tests` | `shell` | diff | run `uv run pytest`; allowed because the graph is **user-started** |
| `summary` | `utility` | security, correctness, tests | merge into one verdict |

**Step 1: the command.** `/graph run` is a control-path command, so the TUI
handles it in `run_command` without going through the turn worker.
Validation allows `shell` because the origin is the user. The run is
**detached** (`parent=None`), so `/graph run` returns `started g8 (5 nodes)`
right away and the input stays free.

**Step 2: monitoring in the TUI (phase 3: text only).** There is no turn, so
the busy line (which belongs to turns) shows nothing. Node state lines are
printed to the pane: `g8 › security: running`, `g8 › tests: running`, and so
on. Under the plan these come from `BackgroundAgent` via the mq; the TUI needs
its own subscriber.

**Step 3: permissions.** `tests` runs `bash` with **no prompt**. A detached
node has no parent, and `HelperAgent._check_permission` is the base
`Agent`'s, which always allows. That is acceptable here, since the user
started a spec that names `shell` explicitly. Compare a **model-started** graph
in TUI `ask` mode, though: nodes are limited to the helper toolsets, but those
include `files` (`write_file`) and `web`, and helpers also never prompt. This
already happens today with `helper_agent`, but graphs make it bigger (up to 20
nodes).

**Step 4: pause and retry.** The test suite takes 4 minutes, and the user
wants to read the security findings first, so they type
`/graph pause g8 tests`. The pause is cooperative, so it waits for the running
`bash` to finish before taking effect. To stop the command itself, the user
needs `/graph cancel g8 tests`, which kills the process group through `bash`'s
cancellation handling. After fixing a flaky test, the user runs
`/graph retry g8 tests`. Only `tests` and `summary` rerun; `security` and
`correctness` keep their outputs.

**Step 5: the result.** `summary` finishes. Because the run is detached, the
result is printed in the pane as `g8 done: <summary>` and stored in
`graph_runs.result`. The next chat message to the agent doesn't know about it
unless the user pastes or references it.

**Gaps found**

- **G5. Model-started nodes skip permission prompts in `ask` mode.** When the
  parent is a `CliAgent` that prompts, a `NodeAgent` should forward
  `_check_permission` to the parent, labelled `<role> › tool`, and serialised
  by the existing permission lock. A detached, user-started run can keep
  no-prompt behaviour, because the user approved its toolsets when they started
  it. The `/graph run` confirmation should list them.
- **G6. The TUI shows no status for detached runs.** It needs a status-bar part
  (`graph g8 3/5`) that doesn't depend on a running turn, and a TUI
  event-bus subscriber.
- **G7. The difference between pause and cancel isn't visible.** The UI and
  `/graph pause` replies should say "will pause after the current tool
  finishes".
- **G8. Detached results never reach the agent.** See G11; the same fix applies.

---

## 3. Nightly digest (scheduled task, no human present)

> A scheduled task runs the saved graph `morning-digest` at 06:40 every day
> and delivers the result to Telegram (phase 5).

**Spec:** `hn` (`hackernews`), `news` (`web`), `calendar` (`mcp:calendar`; a
user-saved spec, so MCP is allowed) and `digest` (depends on all three; toolset
`utility`).

**Step 1: the run.** `ScheduledTasks.run_task()` is wrapped in
`restart.turn()` and calls `GraphManager.start(spec, origin="schedule")` with
no parent, then awaits the result and delivers it through the Telegram
`MessageQueue` as it does for a prompt task. `task_outputs` records the run id
next to the output.

**Step 2: MCP has gone away.** The `calendar` MCP server failed to connect at
startup. `toolset_specs("mcp:calendar")` logs a warning and returns no tools,
so the node runs **with no tools** and makes up a calendar. Validation passed
when the spec was saved but nothing checks the server at run time.

**Step 3: restart at 06:42.** A deploy sends SIGHUP. `start_server()` waits up
to 300 s for `restart.turn()`. `digest` is mid-generation and finishes in time,
so all is well. If it hadn't, the scheduled task would be marked `cancelled`
and the run `interrupted`. Nobody is there to `/graph resume`, so the digest is
lost for the day.

**Step 4: approval in an unattended run.** Suppose the user later edits the
spec and sets `requires_approval` on `digest`. At 06:40, nobody approves, the
run sits until `timeout_s`, and Telegram gets an error at 07:10.

**Gaps found**

- **G9. Missing MCP servers aren't checked.** At run start, a node whose
  `mcp:<server>` isn't connected should fail fast (or the run refuse to start)
  instead of running without tools.
- **G10. Unattended runs need rules.**
  - Scheduled (`origin="schedule"`) runs should refuse specs that have
    `requires_approval`, or auto-skip those nodes, as a per-schedule option.
  - Interrupted scheduled runs should be resumed automatically once after a
    restart, reusing the outputs of nodes that succeeded.

---

## 4. Long job steered from a phone (Telegram, wait=false, web as a second screen)

> **User (Telegram):** "Go through the 40 issues in `notes/backlog/`, triage
> each into bug/feature/question, and draft a reply for the bugs. Don't make me
> wait in the chat."

**Step 1: the model starts a detached run.** It builds a graph: one
`triage-N` node per batch of 10 files (4 nodes, `read_only`), then
`drafts` (`utility`). It calls `run_agent_graph(…, wait=false)`. The tool
returns `started g9` at once, and the model replies "Running as g9 — I'll
report when it's done", which ends the turn. `/stop` no longer affects g9.

**Step 2: progress in Telegram.** Node-state lines are throttled:
`g9: triage-1 ✓ · triage-2 running · triage-3 running · triage-4 pending`.
No per-tool lines are sent, because the run is detached and there is no
parent to forward to (as decided for bots).

**Step 3: control from the phone.** `triage-3` has been on one huge file for
6 minutes. The user sends `/graph cancel g9 triage-3`. Telegram's
`command_handler` handles `graph` inline (the plan says to handle it like
`/stop`), so the command isn't queued. Then
`/graph retry g9 triage-3 "skip files over 200 KB"`, which edits the prompt
and reruns it.

**Step 4: the second screen.** Later, at a desk, the user opens the web UI.
`GET /api/graphs` lists g9 with a `telegram` badge (graphs are an admin view
across channels, like conversations). They approve, edit, and download a
node's trajectory there.

**Step 5: the result.** `drafts` finishes. Where does the result go?

- To Telegram as a message: yes, `origin_channel=telegram`.
- Into the conversation, so a follow-up ("send the draft for #12") works: not
  under the plan. The model only knows about g9 if it calls
  `agent_graph_status`. Storing the result as an assistant message without a
  user message would break "every turn stores a reply" pairing.

**Gaps found**

- **G11. Detached results need a way back into the conversation.**
  - Deliver the result to `origin_channel` as a notification frame.
  - Let the next turn of that conversation see a short "finished graph runs
    since your last turn" section in the system prompt (run id, status, 300
    chars of result), the way `<saved_memories>` are added. The model then
    calls `agent_graph_status` for the full output.
  - This also covers G8.
- **G12. Run and node ids must be easy to type on a phone.**
  - Use short run ids (`g9`, an auto-increment per DB) rather than UUIDs.
  - Accept a unique prefix of a node id (`tri-3`).
  - Make `/graph` with no arguments show the active runs.
- **G13. Bot replies to `/graph` need to be short.** `/graph show` should give
  a compact one-line-per-node format on Telegram/Discord and the full table on
  web and TUI.

---

## Changes made to the plan

| Gap | Proposed change | Plan section | Phase |
|---|---|---|---|
| G1 | Per-dependency `on_fail: "block" \| "continue"`. With `continue`, the template gets `[node X failed: <error>]` instead of output. Default is `block`. | §1, state machine | 2 |
| G2 | Time spent awaiting approval doesn't count against `timeout_s`. A separate `approval_timeout_s` (default 24 h) applies; on expiry the node is skipped or the run fails (per node). | §3 | 2 |
| G3 | Setting `GRAPH_REQUIRE_APPROVAL=sinks\|all\|none` (default `none`) forces gates on model-started graphs. | §1, §8 | 4 |
| G4 | An approval request also sends a status line to the origin channel. | §6 | 3 |
| G5 | `NodeAgent._check_permission` forwards to the parent when `parent.prompts_for_tools and not parent.auto_approve`. A user-started detached run lists its toolsets in its start confirmation. | §2 | 1 |
| G6 | TUI status-bar part for active runs plus a TUI event subscriber. | §6 | 3 |
| G7 | The pause reply and UI text say a pause takes effect after the current tool. | §2, §6 | 2 |
| G9 | Check MCP servers at run start; a missing server fails the node. | §3 | 2 |
| G10 | `origin="schedule"` refuses `requires_approval` specs (or auto-skips them). Interrupted scheduled runs resume once automatically. | §3, §5 | 5 |
| G8, G11 | Notify `origin_channel` on finish, and add a "finished graph runs" section to the next turn's system prompt. | §6, `get_default_sys_prompt` | 4 |
| G12 | Short run ids, node-id prefixes, and `/graph` alone lists active runs. | §5, §6 | 2 |
| G13 | Compact `/graph show` format for bot channels. | §6 | 3 |

There was also a pre-existing issue that graphs make bigger. Today
`helper_agent` helpers never prompt in TUI `ask` mode, even with `files` or
`web`. G5's fix is placed in `HelperAgent` itself and ships first in phase 1,
so it covers both.
