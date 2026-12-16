# Overmind design

Overmind tries to prove mathematical statements by searching a tree of goals and
subgoals. Each task in the tree is carried out by a language model working alone in
a jail; different models are assigned to different goals and roles; nothing a model
writes is believed until something independent has checked it.

## 1. The shape of the problem

A proof of a hard theorem is rarely found in one pass. It is found by proposing a
route (a few lemmas that together imply the theorem), discovering that one lemma is
false or too hard, backing up, and trying another route. That is search over an
AND/OR graph, the structure studied in automated planning (HTN decomposition) and in
game-tree search:

```
Goal (OR)  ── settled by ONE of ──┬── a direct proof
                                  ├── a counterexample
                                  └── Strategy (AND) ── needs ALL of ──┬── glue: subgoals ⇒ goal
                                                                       ├── Subgoal (a Goal)
                                                                       └── Subgoal (a Goal) …
```

- A **goal** is a precise statement, optional context (definitions), optional
  assumptions (statements it may take as given), and optionally a Lean 4 proposition.
- A **strategy** is one decomposition of a goal: a list of subgoals plus a *glue*
  argument proving the goal from them.
- The same subgoal proposed along two routes is one node (a transposition table keyed
  by a hash of the normalised statement and its assumptions), so the tree is a DAG.
  A strategy whose subgoal restates the goal or any ancestor is rejected as circular.

## 2. Folding

All derived state is computed by one operation, `Tree.fold(on_goal, on_strategy)`:
a bottom-up fold where each node's value is a function of the node and its
children's values, each shared node evaluated once. Four things are folds:

| Fold | Goal (OR) | Strategy (AND) |
|---|---|---|
| **status** | proved if it has a verified proof or any strategy is proved; dead if every option is exhausted | proved if glue is verified and all subgoals are proved; dead if glue is rejected or any subgoal is refuted or dead |
| **proof number** (remaining work) | min over its options | sum over open subgoals (+1 while glue is unverified) |
| **trust** | its direct proof's level, or its winning strategy's | the weakest of its subgoals and its (model-reviewed) glue |
| **write-up** | lemma + proof text | lemmas in order, then the glue |

So when the last open subgoal of a strategy is proved, the next fold marks the
strategy proved, which marks its goal proved, and so on up to the root. Refutations
fold the other way: a confirmed counterexample to a subgoal kills its strategy, and
the reason is recorded on the parent goal as a lesson for the next planning round.

## 3. Search control

Scheduling is proof-number search adapted to parallel workers.

A goal's options and their costs:

| Option | Cost | Available while |
|---|---|---|
| direct proof attempt | `difficulty × (1 + failed attempts)`; 1 if the last proof was rejected only for fixable gaps | attempts < `max_direct_attempts` |
| planning round | `difficulty + 2 + 4 × rounds so far` | depth < `max_depth`, rounds < `max_expansions`, no open strategy |
| an existing strategy | its proof number | it is open |

The scheduler descends from the root along the cheapest options and hands out up to
`workers` tasks. Consequences of the cost model:

- A goal is first attempted directly. After one failure, planning is cheaper than a
  second blind attempt for anything non-trivial, *unless* the referees said the proof
  only has gaps, in which case repair comes first.
- Inside a strategy the glue is refereed before any subgoal is touched (a broken
  decomposition should cost one review, not a subtree), and subgoals are attacked
  hardest first, since one failure kills the strategy.
- Spare workers flow to the next-best strategy, so alternatives are explored in
  parallel as a portfolio. Ties go to the strategy its author was more confident in.
- A goal has at most one batch of tasks in flight, and is never declared dead while
  one is.

Budgets (`max_jobs`, `max_minutes`) pause a run; `overmind resume` continues it.

### Orchestrate first

With `orchestrate_first` (the default), the root and every goal of difficulty 4 or
more goes to the **orchestrator** before any proof attempt. The orchestrator is a
model in the planner role, told that its default is to split. It returns one decision:

