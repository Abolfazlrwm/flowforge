"""The worker's per-message logic, without a broker.

The consumer loop needs RabbitMQ; ``Worker.process`` is the part that decides what
happens to a message and is tested here with fake ack/nack callbacks and a real
(SQLite) task run.
"""

from __future__ import annotations

import logging
import socket
import threading
from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pika
import pytest
from core.broker_rabbit import QueueTypeMismatchError
from core.domain.states import TaskRunState
from core.models import Organization, Task, TaskRun, Workflow, WorkflowRun
from core.observability import context as obs_context
from core.observability import tracing
from core.repositories.transitions import (
    claim_task_run,
    finish_task_run,
    promote_due_retries,
    reclaim_task_run,
)
from core.worker.consumer import Worker, describe_broker_error
from core.worker.registry import handlers, register, resolve
from django.db import DatabaseError
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tests.conftest import NOW

pytestmark = pytest.mark.django_db

_CALLS: list[str] = []
_SLOW_STARTED = threading.Event()
_SLOW_RELEASE = threading.Event()
_RENEWED = threading.Event()


def _record(config: Mapping[str, Any]) -> None:
    _CALLS.append(str(config.get("tag")))


def _boom(_config: Mapping[str, Any]) -> None:
    raise RuntimeError("handler exploded")


def _slow(_config: Mapping[str, Any]) -> None:
    _SLOW_STARTED.set()
    _SLOW_RELEASE.wait(timeout=5)


register("test.record", _record)
register("test.boom", _boom)
register("test.slow", _slow)


@pytest.fixture(autouse=True)
def _reset_state() -> None:
    _CALLS.clear()
    _SLOW_STARTED.clear()
    _SLOW_RELEASE.clear()
    _RENEWED.clear()


def _payload(
    task_run: TaskRun, *, task_type: str, config: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "dispatch_id": "d1",
        "task_run_id": str(task_run.id),
        "task_type": task_type,
        "config": config or {},
        "fencing_token": task_run.fencing_token,
    }


def _worker(lease_seconds: int = 30) -> Worker:
    return Worker(url="fake://", lease_seconds=lease_seconds, worker_id="w1")


def test_success_finishes_succeeded_and_acks(task_run: TaskRun) -> None:
    """A handler that returns leaves the task SUCCEEDED and the message acked."""
    acks: list[bool] = []
    nacks: list[bool] = []

    _worker().process(
        _payload(task_run, task_type="test.record", config={"tag": "x"}),
        ack=lambda: acks.append(True),
        nack=nacks.append,
    )

    task_run.refresh_from_db()
    assert task_run.state == TaskRunState.SUCCEEDED.value
    assert _CALLS == ["x"]
    assert acks == [True]
    assert nacks == []


def test_duplicate_delivery_runs_the_handler_once(task_run: TaskRun) -> None:
    """A redelivered message for a finished task is acked without re-executing."""
    worker = _worker()
    payload = _payload(task_run, task_type="test.record", config={"tag": "x"})
    acks: list[bool] = []

    worker.process(payload, ack=lambda: acks.append(True), nack=lambda _requeue: None)
    worker.process(payload, ack=lambda: acks.append(True), nack=lambda _requeue: None)

    assert _CALLS == ["x"]
    assert len(acks) == 2


def test_handler_exception_finishes_failed_and_acks(task_run: TaskRun) -> None:
    """A raising handler fails the task; the message is still acked."""
    acks: list[bool] = []

    _worker().process(
        _payload(task_run, task_type="test.boom"),
        ack=lambda: acks.append(True),
        nack=lambda _requeue: None,
    )

    task_run.refresh_from_db()
    assert task_run.state == TaskRunState.FAILED.value
    assert acks == [True]


