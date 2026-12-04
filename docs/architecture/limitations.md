# Known limitations

These are the limits that are actually known — each one was checked against the
code and the tests, not guessed. They are stated so that nobody has to discover
them in production, and each links to where the detail lives. The failure model
maps the failure modes that *are* covered to the tests that prove them; this page
is the complement: everything the design does not claim.

## Architecture

1. **Idempotency keys are best-effort, not a lock.** A dispatch whose key already
   has a `SUCCEEDED` result reuses it, but two concurrent executions of the same
   key can both run. At-least-once delivery is the contract
   ([failure model](failure-model.md)).
2. **Readiness checks are not exhaustive.** RabbitMQ uses a real AMQP
   open/close, Redis a cache round-trip, PostgreSQL `SELECT 1`; none asserts the
   broker's vhost or permissions beyond a successful handshake.
3. **`make demo` probes health, not a workflow.** The e2e run is
   `manage.py sample_run` and the REST API flow in the compose CI job.
4. **`publish_definition` does not serialize concurrent first-publishes.**
   `select_for_update()` cannot lock a row that does not exist; the unique
   constraint picks a winner and the loser sees `IntegrityError`. The database
   stays correct; the caller retries.
5. **The MkDocs build does not validate Mermaid syntax.** A wrong diagram renders
   as an error box and passes `mkdocs build --strict`.
6. **PostgreSQL RLS is not used.** Application-level scoping is the tenant
   boundary ([ADR-014](../adr/ADR-014-multi-tenancy-shared-schema.md)); RLS is a
   possible follow-up.
7. **Staff is a cross-tenant read bypass.** Intentional and narrow; an API key
   never inherits it.
8. **The audit log is not tamper-evident against a database owner.** The trigger
   blocks `UPDATE`/`DELETE` through SQL, but a superuser can drop it.
9. **Secret redaction is key-name based.** A secret under an innocuous key is not
   redacted unless the mapping declares `secret: true`.
10. **Throttling is per-process.** A distributed deployment needs a shared cache;
    the test suite uses a local cache.

## Tooling and deployment

11. **The base image is pinned by digest.** `python:3.13-slim` is referenced by
    digest, so it cannot drift between builds. The trade is deliberate and
    documented: the image stops receiving updates by itself, and Dependabot
    opens a PR when the digest moves; until that merges, the image is exactly
    the one reviewed.
12. **The container-level suites run only in CI.** Everything that needs a
    container runtime (compose e2e, failure injection, the restore drill) has no
    local Docker daemon to lean on, so it is exercised in CI and not locally.
13. **Coverage is a line count.** The gate is 80%; the exact number is reported
    by CI and is not repeated here, because a number in prose goes stale.
14. **Pre-commit hooks use `language: system`**, so they depend on the local
    environment.
15. **Compose bind-mounts the source over `/app`**, hiding the image's
    `staticfiles/` output. Harmless with `DEBUG=True`, wrong for a
    production-like run.
16. **The migration gate needs Docker Compose v2.20+** for
    `service_completed_successfully`; the stack is not gated on the Compose
    version.
17. **The name "FlowForge" is conflicted** — npm reserves it, PyPI's
    `flow-forge` belongs to an unrelated project, and a prior funded company now
    operates as FlowFuse. The name was kept with the conflicts documented
    ([ADR-009](../adr/ADR-009-project-name-evaluation.md)).

## Dependencies

18. **Python stays at 3.13 in CI and the image.** Django 5.2 supports 3.14 only
    from 5.2.8; a 3.14 CI matrix entry and a matching base image are not in
    place.
19. **redis-py stays below 6.** The cache backend is verified against 5.x before
    a major bump.

## Observability

20. **No alerting rules.** The compose profile ships a dashboard, not an
    Alertmanager configuration. Alert thresholds depend on what a deployment
    considers normal, which is an operator decision.
21. **Trace export needs one environment variable.**
    `OTEL_EXPORTER_OTLP_ENDPOINT` is empty by default; an endpoint that is
    always set makes the plain stack log a failed export every batch interval
    against a collector that is not running.
22. **The collector exports to its debug sink.** Point the `otlp` exporter in
    `deploy/observability/otel-collector-config.yaml` at a real backend to keep
    spans ([observability](../deployment/observability.md)).
23. **Histogram buckets are fixed in code.** A quantile between two bucket
    boundaries is interpolated by Prometheus, not measured.
24. **The load-test numbers come from CI hardware.** Load generator, database,
    broker and workers share one 4-vCPU VM, and the web process is Django's
    `runserver`. The figures in [BENCHMARKS.md](../development/BENCHMARKS.md)
    are a floor.
25. **`load_definition` is re-queried on every scheduler pass.** It is ~19% of
    `schedule_once` in a profile. Caching it would remove a deliberate
    re-validation of the stored rows, so it was left alone; this is a known,
    measured cost rather than an oversight.
26. **`SCHEDULER_INTERVAL` sets a floor on run latency.** A run cannot finish
    faster than `dependency_depth × interval`. The default 5 s means a
    four-task diamond takes ~20 s even when the engine is idle
    ([benchmarks](../development/BENCHMARKS.md)).

## Client

27. **`flowforge-client` is not published to PyPI.** The package builds and its
    wheel is checked in CI, but publishing is a release decision that has not
    been taken. Install it from the repository (`pip install ./sdk`) until it is.
28. **The SDK has no async client.** The interesting latency is the pipeline's,
    not the HTTP call's; a second implementation would have to be kept in step
    for no measured benefit.
29. **The SDK does not validate definitions locally.** The server owns the
    schema; validating twice would create two sources of truth that can
    disagree.
30. **The client has no cancellation call**, because the API has no cancellation
    endpoint. `request_cancellation` exists in the service layer and is not
    exposed over HTTP yet.
31. **The CLI has no `publish` subcommand.** A workflow definition is a
    structured document, not a flag; publishing from a shell heredoc is worse
    than from Python or the API ([CLI reference](../cli.md)).

## Operations

32. **High availability is guidance, not a tested topology.**
    [docs/deployment/ha.md](../deployment/ha.md) argues that the four
    application processes are safe to run as multiple replicas (the database is
    the mutex), but a genuinely multi-replica deployment, PostgreSQL
    streaming-replication failover, and a multi-node RabbitMQ cluster are not
    stood up in CI. Validate them on your own infrastructure.
33. **The restore drill proves the procedure, not production volume.** It runs
    on every CI run and asserts identical row counts across all eleven tenant
    tables, then executes a workflow against the restored database — but on a
    database with tens of rows. Dump/restore *correctness* is proven; runtime
    against terabytes is not measured
    ([backup and restore](../deployment/backup-restore.md)).
34. **Clock skew is unverified.** Lease expiry and retry backoff assume a
    roughly synchronised clock; skew between hosts is not tested.
35. **Kubernetes is validated by lint, not by a cluster, in the required gate.**
    `helm lint` and `kubeconform -strict` run on every push; the kind
    end-to-end smoke test (`scripts/kind-e2e.sh`, `k8s-e2e.yml`) is
    manual-dispatch and intentionally not in the required gate
    ([Kubernetes](../deployment/kubernetes.md)).