- **decompose**: strategies, as above.
- **explore**: up to `max_explorations` subtasks (ideation, computation,
  counterexample search, lemma test), each a specific question. They run in
  parallel on different sub-agent models; each writes `findings.md`, which is stored
  as an unrefereed *finding* note on the goal. The orchestrator is then called again
  with the findings. A round that only explores does not use up a planning round;
  there are at most `max_explore_rounds` of them per goal.
- **direct**: the goal is routine; one worker gets it.

Once a goal has an open strategy, no blind attempt at the whole goal competes with
it; that returns as a fallback only if every strategy dies. Findings are leads, not
facts: nothing a sub-agent explores counts towards a proof until a prover proves it
and referees accept it.

## 4. Roles and what each may see

| Task | Role | Sees in `/work` | Returns |
|---|---|---|---|
| prove | prover | `GOAL.md`; on retries, the rejected proof and the referees' objections for *this* goal | `proof.md`, or `counterexample.md`, or "stuck" with insights |
| plan | planner (the orchestrator) | `GOAL.md`; hints, findings, insights, objections and dead strategies for this goal | a decision: strategies, exploration subtasks, or "direct" |
| explore | explorer | `GOAL.md` with one assigned question; hints and earlier findings | `findings.md` |
| verify | verifier | `GOAL.md`, the candidate `proof.md` / `counterexample.md`, the author's `artifacts/` | accept / reject with located issues |
| glue | verifier | `GOAL.md` with the subgoals listed as assumptions, the glue as `proof.md` | accept / reject |

Guarding against groupthink is done by construction, not by instruction:

- **Different models per goal.** `Overmind.pick` rotates each role's roster by the
  goal's sequence number and its attempt count, so sibling goals go to different
  models and a retry goes to a different model than the failure. A run or goal can
  restrict rosters (`--models prover=codex`).
- **A chosen team.** A run (or any goal) can name its orchestrator and its
  sub-agent models, each with a thinking effort where the model takes one. The
  orchestrator fills the planner role; sub-agents fill prover, verifier and explorer.
  Subgoals inherit the team.
- **Authors do not referee themselves.** Referees are drawn from models other than
  the author first. With `verifiers = 2` and two models configured, the second
  referee is necessarily the author's model in a fresh context; configure three
  models to remove that.
- **Unanimity.** A proof is accepted only if every referee accepts.
- **Independent planning.** Each planning round asks `planners` models separately;
  their proposals are interleaved so no single model's framing dominates.
- **Need-to-know context.** A subgoal's worker gets its statement, the inherited
  definitions, and only those sibling statements the planner declared it `uses`.
  It does not see the root theorem, the strategy, other subgoals, or any other
  worker's reasoning. Referees do not see who wrote a proof or how.

## 5. Isolation

Models run *outside* the jail, in the harness. Only their tool calls (`shell`,
`write_file`, `read_file`) run inside. A jail therefore holds no credentials and
needs no network.

Each task gets a fresh jail built with bubblewrap:

| Path in jail | Backed by | Access |
|---|---|---|
| `/work` | the task's workspace, checked out from a VFS snapshot | read-write |
| `/tmp`, `/home/agent` | empty per-task directories | read-write |
| `/usr`, `/bin`, `/lib*` | the host's system software | read-only |
| `/opt/lean`, `/opt/lean-packages`, `/opt/pylibs` | shared toolchains from config | read-only |
| `/etc` | a synthetic minimal `/etc` | read-only |
| everything else | not present | — |

New mount, PID, IPC, UTS, cgroup and network namespaces; cleared environment; the
host's home, `/tmp`, `/var`, `/run` and dotfolders do not exist inside. Toolchains
are shared read-only, so a 7 GB Mathlib build is mounted, not copied.

Two details that matter:

- File tools are executed by processes inside the jail, never by the harness
  opening paths, and snapshots record symlinks without following them. A symlink
  planted in a workspace cannot reach a host file.
- Known residue: `/proc/self/mountinfo` shows the host paths of the bind mounts
  (which reveals the host user name and jail id, no content). The CPU, memory and
  kernel are shared; there are timeouts but no cgroup memory limit yet.

## 6. Trust

Two levels, reported on every proved goal and folded to the root:

