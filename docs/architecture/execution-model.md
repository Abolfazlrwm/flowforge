# Execution Model

This document describes how a FlowForge run actually moves through time: the two
state machines, the protocol that makes transitions safe under concurrency, and
the exact guarantees each mechanism provides.

Related reading: [`data-model.md`](data-model.md) for the tables and constraints
these transitions write to.

---

## The two state machines

Both machines are defined as **data**, not as control flow, in
`core/domain/machines.py`. A `StateMachine` holds a table of `Transition`
dataclasses and validates it at import time — duplicate edges, edges out of a
terminal state, dead ends and cross-enum states all raise `ValueError` during test
collection rather than at runtime.

### WorkflowRun

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> running : start
    pending --> cancelled : cancel_before_start
    running --> succeeded : succeed
    running --> failed : fail
    running --> cancelled : cancel
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
```

Five edges, three terminal states. These are automatic transitions; an explicit
operator requeue can reset a failed parent run outside the machine.

| Transition | Source | Target | Requires lease |
| --- | --- | --- | --- |
| `start` | `pending` | `running` | no |
| `cancel_before_start` | `pending` | `cancelled` | no |
| `succeed` | `running` | `succeeded` | no |
| `fail` | `running` | `failed` | no |
| `cancel` | `running` | `cancelled` | no |

### TaskRun

```mermaid
stateDiagram-v2
    [*] --> pending
    [*] --> ready
    pending --> ready : dependencies_satisfied
    pending --> cancelled : cancel_pending
    pending --> skipped : skip_pending
    ready --> running : claim
    ready --> cancelled : cancel_ready
    ready --> skipped : skip_ready
    running --> succeeded : succeed
    running --> failed : fail
    running --> cancelled : cancel_running
    running --> retrying : reap_retry
    running --> dead : reap_dead
    failed --> retrying : schedule_retry
    failed --> dead : bury
    retrying --> ready : retry_ready
    succeeded --> [*]
    skipped --> [*]
    dead --> [*]
    cancelled --> [*]
