# ADR-007: Celery as Interim Task Infrastructure

**Date:** 2026-10-18
**Status:** Superseded on 2026-10-20 by [ADR-011](ADR-011-custom-scheduler-and-transactional-outbox.md)
**Supersedes:** None

## Context

The FlowForge specification calls for a custom Scheduler with the following
features:

- **Transactional outbox** to avoid dual-write problems between PostgreSQL
  and RabbitMQ.
- **Direct RabbitMQ delivery** using `pika` or `aio-pika`, giving full control
  over channel lifecycle, publisher confirms, and dead-letter exchange
  configuration.
- **Lease-based execution** where workers acquire time-bounded leases on tasks
  with fencing tokens to prevent split-brain execution.
- **Custom scheduler loop** that polls PostgreSQL for eligible tasks and
  publishes them to RabbitMQ.

At the time of this decision none of those components existed. Celery was
added as infrastructure to provide a working broker/worker stack so that
Docker Compose, CI, and the development environment could be exercised
end-to-end while the real engine was built.

## Decision

**Keep Celery for the first releases, then evaluate.** When the scheduler work
began, decide whether to:

1. **Replace Celery** with a custom scheduler + direct RabbitMQ delivery as
   specified in the original spec, or
2. **Augment Celery** by building the transactional outbox, lease management,
   and fencing tokens on top of Celery's worker model.

The evaluation would weigh:

- Whether Celery's abstraction model conflicts with lease-based execution.
- Whether direct RabbitMQ control is needed for publisher confirms and
  dead-letter routing.
- Whether the fencing token mechanism can be cleanly layered onto Celery
  task headers.

## Rationale

- Celery is the most mature Python task queue and integrates well with Django.
- It provided immediate value for Docker Compose and CI testing while the
  domain was still being built.
- The transactional outbox and lease management are domain concerns that
  can be layered on top of any delivery mechanism — they are not inherently
  incompatible with Celery.
- Removing Celery immediately would have meant shipping the foundation with no
  worker infrastructure at all, leaving the Docker Compose stack incomplete.

## Consequences

- For its lifetime, the `scheduler` and `worker` services in `compose.yaml`
  used Celery beat and Celery worker commands, and `CELERY_*` settings were
  present.
- The keep-or-replace question stayed open and was resolved by
  [ADR-011](ADR-011-custom-scheduler-and-transactional-outbox.md): Celery was
  removed in favour of the custom scheduler.

## Alternatives Considered

- **Remove Celery at once:** Would have left the foundation without any worker
  infrastructure. RabbitMQ would be in `compose.yaml` but unused. CI would have
  nothing to exercise. Rejected — the infrastructure provided value for
  testing.
- **Keep Celery but remove it from settings and compose:** Would mean Celery is
  installed but not wired. Rejected — provides no value and confuses
  contributors.
