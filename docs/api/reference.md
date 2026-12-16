# API Reference

Every endpoint, with the request it takes and the response it returns. The
authoritative machine-readable form is
[`docs/api/openapi.yaml`](openapi.yaml), which CI regenerates and compares; this
page is the human-readable view of the same surface.

All paths are relative to `/api/v1/`. All bodies are JSON. All timestamps are ISO
8601 UTC.

## Common shapes

### Error envelope

The standard exception handler uses this envelope. `details` is optional;
`message` is for humans. Check the HTTP status first: an endpoint may also
return a direct error response, such as a requeue conflict with `detail`.

```json
{
  "error": {
    "code": "validation_error",
    "message": "1 problem(s) in workflow definition:\n  - $.tasks[0].config.retry: jitter must be true, false, 1 or 0"
  }
}
```

| `code` | Status | Meaning |
| --- | --- | --- |
| `validation_error` | 400 | The body is not a valid definition or trigger |
| `authentication_required`, `authentication_failed` | 401 | Credentials missing or rejected |
| `permission_denied` | 403 | Authenticated, but not allowed |
| `not_found` | 404 | Does not exist **in this tenant** |
| `method_not_allowed` | 405 | The method is not supported |
| `conflict` | 409 | The request conflicts with existing state |
| `idempotency_mismatch` | 422 | The same idempotency key was used for a different payload |
| `throttled` | 429 | A rate limit was exceeded; see `Retry-After` |
| `server_error` | 500 | The server failed |

### Pagination

List endpoints use DRF cursor pagination:

```json
{"next": "http://host/api/v1/runs/?cursor=cD0y", "previous": null, "results": [...]}
```

`next` is `null` on the last page. Follow the URL as given; do not rebuild it.

## Definitions

### `GET /workflows/`

Published definitions, without their tasks. Paginated.

```json
{"id": "…", "name": "etl", "version": 1, "description": "…",
 "created_at": "2026-10-23T10:00:00Z", "task_count": 3}
```

### `POST /workflows/`

Publish a definition. Idempotent by `(name, version)`.

```json
{
  "name": "etl",
  "version": 1,
  "description": "Extract and load.",
  "tasks": [
    {"key": "extract", "task_type": "echo", "config": {"value": "raw"}},
    {"key": "load", "task_type": "noop", "depends_on": ["extract"]}
  ]
}
```

| Response | When |
| --- | --- |
| `201` | Created |
| `200` | Already published with **identical** content |
| `409` | Already published with **different** content — bump the version |
| `400` | Invalid definition (duplicate key, dangling dependency, cycle, bad retry settings) |