```

A forward task without dependencies starts `ready`; one with dependencies starts
`pending`. The table has **14 transitions** and **four terminal states**:
`succeeded`, `skipped`, `dead` and `cancelled`. The arrows from and to `[*]`
mark initial and terminal states; they are not additional transitions.

| Transition | Source | Target | Requires lease |
| --- | --- | --- | --- |
| `dependencies_satisfied` | `pending` | `ready` | no |
| `cancel_pending` | `pending` | `cancelled` | no |
| `skip_pending` | `pending` | `skipped` | no |
| `claim` | `ready` | `running` | no — acquires the lease |
| `cancel_ready` | `ready` | `cancelled` | no |
| `skip_ready` | `ready` | `skipped` | no |
| `succeed` | `running` | `succeeded` | **yes** |
| `fail` | `running` | `failed` | **yes** |
| `cancel_running` | `running` | `cancelled` | **yes** |
| `reap_retry` | `running` | `retrying` | no — reaper only |
| `reap_dead` | `running` | `dead` | no — reaper only |
| `schedule_retry` | `failed` | `retrying` | no |
| `bury` | `failed` | `dead` | no |
| `retry_ready` | `retrying` | `ready` | no |

**Failure and expiry take different paths.** A worker reports `failed`. The
scheduler then chooses `retrying` or `dead`. If a worker disappears, the reaper
makes that choice directly from `running`. Neither path takes a shortcut back
to `ready`. Both spend an attempt and reuse the same row.

**Operator actions are separate.** `cancel_task_run` can also cancel a task
waiting in `retrying`. It clears the schedule and invalidates the old claim.
Manual requeue is an explicit reset, not an automatic edge out of `dead`.
See [Retries](#retries) for the two recovery paths.

---

## The transition protocol

Claims and finishes use a conditional `UPDATE`. This is the shape of the
claim predicate, not the complete set of fields written:

```python
TaskRun.objects.filter(pk=id, state="ready").update(state="running", ...) == 1
```

The database decides the winner. If two workers race, PostgreSQL serialises the
two `UPDATE`s on the row, the first matches `state = 'ready'` and changes it, and
the second's predicate no longer matches — it updates **zero rows**. The caller
learns it lost by the return value. The concrete claim API returns a new token
or `None`; a finish returns a boolean.

Operations that need to decide from stored values, such as reclaim and manual
requeue, instead select the row `FOR UPDATE` and change it in the same
transaction. The scheduler also locks a run while advancing it.

This is why the concurrency tests use `threading.Barrier` and not `sleep`: the
race is decided by row-level locking inside the database, so the test does not
need to widen a time window to provoke it. A `sleep`-based test would be both
slower and less reliable.

### The generic transition helpers

| Situation | Result |
| --- | --- |
| Transition is not in the table | `IllegalTransitionError` raised **before any SQL runs** |
| Transition is legal, this call won the race | `True` |
| Transition is legal, another writer got there first | `False` — **not** an error |
| Lease-requiring transition attempted via `transition_task_run` | `LeaseRequiredError`, pointing at `finish_task_run` |

The distinction between "illegal" and "lost the race" is the whole API. An
illegal transition is a bug in the caller and fails identically whether or not a
row exists. A lost race is normal operation under at-least-once delivery and must
not raise, or every duplicate message becomes a 500.

---

## Fencing tokens

A conditional `UPDATE` prevents two workers from claiming the same task
*simultaneously*. It does not prevent this:

1. Worker A claims task, gets token 3.
2. Worker A stalls — GC pause, VM freeze, network partition. Its lease expires.
3. The reaper consumes the attempt, moves the token to 4 and schedules a retry.
   Once it is due, Worker B claims it and gets token 5.
4. Worker A wakes up and writes its result.

Worker A's write is not simultaneous with anything. It is *stale*. State alone
would not stop it, because the row is `running` again and A's
`WHERE state = 'running'` would match.

The fencing token stops it: `fencing_token` is a monotonic integer incremented
**inside the same `UPDATE` that flips the state**. Worker A's write carries
`AND fencing_token = 3`, which matches nothing, so the write is discarded instead
of overwriting a newer attempt's result.

```mermaid
sequenceDiagram
    participant A as Worker A
    participant DB as PostgreSQL
    participant R as Reaper
    participant S as Scheduler
    participant B as Worker B

    A->>DB: Claim ready task
    DB-->>A: running, token 3
    Note over A: Stalls past lease expiry
    R->>DB: Lock expired running task, retry budget remains
    DB-->>R: retrying, token 4, lease cleared
    S->>DB: Promote when due
    DB-->>S: ready
    B->>DB: Claim ready task
    DB-->>B: running, token 5
    A->>DB: Finish with token 3
    DB-->>A: 0 rows, stale claim
    B->>DB: Finish with token 5
    DB-->>B: 1 row, result recorded
