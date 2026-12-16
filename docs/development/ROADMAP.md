# Roadmap

The engine described in [the architecture docs](../architecture/overview.md) is
built and released — REST API, scheduler, transactional outbox, publisher,
worker, retries and dead-lettering, multi-tenancy, observability, SDK/CLI, and
the operational surface (the record lives in the repository CHANGELOG).
What follows is what could be built next, and what is deliberately *not*
planned. Anything listed here is unimplemented unless it says otherwise; the
companion list of [known limitations](../architecture/limitations.md) covers
what exists but is not proven.

## Next up

- **Cancellation over HTTP.** `request_cancellation` exists in the service
  layer and the run/task state machines already handle `CANCELLED`; only the
  endpoint and its tests are missing.
- **Alerting rules.** The observability profile ships Grafana dashboards and a
  Prometheus scrape, but no Alertmanager configuration. A starter rule set for
  the metrics that exist (`flowforge_dead_tasks`, queue depth, lease-reap rate)
  would make the profile operational out of the box.
- **Typed retry options for generated clients.** The publish API checks
  [per-task retry policies](../architecture/definitions.md#retry-policy).
  OpenAPI still describes `config` as free-form. Expose its optional `retry`
  object to code generators without restricting handler-specific settings.

## Later

- **PostgreSQL row-level security** as a second tenant boundary under the
  application-level scoping ([ADR-014](../adr/ADR-014-multi-tenancy-shared-schema.md)).
  Deferred because the application boundary is tested by a dedicated
  tenant-isolation suite, and RLS adds an operational class of bugs (role
  grants, policy drift across migrations) that a shared-schema deployment does
  not need on day one.
- **A 3.14 CI matrix entry and base image.** Django 5.2 supports 3.14 from
  5.2.8; the toolchain is verified on 3.13 and the extra matrix entry is worth
  adding once it is also what ships in the image.
- **PyPI publishing** for `flowforge-client` (and the engine package, if there
  is demand). The packages build and their wheels are checked in CI; publishing
  is a decision about maintenance responsibility, not a technical gap.
- **An async SDK client.** Deferred until a measured workload needs it; the
  interesting latency is the pipeline's, not the HTTP call's.

## Not planned

- **Exactly-once execution.** Not a roadmap item because it is not achievable
  across a crash; the [failure model](../architecture/failure-model.md) explains
  what is offered instead.
- **Running user-supplied Python in workers.** Workers run trusted, registered
  handlers. A sandboxed execution environment for arbitrary code is a different
  product with a different threat model.