def test_unknown_task_type_fails_without_running_code(task_run: TaskRun) -> None:
    """An unregistered task_type fails the task; nothing is imported or executed."""
    acks: list[bool] = []

    _worker().process(
        _payload(task_run, task_type="not.registered"),
        ack=lambda: acks.append(True),
        nack=lambda _requeue: None,
    )

    task_run.refresh_from_db()
    assert task_run.state == TaskRunState.FAILED.value
    assert acks == [True]


def test_finish_failure_nacks_for_requeue(task_run: TaskRun) -> None:
    """If the durable write fails, the message is nacked for redelivery, not acked."""
    acks: list[bool] = []
    nacks: list[bool] = []

    with patch("core.worker.consumer.finish_task_run", side_effect=RuntimeError("db down")):
        _worker().process(
            _payload(task_run, task_type="test.record", config={"tag": "x"}),
            ack=lambda: acks.append(True),
            nack=nacks.append,
        )

    assert acks == []
    assert nacks == [True]


def test_stale_finish_is_acked(task_run: TaskRun) -> None:
    """A finish rejected as stale (token mismatch) is acked, not retried forever."""
    acks: list[bool] = []
    nacks: list[bool] = []

    with patch("core.worker.consumer.finish_task_run", return_value=False):
        _worker().process(
            _payload(task_run, task_type="test.record", config={"tag": "x"}),
            ack=lambda: acks.append(True),
            nack=nacks.append,
        )

    assert acks == [True]
    assert nacks == []


def test_killed_worker_result_is_rejected_after_a_reap(task_run: TaskRun) -> None:
    """A worker whose lease was reaped cannot overwrite the new generation's result.

    Worker A claims (token 1), its lease expires, the reaper reclaims it (token 2)
    and routes it into ``RETRYING``. Once the backoff elapses the scheduler promotes
    it to ``READY`` and worker B claims (token 3) and finishes. A's late write with
    token 1 matches zero rows, so the new result stands.
    """
    token_a = claim_task_run(
        task_run_id=task_run.id, worker_id="worker-a", lease_seconds=30, now=NOW
    )
    assert token_a == 1
    TaskRun.objects.filter(pk=task_run.id).update(lease_expires_at=NOW - timedelta(seconds=1))
    assert reclaim_task_run(task_run_id=task_run.id, now=NOW + timedelta(seconds=1))

    # The reaper consumed A's attempt and scheduled a retry; the scheduler makes
    # it dispatchable again once the backoff has elapsed.
    assert promote_due_retries(now=NOW + timedelta(seconds=10)) == 1
    token_b = claim_task_run(
        task_run_id=task_run.id,
        worker_id="worker-b",
        lease_seconds=30,
        now=NOW + timedelta(seconds=11),
    )
    assert token_b == 3

    # The killed worker's write is discarded; the live worker's write is recorded.
    assert (
        finish_task_run(
            task_run_id=task_run.id,
            target=TaskRunState.SUCCEEDED,
            fencing_token=token_a,
            now=NOW + timedelta(seconds=3),
        )
        is False
    )
    assert finish_task_run(
        task_run_id=task_run.id,
        target=TaskRunState.SUCCEEDED,
        fencing_token=token_b,
        now=NOW + timedelta(seconds=3),
    )


def test_malformed_payload_is_dropped(task_run: TaskRun) -> None:
    """A message with no task id can never succeed; it is dropped, not requeued."""
    nacks: list[bool] = []

    _worker().process(
        {"task_type": "test.record"},
        ack=lambda: None,
        nack=nacks.append,
    )

    assert nacks == [False]