```

The token is read back inside the claim transaction. That is safe specifically
because the claim `UPDATE` has already taken the row lock and moved the row out of
`ready`, so no other claim can bump the token between the `UPDATE` and the read.

`fencing_token` is a `PositiveBigIntegerField`. Claims, reclaims, operator
cancellation and manual requeue can all advance it. It is not an attempt count.

---

## Leases

`lease_owner` names the worker and `lease_expires_at` bounds its claim. The
`taskrun_lease_iff_running` constraint requires a non-null expiry exactly while
the task is `running`. The reaper scans for running rows with an expiry
**strictly earlier** than its clock. An elapsed timestamp alone is not a new
claim: `reclaim_task_run` checks the state and deadline under a row lock.

A successful reclaim clears the lease and increments the token on **both**
outcomes. Only the reaper may use `reap_retry` or `reap_dead`; the generic
transition and worker finish paths refuse these edges. A late result cannot
replace a newer database outcome. Fencing cannot undo an external side effect
that already happened; handlers must account for replay.

---

## Retries

A scheduler pass reclaims expired leases, routes reported failures, promotes
due retries, then advances active runs. A retry reuses the task row, increments
`attempt` and sets `scheduled_at`. Only a `retrying` row has a schedule. The
promotion step clears it when the deadline is reached. The first `started_at`
survives later claims; retrying is not a new workflow run.

For a complete example with two retries and a final `dead` outcome, see
[Retry policy](definitions.md#retry-policy). An invalid legacy policy or an
unrepresentable deadline takes the same non-retrying path as an exhausted
budget. The scheduler logs `task_retry_unavailable` with the task run ID.

- **`failed`:** the [HTTP requeue endpoint](../api/reference.md#task-runs)
  accepts a task only while it is still in this state.
- **`dead`:** use the operator command `manage.py requeue_dead <task_run_id>`.
  First resolve the reason for failure. Requeueing does not change the policy.

Both manual paths reset the task to `pending`, attempt 1, and clear the previous
result, lease, finish time and schedule. A `failed` parent is reset to `pending`;
a successful or cancelled parent is not reopened.

---

## Deriving run state from task state

`derive_workflow_run_state` examines the forward task states in this order:

1. An empty set of tasks yields `pending`.
2. Any `cancelled` yields `cancelled`.
3. Any `failed` or `dead` yields `failed`.
4. All `succeeded` or `skipped` yields `succeeded`, including an all-skipped run.
5. Any remaining non-`pending` task yields `running`, including `ready` and `retrying`.
6. Otherwise the result is `pending`.

This is a snapshot, not an unconditional write to the workflow row. The
scheduler routes failures before advancing active runs. Compensation tasks are
not forward inputs to the fold; settlement can delay the final failure write.

---

## Purity of the domain layer

`core/domain/` imports no Django, and this is enforced rather than documented:

- `tests/unit/domain/test_no_framework_imports.py` walks the AST of every module
  in `core/domain/` and fails on any forbidden root (`django`, `rest_framework`,
  database and broker drivers, and the rest), including imports nested inside
  functions or `try/except ImportError` blocks.
- The same test re-imports each module in a subprocess with `django` blocked on
  `sys.meta_path`, so a transitive import cannot slip through the AST check.
- The scanner is itself tested against deliberately bad source, so it cannot
  silently stop detecting things.

The payoff is that state machines, entity invariants and derivation rules are
testable in microseconds with no database, and the rules survive a change of
persistence layer or framework.

---

## Delivery guarantees (verified against RabbitMQ)

The publisher's guarantees are broker semantics, so they are tested against a real
RabbitMQ in CI (`tests/integration/test_rabbit_publisher.py`,
`REQUIRE_RABBITMQ=1`), not against a fake:

- **Publisher confirms.** A row is marked delivered only after the broker
  acknowledges the publish. A confirmed message is on a bound queue with the exact
  payload (`dispatch_id`, `task_run_id`, `task_key`, `fencing_token`).
- **Mandatory routing.** Publishing uses `mandatory=True`; an unroutable message
  (no queue bound) is returned and raises, so the outbox row stays pending instead
  of being marked delivered into the void.
- **Outage.** If the broker is unreachable, the sweep's transaction rolls back and
  every row stays pending; once the broker returns, a later sweep drains them,
  exactly once each.
- **Crash window.** A row committed before any publish is delivered by a fresh
  publisher — the outbox, not the publish, is the source of truth.
- **No duplicate publish.** Two publishers running in parallel divide the pending
  rows with `FOR UPDATE SKIP LOCKED`; each row is published by exactly one.

What is **not** claimed: exactly-once *delivery*. The broker is at-least-once, so a
redelivery is possible — for example, a publisher that crashes after the broker ack
but before `mark_published` commits will publish the same row again. The worker's
claim-based de-duplication is what makes that redelivery harmless.

### The dispatch queue is a quorum queue

The queue is declared with `x-queue-type: quorum`
(`core.broker_rabbit.DISPATCH_QUEUE_ARGUMENTS`), not as a classic durable queue.

The difference is what a *confirm* means. A classic durable queue can acknowledge a
message it has not yet flushed to disk, so an abrupt broker death (power loss,
`SIGKILL`, OOM kill) can lose a message the publisher was told was safe. A quorum
queue writes through a Raft log and fsyncs **before** confirming, so a confirmed
publish is durable by construction.

**Single-node caveat.** With one broker, a quorum queue gives crash-safe
durability, not high availability: there is no replica to fail over to, and the
queue is unavailable while the node is down. Replication needs a three-node cluster
and is out of scope for this phase.

**Migration: a queue's type cannot be changed in place.** Declaring an existing
classic queue with `x-queue-type: quorum` fails with `PRECONDITION_FAILED` (406),
and `declare_dispatch_queue` raises `QueueTypeMismatchError` carrying the
procedure rather than retrying forever. To migrate a running deployment:

1. Stop the worker and the publisher. The scheduler may keep running — it only
   writes outbox rows, which are the durable record.
2. Wait for the queue to drain, or accept the loss of unacked dispatches: the
   outbox still holds every row that was not confirmed, and it republishes them.
   Rows already confirmed but unacked are the only ones at risk, and their tasks
   are recovered by the lease reaper after it expires.
3. Delete the queue: `rabbitmqctl delete_queue flowforge.tasks`, or the management
   UI (`http://localhost:15672`, user `flowforge`).
