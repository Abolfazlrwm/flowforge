# FlowForge

<p align="center"><img src="assets/banner.png" alt="flowforge banner" width="100%"></p>

[![CI](https://github.com/Abolfazlrwm/flowforge/actions/workflows/ci.yml/badge.svg)](https://github.com/Abolfazlrwm/flowforge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Abolfazlrwm/flowforge?sort=semver)](https://github.com/Abolfazlrwm/flowforge/releases/latest)
[![Docs](https://img.shields.io/badge/docs-live-brightgreen)](https://abolfazlrwm.github.io/flowforge/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

<p align="center"><img src="assets/architecture.png" alt="flowforge execution architecture" width="88%"></p>

A distributed workflow orchestration engine for DAG-shaped jobs, built on
Django, PostgreSQL, RabbitMQ and Redis. FlowForge makes the *hard* parts of
distributed execution explicit — leases, fencing tokens, a transactional outbox
and at-least-once delivery — instead of hiding them behind a task decorator.

**Current release: [`v1.0.3`](https://github.com/Abolfazlrwm/flowforge/releases/latest).**
A workflow is described, validated, published, and triggered over HTTP; the
scheduler promotes dependency-satisfied tasks into a transactional outbox, the
publisher delivers them to RabbitMQ with publisher confirms, and a worker claims
each task run with a fencing token, runs a trusted handler, and writes the
durable outcome before acking. A failed task is retried with exponential backoff
and jitter, a task that exhausts its policy becomes `DEAD` and waits for an
operator, and [the failure model](docs/architecture/failure-model.md) maps every
failure mode to a test that proves the recovery. On top of that sit
multi-tenancy and RBAC, an append-only audit log, observability, a Python SDK
and CLI, and the operational surface: Kubernetes, backups with a restore drill
in CI, high availability, and a signed, SBOM'd supply chain.

## Why this exists

Most Python task queues make the happy path trivial and the failure path
invisible. When a worker is killed mid-task, when a broker drops a publish
confirmation, or when two schedulers race for the same row, a naive
`delay()`-and-forget design silently double-executes or loses work.

FlowForge is the boring, correct version: state machines with explicit
transition tables, conditional `UPDATE` transitions, leases with fencing tokens
so a resurrected worker cannot overwrite newer results, and a transactional
outbox so a database commit and a broker publish cannot disagree. The design is
written down before it is built — see
[`docs/architecture/`](docs/architecture/) and [`docs/adr/`](docs/adr/).

## Architecture

```mermaid
flowchart LR
    client["Client / SDK"] --> api["Django REST API"]
    api --> db[("PostgreSQL<br/>authoritative state")]
    sched["Scheduler"] --> db
    pub["Publisher"] --> db
    pub --> mq[("RabbitMQ<br/>task dispatch")]
    mq --> worker["Workers"]
    worker --> db
    worker --> redis[("Redis<br/>cache / results")]
    api --> redis
```

All boxes are wired. The scheduler never publishes directly — it writes a
transactional-outbox row in the same transaction that made the task dispatchable,
and the publisher talks to the broker. The worker claims the task run with a
fencing token, runs a trusted handler, writes the outcome, and only then acks; the
scheduler completes the workflow run when its tasks resolve.

## Design guarantees and limits

| Property | Target | Status |
|----------|--------|--------|
| Delivery semantics | **At-least-once**, never exactly-once | Verified end to end against RabbitMQ in CI |
| Duplicate suppression | Idempotent handlers + lease fencing tokens + outbox `dispatch_id` | Implemented |
| Publish/commit atomicity | Transactional outbox | Implemented and verified against a real broker in CI |
| Concurrent claiming | Conditional `UPDATE … WHERE state = ?` — the database decides the winner | Implemented |
| Stale-writer protection | Monotonic fencing token checked on write | Implemented |
| Lease recovery | Expired leases routed into the retry lifecycle, token bumped | Implemented |
| Failure visibility | Explicit `DEAD` state + manual requeue | Implemented |
| Bounded retries | Per-task policy, exponential backoff with full jitter, attempts counted | Implemented |

**Explicit non-goals:** exactly-once execution, arbitrary user-supplied Python
in workers, and running untrusted code. FlowForge will never claim exactly-once
delivery; the failure model documents why that is unachievable and what is
offered instead.

## Quickstart (60 seconds)

Requires Docker with Compose v2.20 or newer (`service_completed_successfully`
gates the application services on a one-shot migration container).

```bash
git clone https://github.com/Abolfazlrwm/flowforge.git
cd flowforge
docker compose up --build -d

# Both probes should answer:
curl -s http://localhost:8000/health/live/    # {"status": "alive", ...}
curl -s http://localhost:8000/health/ready/   # {"status": "ready", "checks": {...}}
```

The probes only prove the processes are up. Here is a full cycle through the
REST API — publish a three-task DAG, trigger it, and watch it reach `succeeded`
— which is what the `docker` CI job runs. The first command is a **dev/test
fixture** (`tests.e2e.provision`) that creates a staff user in the default
organization and writes its token; in production use your own user and token.

```bash
docker compose exec -T web python -m tests.e2e.provision e2e
TOKEN="$(docker compose exec -T web cat /tmp/e2e_token | tr -d '\r\n')"
BASE=http://localhost:8000/api/v1
AUTH="Authorization: Token $TOKEN"

# Publish a small DAG: seed -> sum -> done. Returns 201 and the stored definition.
curl -fsS -X POST "$BASE/workflows/" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"sample-e2e","version":1,"description":"The compose end-to-end sample.","tasks":[{"key":"seed","task_type":"echo","config":{"value":"hello"}},{"key":"sum","task_type":"add","depends_on":["seed"],"config":{"values":[1,2,3]}},{"key":"done","task_type":"noop","depends_on":["sum"]}]}' \
  -o /tmp/workflow.json

# Trigger it and poll until it finishes.
RUN_ID="$(curl -fsS -X POST "$BASE/runs/" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"sample-e2e","version":1}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
echo "triggered run $RUN_ID"
for attempt in $(seq 1 120); do
  STATE="$(curl -fsS "$BASE/runs/$RUN_ID/" -H "$AUTH" | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])')"
  echo "run $RUN_ID state=$STATE (attempt $attempt)"
  [ "$STATE" = "succeeded" ] && break
  sleep 1
done
```

A typical run spends a few polls in `pending` and `running` before it reaches
`succeeded` — the scheduler works on an interval, so a three-deep DAG is not
instant. The UUID and the attempt count vary per run.

Or run it locally without Docker. This path assumes PostgreSQL, Redis and
RabbitMQ are already reachable at the URLs in `.env.example` — it does not start
them for you, and `make db-up` starts only PostgreSQL. The Docker path above is
the one CI exercises end to end.

```bash
uv sync --locked --extra dev
cp .env.example .env
uv run python manage.py migrate
uv run python manage.py runserver
```

`make demo` performs the Docker path and asserts both probes.

## What is implemented

| Capability | State |
|------------|-------|
| Django 5.2 LTS project with split settings (`base`/`dev`/`test`/`prod`) | Done |
| PostgreSQL, Redis, RabbitMQ configuration via `django-environ` | Done |
| `SECRET_KEY` required whenever `DEBUG` is off | Done |
| Liveness probe `GET /health/live/` | Done |
| Readiness probe `GET /health/ready/` (PostgreSQL, Redis, RabbitMQ) | Done |
| Multi-stage Docker image, non-root user, healthcheck | Done |
| Docker Compose stack (db, redis, rabbitmq, one-shot migrate, web, scheduler, publisher, worker) | Done |
| CI: lint, format, mypy, migration check, tests, compose smoke test | Done |
| Dependency lock file (`uv.lock`) used by CI and the image | Done |
| State machines with validated transition tables, enforced at import time | Done |
| Atomic conditional-`UPDATE` transitions; a lost race returns `False`, not an error | Done |
| Leases with fencing tokens, so a resurrected worker's write matches zero rows | Done |
| UUID primary keys and six `CHECK` constraints mirroring the domain rules | Done |
| Workflow definitions as validated value objects, with a dependency graph | Done |
| Duplicate-key, unknown-dependency and cycle rejection (iterative detection) | Done |
| JSON Schema validation with JSONPath errors; versioned, lossless publishing | Done |
| REST API with cursor pagination, filtering and a single error envelope | Done |
| Token and JWT authentication; staff-only publishing; per-owner run reads | Done |
| Idempotent triggers via `Idempotency-Key`, backed by a unique index | Done |
| Committed OpenAPI document, with a CI job that fails on drift | Done |
| Scheduler: promotes dependency-satisfied tasks and starts the run | Done |
| Transactional outbox: one row per dispatch generation, in the same transaction | Done |
| Publisher: drains the outbox with `FOR UPDATE SKIP LOCKED` and publisher confirms | Done |
| Lease reaper: expired leases routed to `retrying` (or `dead`), fencing token bumped | Done |
| Worker: manual ack, prefetch, trusted handlers, lease + fencing, heartbeat | Done |
| Graceful SIGTERM: finish and ack the in-flight message before exiting | Done |
| Scheduler completes the run when its tasks resolve | Done |
| Per-task retry policy: exponential backoff with a cap and full jitter | Done |
| Dead-letter: `DEAD` is terminal; `manage.py requeue_dead` is the way back | Done |
| Handler results persisted in `TaskRun.result` | Done |
| Opt-in idempotency keys for handler replay | Done |
| Failure-injection tests (kill worker/scheduler, lost ack, broker and DB restart) | Done |
| Branching / fan-in, sandboxed expressions, cron triggers, run cancellation | Done |
| Transactional event log and manual re-run of a failed task | Done |
| Saga-style compensation tasks | Done |
| Per-organization scoping, roles (RBAC), memberships | Done |
| Hashed, scoped, expiring, rotatable API keys | Done |
| Append-only audit log protected by a database trigger | Done |
| Secret redaction and a STRIDE threat model | Done |
| Structured logging, correlation IDs, Prometheus metrics, OpenTelemetry traces | Done |
| Grafana dashboards and a Compose observability profile | Done |
| Measured benchmark (Locust) with a committed report | Done |
| Python SDK (`flowforge-client`) and a `flowforge` CLI | Done |
| End-to-end suite (REST, SDK, CLI) against the Compose stack | Done |
| Kubernetes Helm chart and static manifests, validated in CI | Done |
| Backup/restore runbook with a CI restore drill | Done |
| High-availability guidance for PostgreSQL and RabbitMQ | Done |
| CycloneDX SBOM, keyless cosign signing, digest-pinned base image | Done |

What is *not* implemented is on the roadmap: [ROADMAP.md](docs/development/ROADMAP.md)
for the planned work, [limitations.md](docs/architecture/limitations.md) for
what exists but is not proven.

## Deploying

- **Container image** — CI publishes `ghcr.io/abolfazlrwm/flowforge` as `main` and
  `main-<commit-sha>` on every push to `main`, signed keylessly with cosign and
  attested with build provenance. There is no per-version registry tag; pin the
  digest for a reproducible deploy.
- **[Docker Compose](docs/deployment/docker.md)** — the local/dev stack, and the
  same process layout the image ships.
- **[Kubernetes](docs/deployment/kubernetes.md)** — a Helm chart and rendered
  manifests for web/scheduler/publisher/worker, with liveness/readiness probes,
  resource requests and limits, a worker HPA and PodDisruptionBudget, a
  NetworkPolicy, and a non-root securityContext. Validated with `helm lint` and
  `kubeconform -strict` in CI.
- **[High availability](docs/deployment/ha.md)** — which processes scale out by
  construction, and where the real failure domains (PostgreSQL, RabbitMQ,
  Redis) are.
- **[Backup and restore](docs/deployment/backup-restore.md)** — `pg_dump`/PITR
  for PostgreSQL and definitions export for RabbitMQ, with a restore drill that
  runs in CI and proves a workflow still runs afterwards.
- **[Migrations](docs/deployment/migrations.md)** — a per-migration safety
  classification and the zero-downtime upgrade procedure.

## Known limitations

A few of the ones worth knowing before you deploy:

- **Clock skew is unverified.** Lease expiry and retry backoff assume a roughly
  synchronised clock; skew between hosts is not tested
  ([failure model](docs/architecture/failure-model.md)).
- **Multi-node HA is not tested in CI.** The four processes are safe to replicate
  (the database is the mutex), but PostgreSQL failover and a multi-node RabbitMQ
  cluster are operator-validated, not proven here
  ([HA guide](docs/deployment/ha.md)).
- **Idempotency keys are best-effort.** They reuse a stored result but do not
  serialise two concurrent executions of the same key
  ([failure model](docs/architecture/failure-model.md)).
- **The restore drill proves the procedure, not production scale.** It asserts
  identical row counts and runs a workflow against the restored database, but on
  tens of rows, not terabytes
  ([backup and restore](docs/deployment/backup-restore.md)).
- **The scheduler interval floors latency.** A run cannot finish faster than
  `dependency_depth × scheduler_interval`; the shipped 5 s default is why the
  benchmark's median is 20 s ([benchmarks](docs/development/BENCHMARKS.md)).
- **Kubernetes is validated by lint, not a cluster, in the required gate.**
  `helm lint` and `kubeconform -strict` run on every push; the kind end-to-end
  smoke test is manual-dispatch ([Kubernetes](docs/deployment/kubernetes.md)).

The full list lives in [limitations.md](docs/architecture/limitations.md).

## Development

```bash
make install      # uv sync --locked --extra dev
make check        # ruff check + ruff format --check + mypy + pytest
make test         # pytest tests/unit --cov
make demo         # docker compose up + assert both health probes
```

Without `make`:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy flowforge core api --ignore-missing-imports
uv run pytest tests/unit -v --cov
```

## Documentation

- [Architecture overview](docs/architecture/overview.md)
- [Data model](docs/architecture/data-model.md) · [Execution model](docs/architecture/execution-model.md) · [Workflow definitions](docs/architecture/definitions.md) · [Failure model](docs/architecture/failure-model.md) · [Known limitations](docs/architecture/limitations.md)
- [Threat model (STRIDE)](docs/security/threat-model.md)
- Deployment: [Docker](docs/deployment/docker.md) · [Kubernetes](docs/deployment/kubernetes.md) · [High availability](docs/deployment/ha.md) · [Backup and restore](docs/deployment/backup-restore.md) · [Migrations](docs/deployment/migrations.md) · [Observability](docs/deployment/observability.md)
- [Benchmarks](docs/development/BENCHMARKS.md)
- [Development setup](docs/development/setup.md)
- [Roadmap](docs/development/ROADMAP.md) · [Release procedure](docs/development/release.md)
- [Architecture decisions](docs/adr/)

The rendered documentation site is published from `main` at
<https://abolfazlrwm.github.io/flowforge/>.

## Benchmarks

A four-task diamond (`seed` → `left`/`right` → `combine`), 10 Locust users for
60 s, against the full Compose stack — PostgreSQL, RabbitMQ and all four
processes — on **one 4-vCPU GitHub Actions runner** (`AMD EPYC 9V74`, 15 GiB)
with the Django **development** server, not gunicorn:

| `SCHEDULER_INTERVAL` | Runs/s | Run end-to-end (median) | Failures |
|---|---|---|---|
| 5 s (shipped default) | 0.36 | 20 000 ms | 0 |
| 0.25 s | 2.54 | 3 500 ms | 0 |

Read the caveat, not just the numbers: the load generator, database, broker and
workers share one virtual machine, and `runserver` is single-threaded, so these
are a *floor* for separated hardware and a *pessimistic* latency, not a
production target. The 20 s figure is arithmetic, not engine overhead: a run
cannot finish faster than `dependency_depth × scheduler_interval`, and four
passes at 5 s is 20 s — which is why the 0.25 s row exists.

[`docs/development/BENCHMARKS.md`](docs/development/BENCHMARKS.md) carries the
full tables, the environment capture, the raw Locust CSVs, and the profiled
bottleneck that was fixed (5.00 → 4.00 queries per transition). The same
benchmark runs in CI as the `loadtest` job.

## Packaging and the name

**`flowforge-client` is not published to PyPI**, and neither is the engine.
Nothing is published under this project's name on PyPI or npm; install the client
from this repository instead (`pip install ./sdk`, or `uv pip install ./sdk`).

**The name is taken in several places.** `flow-forge` on PyPI belongs to an
unrelated project, `flowforge` on npm is held by another account, a commercial
product uses the name, and a prior funded company has since rebranded to
FlowFuse. The registry conflicts and the risk assessment are documented in
[ADR-009](docs/adr/ADR-009-project-name-evaluation.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Conventional Commits, tests for every
change, and `make check` before opening a PR.

## Security

See [SECURITY.md](SECURITY.md) for the disclosure process.

## License

Apache-2.0 — see [LICENSE](LICENSE).