@pytest.mark.django_db(transaction=True)
def test_heartbeat_renews_the_lease_while_the_handler_runs(task_run: TaskRun) -> None:
    """The heartbeat extends the lease on an interval while a slow handler runs."""
    renewals: list[int] = []

    def fake_renew(**kwargs: Any) -> bool:
        renewals.append(kwargs["fencing_token"])
        _RENEWED.set()
        return True

    worker = _worker(lease_seconds=3)  # heartbeat interval = 1s
    with patch("core.worker.consumer.renew_lease", side_effect=fake_renew):
        thread = threading.Thread(
            target=lambda: worker.process(
                _payload(task_run, task_type="test.slow"),
                ack=lambda: None,
                nack=lambda _requeue: None,
            )
        )
        thread.start()
        assert _SLOW_STARTED.wait(timeout=5)
        assert _RENEWED.wait(timeout=5)  # event-based; no fixed sleep
        _SLOW_RELEASE.set()
        thread.join(timeout=10)

    assert renewals
    task_run.refresh_from_db()
    assert task_run.state == TaskRunState.SUCCEEDED.value


def test_registry_rejects_blank_and_duplicate() -> None:
    """Registration is explicit: blank and duplicate types are errors, not overrides."""
    with pytest.raises(ValueError):
        register("", _record)
    with pytest.raises(ValueError):
        register("test.record", _record)


def test_registry_resolves_only_registered() -> None:
    """Only registered handlers resolve; anything else is None (trusted-only)."""
    assert resolve("test.record") is _record
    assert resolve("does.not.exist") is None
    assert "test.record" in handlers()


def _returns(config: Mapping[str, Any]) -> dict[str, Any]:
    """A handler with a durable return value, so result persistence is observable."""
    return {"echo": config.get("tag"), "ok": True}


register("test.returns", _returns)


def test_a_successful_handler_result_is_persisted(task_run: TaskRun) -> None:
    """The handler's return value is the task's output; dropping it loses the work."""
    _worker().process(
        _payload(task_run, task_type="test.returns", config={"tag": "x"}),
        ack=lambda: None,
        nack=lambda _requeue: None,
    )

    task_run.refresh_from_db()
    assert task_run.state == TaskRunState.SUCCEEDED.value
    assert task_run.result == {"echo": "x", "ok": True}


def test_a_failed_handler_persists_no_result(task_run: TaskRun) -> None:
    """A failed attempt has no output; the next attempt must start clean."""
    _worker().process(
        _payload(task_run, task_type="test.boom"),
        ack=lambda: None,
        nack=lambda _requeue: None,
    )

    task_run.refresh_from_db()
    assert task_run.state == TaskRunState.FAILED.value
    assert task_run.result is None


def test_an_idempotent_dispatch_reuses_a_prior_result(
    task_run: TaskRun, workflow_run: WorkflowRun
) -> None:
    """A second task run with the same key must not execute the handler again.

    This is what makes a redelivered or re-dispatched idempotent task safe: the
    side effect happened once, and the second execution returns the first one's
    recorded output instead of repeating it.
    """
    prior = TaskRun.objects.create(
        workflow_run=WorkflowRun.objects.create(
            workflow=workflow_run.workflow, organization=workflow_run.organization
        ),
        organization=workflow_run.organization,
        task=task_run.task,
        state=TaskRunState.SUCCEEDED.value,
        idempotency_key="shared-key",
        result={"echo": "first"},
    )
    TaskRun.objects.filter(pk=task_run.pk).update(idempotency_key="shared-key")
    task_run.refresh_from_db()

    payload = _payload(task_run, task_type="test.returns", config={"tag": "x"})
    payload["idempotency_key"] = "shared-key"

    _worker().process(payload, ack=lambda: None, nack=lambda _requeue: None)

    task_run.refresh_from_db()
    assert _CALLS == []  # the handler did not run a second time
    assert task_run.state == TaskRunState.SUCCEEDED.value
    assert task_run.result == prior.result