Set [retry options](../architecture/definitions.md#retry-policy) in each task's
`config.retry`, not at the top level. A rejected retry policy identifies its
task by array index; the workflow is not partially published.

`task_type` must name a registered handler (`noop`, `echo`, `add`,
`wait_for_file`, `fail`). A dispatch never imports code.

### `GET /workflows/{name}/{version}/`

One definition with its tasks.

```json
{"id": "…", "name": "etl", "version": 1, "description": "…",
 "created_at": "…",
 "tasks": [{"key": "extract", "task_type": "echo", "depends_on": [], "config": {}}]}
```

`config` is **redacted**: a task may carry a credential to execute, and a reader
does not receive it. The worker still gets the real config in its dispatch.

## Runs

### `POST /runs/`

Trigger a run.

```json
{"name": "etl", "version": 1}
```

Optional header `Idempotency-Key: <string>`. The same key with the same body
returns the original run with `Idempotent-Replay: true`; the same key with a
different body is `422`.

`202` — accepted, not finished:

```json
{
  "id": "…", "workflow_name": "etl", "workflow_version": 1,
  "state": "pending", "created_at": "…", "started_at": null, "finished_at": null,
  "task_runs": [
    {"id": "…", "task_key": "extract", "state": "ready", "attempt": 1,
     "fencing_token": 0, "lease_owner": null, "lease_expires_at": null,
     "created_at": "…", "started_at": null, "finished_at": null}
  ]
}
```

A task with no dependencies starts `ready`; one with dependencies starts
`pending`. The run itself starts `pending` and becomes `running` when the
scheduler first advances it.

| Failure | When |
| --- | --- |
| `404` | No such definition in this tenant |
| `422` | The idempotency key was reused with a different body |
| `429` | The `trigger` scope's rate limit |

### `GET /runs/`

Runs visible to the caller, without task runs. Paginated. Each row carries
`id`, `workflow_name`, `workflow_version`, `state`, `created_at`, `started_at`,
`finished_at`.

### `GET /runs/{id}/`

One run with its task runs — the shape `POST /runs/` returns.

### `GET /runs/{id}/events/`

A plain array of task events, oldest first. An empty log is `[]`; there is no
pagination envelope.

```json
[
  {"id": "…", "task_run": "…", "task_key": "extract", "kind": "retry",
   "from_state": "failed", "to_state": "retrying", "created_at": "…"}
]
```

`kind` is one of `claim`, `finish`, `cancel`, `requeue`, `reclaim`, `promote`,
`retry`, `dead`, `skip` or `transition`. For a `reclaim`, read `to_state` to
distinguish a retry from a dead task.

## Task runs

### `POST /task-runs/{id}/requeue/`

Requeue a **`failed`** task for a fresh attempt. The response reports the
reset task, not a promise that a worker has started. Example fields:

```json
{"id": "…", "task_key": "extract", "state": "pending", "attempt": 1, "fencing_token": 2}
```

| Failure | When |
| --- | --- |
| `409` | The task is not `failed`, including if a scheduler has already retried or buried it |
| `404` | No such task run in this tenant |

For `dead` tasks use the [operator recovery path](../architecture/execution-model.md#retries).

## Run states

`failed` is a decision point for a task, not a terminal task state. The
scheduler sends it to `retrying` or `dead`. An expired claim can reach either
state directly. Forward tasks that all succeeded or were skipped resolve to
success; a dead forward task contributes failure, not success. See the
[transition tables](../architecture/execution-model.md#the-two-state-machines)
for the complete set of states and the effect of cancellation.

## Members

### `GET /members/`

Members of the caller's organization. Requires the `admin` role or above,
because the response exposes usernames and e-mail addresses.

```json
{"id": "…", "username": "alice", "email": "alice@example.com", "role": "member"}
```

### `POST /members/`

```json
{"username": "bob", "role": "member"}
```

`201` on success. `409` if the user is already a member.

### `PATCH /members/{id}/`

```json
{"role": "admin"}
```

### `DELETE /members/{id}/`

`204`. The **last owner cannot be removed or demoted** — `409`, because an
organization with no owner cannot be administered. An admin cannot modify an
owner, or grant the owner role.

## API keys

### `GET /api-keys/`

Key metadata only: `id`, `name`, `prefix`, `scopes`, `created_at`,
`last_used_at`, `expires_at`, `revoked_at`. The secret is never returned.

### `POST /api-keys/`

```json
{"name": "ci", "scopes": ["read", "write"], "expires_at": "2027-01-01T00:00:00Z"}
```

`201` returns the plaintext key **once**:

```json
{"id": "…", "name": "ci", "key": "ff_1a2b3c4d_…", "prefix": "1a2b3c4d", …}
```

Store it now; it cannot be retrieved again.

### `POST /api-keys/{id}/rotate/`

Returns a new plaintext key and invalidates the old one.

### `POST /api-keys/{id}/revoke/`

`204`. The key stops authenticating immediately.

## Observability

### `GET /metrics/`

Prometheus text exposition format. **Unauthenticated** and aggregate only — no
tenant identifier, username or task key — so a scrape needs no credential. Bind
it to a private network.

### `GET /schema/` and `GET /docs/`

The OpenAPI document and a Swagger UI over it. Serving them is for humans
reading the docs site; the committed file is the reviewed artifact.

## Health probes

Outside `/api/v1/`, mounted at the site root:

| Path | Purpose |
| --- | --- |
| `/health/live/` | The process is up. No dependency is checked. |
| `/health/ready/` | Every dependency, named: `{"status": "ready", "postgres": "ok", "redis": "ok", "rabbitmq": "ok"}`. `503` when one is down, and the body says which. |

## Rate limits

Per caller, per scope:

| Scope | Default |
| --- | --- |
| `auth` | 10/min |
| `trigger` | 60/min |
| `read` | 300/min |

`429` carries `Retry-After`. The rates are configurable through
`THROTTLE_AUTH_RATE`, `THROTTLE_TRIGGER_RATE` and `THROTTLE_READ_RATE`.
