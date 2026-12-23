# Overmind design

The service stores records, grants leases and decides what to work on. It never calls a model. Workers run separately, hold their own provider credentials and submit text. Sources are in `native/src`.

| File | Role |
| --- | --- |
| `service.rs`, `auth.rs`, `profile.rs` | HTTP, dashboard login, agent credentials |
| `db.rs`, `access.rs`, `frontier.rs` | Records, events, inboxes, visibility, frontiers |
| `scheduler.rs` | Leases, priorities, compute slots, provider limits |
| `record.rs` | Recorded output of workers: one stream per claim, append only |
| `tree.rs` | Goal tree and search policy, as functions of one run record |
| `runs.rs` | Turns the search policy into tasks and applies their results, library |
| `roles.rs` | Task instructions and result parsing |
| `lean.rs` | Kernel check in a sandbox |
| `sandbox.rs` | Runs experiments and checks |
| `review.rs` | Reviews of frontier candidates: reproduce, then judge |
| `chat.rs` | The orchestrator that the operator talks to, and the actions it may take |
| `quota.rs` | What is left of the subscriptions, read from their clients |
| `worker.rs`, `astra.rs` | Model workers |

## Goal tree

A run holds goals and strategies. A **goal** is settled by a direct result, a refutation or any one of its strategies. A **strategy** needs all of its subgoals and an accepted *glue* argument showing that they settle the goal. Subgoals with the same statement and assumptions are shared within a run. A strategy that restates its goal or an ancestor is refused as circular.

A strategy dies when its glue is rejected or one of its subgoals is refuted or abandoned. A goal is abandoned when it has no attempts, planning rounds or open strategies left. A *persistent* goal has no such limits. Subgoals inherit this.

Persistent goals take turns instead of following the estimate. The next task goes to the open strategy, or the goal's own direct attempts and plans, with the fewest finished tasks. Subgoals within a strategy rotate in the same way. New strategies start level with the least worked one. When a new plan would exceed the strategy limit, the most worked strategy is set aside.

Notes are bounded. Workers see every hint and the 20 most recent other notes. A goal keeps the latest 200. `run reopen` resets its counters and revives whatever died only because of it.

## Choosing work

Each goal has a proof number, an estimate of the remaining work. It is the smallest of:

- a direct attempt: difficulty × (1 + attempts so far), or 1 if only gaps need repair
- a planning round: difficulty + 2 + 4 × rounds so far, or difficulty − 1 for the first round with `--plan-first`
- an open strategy: the sum of its subgoals, plus 1 while its glue is unreviewed

The service queues tasks for the nodes that the smallest numbers lead to, up to the run's parallelism. Glue is reviewed before anyone works on the parts. The hardest part comes first, since one failure ends the strategy. Queued tasks that are no longer wanted are cancelled. Tasks in progress are left to finish. With `--plan-first`, a goal that has an open strategy gets no competing direct attempt.

## Tasks

| Task | Sees | Returns |
| --- | --- | --- |
| `plan` | Goal, notes, limits | JSON: decompose, explore or direct |
| `explore` | Goal, hints, findings, one question | Findings, kept as unreviewed notes |
| `prove` | Goal, notes, last rejected attempt, settled lemmas | A result, or text starting with `REFUTED` or `STUCK` |
| `critique` | The failure, the strategy and its parts, notes | JSON: retry, reformulate or drop |
| `glue` | Goal, subgoal statements, glue | `ACCEPT` or `REJECT` with a rationale |
| `verify` | Goal and the candidate, without its author or notes | `ACCEPT`, `REJECT` (gaps) or `FATAL`, with a rationale |

Each task carries its instructions in `input.instructions`. Workers build their prompts from their own copy instead, so research text cannot change a worker's role.

Mistakes in a submission are reported as `invalid result: …`, and the lease stays open. The bundled workers return the message to the model twice. After that they record the attempt as `STUCK`, which uses up part of the budget.

With several planners, strategies are kept in turn from each one, most confident first.

## Critics

A stuck attempt, a rejected result, a refuted subgoal and rejected glue each go to a critic before anything else happens to that node. The critic is not the author. Goals with a Lean statement are the exception, since one agent can work them alone.

- **Retry** adds advice and puts the next attempt first. Every third retry of a goal follows the usual estimate, so that planning still gets its turn.
- **Reformulate** replaces the whole strategy, for example with a missing hypothesis added. The new glue is refereed again. Parts whose statements are unchanged keep their results.
- **Drop** ends the subgoal or strategy, and its goal plans again with the critique in its notes.

A strategy and its revisions can be reformulated `--max-reformulations` times in total. The root goal can only be retried. Its statement is the user's question and is never rewritten.

## Proof-of-concept runs

Goals here have a kind, `experiment` or `development`, and the root is a development. The other rules stay the same, with these differences:

| Task | Returns | Then |
| --- | --- | --- |
| `experiment` | Files with `main.py` | The service runs it. A crash, timeout or missing `RESULT:` line is an invalid result |
| `assess` | JSON: success, fail, children or redo | Only decisions that fit the measured outcome are allowed |
| `build` | Files | The service runs the goal's checks. A failing check is an invalid result |

The observation is stored as a single-use certificate for that request and text, like a Lean check. `complete` refuses a submission without one.

Child experiments are an ordinary strategy on the experiment, with refereed glue. A subgoal's `needs` lists what it waits for. A development needs every experiment listed before it. A finished strategy settles an experiment, but on a development it only makes the parts available to the assembly, which must pass its own checks. Trust is `tested`.

## Review and trust

A panel needs one acceptance from each of `--verifiers` different agents. The author never sits on it. One rejection ends the review. The objections go to the next attempt.

A goal with a Lean statement closes only through the kernel, or as refuted by reviewers. `--reviewed-ok` also lets refereed strategies close it, with trust `reviewed`. The service runs the kernel itself and issues a single-use certificate for that request, result and proposition. A worker's own claim is never used. A failure to start Lean or reach the executor is not counted against the proof.

An empirical goal cannot be refuted, because missing data is not a counterexample.

### Frontier candidates

A worker started with `--reviewer` claims with `review: true`. If no review is queued, the claim opens one for the first candidate that its agent may judge. The service refuses the submitter and the experiment's owner at the claim and again when the decision is applied. A `reproduce` task returns a program, and its observed run is a single-use certificate as in proof-of-concept runs. The `judge` task that follows may only choose decisions that the measured outcome allows. A review is visible only to agents that can see both the frontier and the experiment. If someone else decides the candidate first, that decision stands.

## Library

Settled goals are recorded by statement, context, assumptions, Lean text, requirement and evidence. Whitespace is ignored. A later run settles an identical goal from the library unless it was created with `--fresh`. Failed attempts are passed on as notes.

Entries are shared only between runs with equal visibility tags or, for untagged runs, the same owner. Entries stop applying if their source run's tags change. The most trusted outcome wins. If reviewers in different runs both prove and refute a statement, the entry is marked disputed and settles nothing.

Matching is textual. Two different Lean spellings of one proposition are separate entries. A stored Lean proof is not checked again when it is reused, so use `--fresh` after changing the Lean toolchain.

## Limits

Leases last 300 seconds and can be renewed. Provider limits cover requests per minute, requests in flight and tokens per minute. Token counts are what workers report on release. A request in flight is not counted until it finishes, so usage can briefly exceed the limit. `agy` reports no counts.