@pytest.mark.parametrize("legacy", [False, True], ids=["different-tenant", "unscoped"])
def test_result_reuse_requires_a_tenant_namespace(task_run: TaskRun, legacy: bool) -> None:
    """Separate organizations and unscoped historical rows have independent results."""
    other = None if legacy else Organization.objects.create(name="Second", slug="second")
    workflow = Workflow.objects.create(organization=other, name="etl", version=1)
    TaskRun.objects.create(
        organization=other,
        workflow_run=WorkflowRun.objects.create(workflow=workflow, organization=other),
        task=Task.objects.create(workflow=workflow, key="extract", task_type="test.returns"),
        state=TaskRunState.SUCCEEDED.value,
        idempotency_key="operation",
        result={"echo": "prior"},
    )
    TaskRun.objects.filter(pk=task_run.pk).update(idempotency_key="operation")
    payload = _payload(task_run, task_type="test.returns", config={"tag": "new"})
    payload["idempotency_key"] = "operation"
    _worker().process(payload, ack=lambda: None, nack=lambda _requeue: None)
    task_run.refresh_from_db()
    assert task_run.result == {"echo": "new", "ok": True}


def test_a_dispatch_without_an_idempotency_key_always_executes(task_run: TaskRun) -> None:
    """A non-idempotent task must run even when a look-alike result exists."""
    TaskRun.objects.create(
        workflow_run=WorkflowRun.objects.create(workflow=task_run.workflow_run.workflow),
        task=task_run.task,
        state=TaskRunState.SUCCEEDED.value,
        idempotency_key="shared-key",
        result={"echo": "first"},
    )

    _worker().process(
        _payload(task_run, task_type="test.returns", config={"tag": "x"}),
        ack=lambda: None,
        nack=lambda _requeue: None,
    )

    task_run.refresh_from_db()
    assert task_run.result == {"echo": "x", "ok": True}


class TestDescribeBrokerError:
    """``describe_broker_error`` renders a loggable string without leaking secrets."""

    def test_includes_the_type_and_the_message(self) -> None:
        """A normal exception renders as ``Type: message``."""
        text = describe_broker_error(ConnectionRefusedError(111, "Connection refused"))
        assert text.startswith("ConnectionRefusedError")
        assert "Connection refused" in text

    def test_an_empty_message_falls_back_to_the_type(self) -> None:
        """The old log printed ``()`` for pika's empty-message connection errors."""
        assert describe_broker_error(pika.exceptions.AMQPConnectionError()) == "AMQPConnectionError"

    def test_redacts_credentials_in_a_connection_url(self) -> None:
        """A ``user:password@`` in a URL is masked, so no secret reaches the log."""
        text = describe_broker_error(
            ValueError("cannot connect to amqp://flowforge:s3cret@rabbitmq:5672/%2F")
        )
        assert "s3cret" not in text
        assert "amqp://***@rabbitmq:5672/%2F" in text

    def test_redacts_a_password_parameter(self) -> None:
        """A ``password=`` parameter is masked too."""
        text = describe_broker_error(ValueError("dsn password=hunter2 host=db"))
        assert "hunter2" not in text
        assert "password=***" in text