- **formal** — the goal has a Lean statement and a proof passed the harness's own
  kernel check. The harness wraps the model's file so that the statement is
  elaborated *before* any model-written code (model-defined notation or instances
  cannot change its meaning), proves `overmind_check_<nonce> : Goal := overmind_goal`,
  and requires a clean exit with no axioms beyond `propext`, `Classical.choice`,
  `Quot.sound`. The model's claim that "it compiles" is never used.
- **reviewed** — every referee model accepted. This is evidence, not proof: models
  miss errors, and a root labelled *reviewed* should be read as "a candidate proof
  that survived adversarial review", to be checked by a person or formalised.

Currently only user-supplied Lean statements are used (normally the root). A root
proved by decomposition is therefore *reviewed* even if it has a Lean statement,
because glue and subgoals are informal. See the roadmap.

## 7. Storage

Everything lives under `$OVERMIND_HOME` (default `~/.overmind`).

| Component | Module | What it is | Holds |
|---|---|---|---|
| Object store | `store/cas.py` | hashtable `sha256 → bytes`, one compressed file per object, atomic writes | file contents, directory trees, transcripts |
| Virtual filesystem | `store/vfs.py` | immutable Merkle trees over the object store; `write`/`mount`/`merge`/`diff` are pure functions on hashes; `checkout`/`commit` move between a tree and a directory | every workspace before and after every task |
| Document DB | `store/docdb.py` | NoSQL collections of JSON documents on SQLite (WAL), Mongo-style queries, JSON-path indexes | `runs`, `goals`, `strategies`, `attempts` |
| Hashtables | `store/docdb.py` `KV` | persistent namespaced key → JSON with atomic `setdefault` | the transposition table |
| Event log | `store/docdb.py` | append-only | everything that happened in a run |

A workspace is assembled virtually (no disk), checked out into the jail, and
committed when the task ends. Since snapshots are content-addressed, the exact
filesystem any worker saw or left behind can be re-read later (`overmind show`).

Concurrency: worker threads only run a model against a jail and write immutable
objects. All mutation of the tree and database happens on the main thread when a
batch completes, and a file lock allows one driver process per run. Killing the
process at any point leaves a consistent, resumable state.

## 8. Models

A backend implements one method, `complete(system, messages, tools) -> Reply`, over
a neutral message format.

- `openai_chat` — any OpenAI-compatible `/chat/completions` endpoint. Used for
  z.ai GLM; the key is read at call time from the env file named in the config.
- `codex` — the Responses endpoint used by the Codex CLI, authenticated by the
  CLI's ChatGPT login in `~/.codex/auth.json`. Read-only: it never refreshes or
  rewrites tokens, so it cannot invalidate the CLI's session.
- `mock` — a Python function, for tests.

Both real backends stream, with an idle timeout and retry, so a stalled connection
cannot hold a worker.

## 9. Operator commands and the web UI

A person steers a run through *commands*: hint, abandon, reopen, set (difficulty,
models), add_strategy, pause, stop. `Overmind.command` appends the command to a
`commands` collection. The run's driver applies pending commands on its own thread
at the top of each loop (it wakes at least once a second), so the single-writer rule
holds. If no driver holds the run's lock, the caller takes the lock and applies the
command itself.

`overmind serve` (`server.py`, `ui.html`) is a thin layer over this: a JSON API that
reads through read-only trees, writes only via commands, and can host drivers as
threads. The page polls a snapshot every two seconds. Hints are stored as notes on
one goal and reach only that goal's future provers and planners; a strategy added by
the operator goes through the same glue review as a model's.

## 10. Roadmap

1. **Formal subgoals and formal glue.** Let planners state subgoals in Lean and
   write glue as `theorem overmind_goal (h₁ : P₁) … : G`; the same checker then
   makes whole subtrees *formal*. Needs a faithfulness review of each
   autoformalised statement against its informal one.
2. **Resource limits** via cgroups (memory, CPU) per jail.
3. **More diversity**: a third model family, temperature/persona variation,
   N independent provers per goal with the referees choosing among them.
4. **Learning across runs**: a library of proved lemmas, retrievable by statement,
   offered to planners as available facts.
5. **Better cost model**: calibrate difficulty estimates from outcomes; UCB-style
   exploration between strategies.