4. Start the worker. It redeclares the queue as a quorum queue and binds it.
5. Start the publisher. Any row that was pending is delivered normally.

Doing this while the queue is non-empty is safe for *unconfirmed* rows (they are
still in the outbox) and lossy for *unacked* ones, which is why step 2 is a
decision rather than a formality.

## The worker

The worker is the process that *executes*. It consumes a dispatch, claims the task
run (READY→RUNNING, bumping the fencing token), runs a trusted handler, writes the
durable outcome, and only then acks.

**Manual ack, prefetch 1.** The channel uses `auto_ack=False` and
`basic_qos(prefetch_count=1)`, so a worker holds at most one unacked message. A
crash loses at most that one, and the broker redelivers it.

**Ack after the durable outcome.** `finish_task_run` is a committed `UPDATE`; the
ack follows it. If the write fails, the message is nacked for requeue — never
acked — so a redelivery re-attempts it.

**Trusted handlers only.** The message carries a `task_type`; the worker looks it
up in an in-process registry (`core/worker/registry.py`). Nothing in the message is
imported or executed as code. An unknown type fails the task rather than loading
anything.

**Fencing.** The claim returns the new token; `finish_task_run` requires it. A
worker whose lease was reaped writes zero rows, so a resurrected worker cannot
overwrite a newer attempt. A duplicate delivery is acked without re-executing,
because the claim only matches a READY row.

**Heartbeat.** While the handler runs, a background thread calls `renew_lease`
every `lease_seconds / 3`. If the lease was already lost (the token moved), the
renewal stops and the eventual finish is correctly rejected as stale.

**Graceful shutdown.** SIGTERM/SIGINT stop consumption after the in-flight message
is finished and acked; unacked messages are redelivered. With `prefetch=1` the
in-flight set is one message. The same signal also interrupts a reconnect wait, so
a shutdown during an outage does not block for the backoff.

**Reconnection.** `Worker.run()` is a loop, not a single `start_consuming()` call.
When the connection drops — broker restart, network partition, idle timeout — the
loop backs off exponentially (with jitter) and re-establishes the connection,
channel, queue declaration and consumer. No process restart is required, and the
backoff is capped at 30s.

The subtle part is the in-flight message. If the connection dies after the handler
ran but before the ack, the worker does **not** treat the message as done: the ack
raises, the connection is torn down, and the broker requeues the message. The task
row may already be terminal, in which case a duplicate cannot claim it. If a
worker died before recording an outcome, the expired lease consumes an attempt
and the retry policy decides whether execution can resume.

A queue-type mismatch is the one error this loop does **not** retry: it raises
`QueueTypeMismatchError` immediately, because no amount of reconnecting will turn a
classic queue into a quorum queue.

**What is not claimed.** The worker is at-least-once: a crash between the DB commit
and the ack can redeliver the message. The claim and the fencing token make the
redelivery harmless, not impossible. Handler return values are persisted
(`TaskRun.result`) but only on success; a handler whose side effect is not
idempotent can replay it, which is why `idempotency_key` exists and why the
registry is trusted-only.

## What is not here yet

Listed so the boundary is explicit rather than inferred:

- **No transaction across the whole scheduler pass.** Advancing a run and
  routing a batch of failures use separate transactions.
- **No HA for the queue.** A quorum queue on one node is crash-safe, not
  failover-capable; see the caveat above.
- **No separate result per attempt.** The event log records transitions; the
  task row holds the current attempt and result, not a result archive.