class TestReconnection:
    """``run()`` survives a lost broker without a process restart."""

    def test_a_lost_connection_is_retried_then_consumption_resumes(self) -> None:
        """One failure must not end the process: reconnect and consume again."""
        channel = MagicMock()
        worker = _worker()
        attempts: list[int] = []

        def connect() -> MagicMock:
            attempts.append(1)
            if len(attempts) == 1:
                raise pika.exceptions.AMQPConnectionError("broker went away")
            return channel

        def consume() -> None:
            # A clean stop: we asked for it, so `run()` must return.
            worker.stop()

        channel.start_consuming.side_effect = consume

        with (
            patch.object(worker, "_connect", side_effect=connect),
            patch("core.worker.consumer.calculate_backoff", return_value=0.0),
        ):
            worker.run()

        assert len(attempts) == 2
        channel.basic_consume.assert_called_once()
        channel.start_consuming.assert_called_once()

    def test_a_consumer_that_returns_unasked_is_reconnected(self) -> None:
        """A consumer that returns unasked must be reconnected.

        pika returns from ``start_consuming`` when the connection closes under it.
        Treating that normal return as a clean stop is what made a broker restart
        kill the process, so it must be retried like any other connection loss.
        """
        channel = MagicMock()
        worker = _worker()
        attempts: list[int] = []

        def connect() -> MagicMock:
            attempts.append(1)
            if len(attempts) == 2:
                worker.stop()  # the second connection is a real clean stop
            return channel

        with (
            patch.object(worker, "_connect", side_effect=connect),
            patch("core.worker.consumer.calculate_backoff", return_value=0.0),
        ):
            worker.run()

        assert len(attempts) == 2, "an unasked-for return must trigger a reconnect"

    def test_stop_interrupts_a_reconnect_wait(self) -> None:
        """SIGTERM during an outage must exit promptly, not after the backoff."""
        worker = _worker()
        started = threading.Event()

        def connect() -> MagicMock:
            started.set()
            raise pika.exceptions.AMQPConnectionError("still down")

        with (
            patch.object(worker, "_connect", side_effect=connect),
            # A long delay: if `stop()` did not interrupt the wait, the join below
            # would time out instead of returning.
            patch("core.worker.consumer.calculate_backoff", return_value=30.0),
        ):
            thread = threading.Thread(target=worker.run, daemon=True)
            thread.start()
            assert started.wait(timeout=5)
            worker.stop()
            thread.join(timeout=5)

        assert not thread.is_alive(), "stop() must interrupt the reconnect wait"

    def test_a_queue_type_mismatch_is_not_retried(self) -> None:
        """An operator action is not a transient fault; retrying would hide it."""
        worker = _worker()
        attempts: list[int] = []

        def connect() -> MagicMock:
            attempts.append(1)
            raise QueueTypeMismatchError("classic queue, quorum expected")

        with (
            patch.object(worker, "_connect", side_effect=connect),
            pytest.raises(QueueTypeMismatchError),
        ):
            worker.run()

        assert len(attempts) == 1

    def test_an_ack_failure_is_not_treated_as_success(self, task_run: TaskRun) -> None:
        """A message whose ack fails must be requeued by the broker, not assumed done.

        The durable write has already happened, so the redelivery is a no-op — but
        swallowing the ack failure would tell the broker the message is finished
        when it is not, which is how a task is lost.
        """
        worker = _worker()

        def failing_ack() -> None:
            raise pika.exceptions.ChannelWrongStateError("channel closed")

        with pytest.raises(pika.exceptions.ChannelWrongStateError):
            worker.process(
                _payload(task_run, task_type="test.record", config={"tag": "x"}),
                ack=failing_ack,
                nack=lambda _requeue: None,
            )

        task_run.refresh_from_db()
        assert task_run.state == TaskRunState.SUCCEEDED.value

    def test_a_lost_connection_logs_the_type_and_keeps_reconnecting_text(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The warning names the exception type and keeps the "reconnecting in" text.

        ``AMQPConnectionError`` often has an empty ``str()``, so the old log read
        ``lost the broker ()``. The CI docker job greps "reconnecting in", so that
        text must survive the change.
        """
        worker = _worker()
        calls: list[int] = []

        def connect() -> MagicMock:
            calls.append(1)
            if len(calls) == 1:
                raise pika.exceptions.AMQPConnectionError()
            worker.stop()
            return MagicMock()

        caplog.set_level(logging.WARNING, logger="core.worker.consumer")
        with (
            patch.object(worker, "_connect", side_effect=connect),
            patch("core.worker.consumer.calculate_backoff", return_value=0.0),
        ):
            worker.run()

        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(
            "lost the broker (AMQPConnectionError)" in m and "reconnecting in" in m
            for m in warnings
        ), warnings

    def test_a_successful_connect_logs_connected(self, caplog: pytest.LogCaptureFixture) -> None:
        """Every successful (re)connect logs one INFO "connected" line with the id."""
        worker = _worker()
        channel = MagicMock()

        def connect() -> MagicMock:
            worker.stop()  # stop so run() exits after the connect is logged
            return channel

        caplog.set_level(logging.INFO, logger="core.worker.consumer")
        with patch.object(worker, "_connect", side_effect=connect):
            worker.run()

        infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert "Worker w1 connected to the broker" in infos, infos


def test_a_database_error_resets_the_connection_and_propagates(task_run: TaskRun) -> None:
    """A dead database socket must be discarded, and the message must not be acked.

    The error propagates so the broker requeues the message; the connection is
    closed so the retry does not reuse the same dead socket. Without the reset, a
    database restart would poison every later message in the process.
    """
    worker = _worker()
    acks: list[bool] = []

    with (
        patch.object(worker, "process", side_effect=DatabaseError("connection lost")),
        patch("core.worker.consumer.reset_connections") as reset,
        pytest.raises(DatabaseError),
    ):
        worker._on_message(
            MagicMock(),
            MagicMock(delivery_tag=1),
            MagicMock(),
            b'{"task_type": "test.record", "task_run_id": "00000000-0000-0000-0000-000000000000"}',
        )

    reset.assert_called_once()
    assert acks == []


def test_a_database_error_during_consumption_is_retried() -> None:
    """A database outage must not end the worker process.

    ``DatabaseError`` is not an ``AMQPError``, so before this it escaped ``run()``
    and killed the process — the run then stayed ``running`` forever because no
    consumer was left to finish it.
    """
    channel = MagicMock()
    worker = _worker()
    attempts: list[int] = []

    def connect() -> MagicMock:
        attempts.append(1)
        return channel

    def consume() -> None:
        if len(attempts) == 1:
            raise DatabaseError("terminating connection due to administrator command")
        worker.stop()

    channel.start_consuming.side_effect = consume

    with (
        patch.object(worker, "_connect", side_effect=connect),
        patch("core.worker.consumer.calculate_backoff", return_value=0.0),
        patch("core.worker.consumer.reset_connections") as reset,
    ):
        worker.run()

    assert len(attempts) == 2, "the worker must reconnect after a database error"
    reset.assert_called()


def test_a_dns_failure_is_retried_like_any_other_outage() -> None:
    """A stopped container makes DNS fail, which is an OSError, not an AMQPError.

    This is the shape a real ``docker compose stop rabbitmq`` produces, and it used
    to escape ``run()`` and kill the worker — the exact failure the reconnect work
    was meant to remove.
    """
    channel = MagicMock()
    worker = _worker()
    attempts: list[int] = []

    def connect() -> MagicMock:
        attempts.append(1)
        if len(attempts) == 1:
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        worker.stop()
        return channel

    with (
        patch.object(worker, "_connect", side_effect=connect),
        patch("core.worker.consumer.calculate_backoff", return_value=0.0),
    ):
        worker.run()

    assert len(attempts) == 2


def test_worker_binds_correlation_and_continues_trace(task_run: TaskRun) -> None:
    """A dispatch carrying a correlation id and traceparent is attributed to them."""
    exporter = InMemorySpanExporter()
    tracing.reset_tracing_for_tests()  # an earlier test may have configured a provider
    tracing.configure_tracing(service_name="worker", exporter=exporter)
    try:
        payload = _payload(task_run, task_type="test.record", config={"tag": "x"})
        payload["correlation_id"] = "corr-1"
        payload["traceparent"] = "00-abcdef0123456789abcdef0123456789-abcdef0123456789-01"
        payload["organization_id"] = str(task_run.organization_id)

        _worker().process(payload, ack=lambda: None, nack=lambda _requeue: None)

        # The handler ran, so the process reached the trace span.
        assert _CALLS == ["x"]
        spans = exporter.get_finished_spans()
        assert any(s.name == "task.execute" for s in spans)
        # The log context was bound to the incoming correlation id.
        assert obs_context.current_correlation_id() == "corr-1"
    finally:
        obs_context.clear_request_context()
        tracing.shutdown_tracing()
