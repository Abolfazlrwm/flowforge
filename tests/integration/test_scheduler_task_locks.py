"""A scheduler pass does not wait for triggers of the same workflow.

Every run of a workflow references the same ``Task`` rows. Inserting its task
runs takes a ``FOR KEY SHARE`` lock on them, held until the trigger commits. A
scheduler that locks those rows ``FOR UPDATE`` waits for the triggers while they
wait for it, and PostgreSQL ends one side with "deadlock detected": an HTTP 500
for the caller, or a failed scheduler pass.

Needs real PostgreSQL: SQLite has no row locks.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

import pytest
from core.domain.states import TaskRunState
from core.models import Task, TaskRun
from core.repositories.scheduler import enqueue_ready_tasks
from core.repositories.transitions import reap_expired_leases
from django.db import connection, transaction

from tests.conftest import NOW
from tests.integration.conftest import require_postgres

pytestmark = [
    pytest.mark.integration,
    pytest.mark.concurrency,
    pytest.mark.django_db(transaction=True),
]


@contextmanager
def _uncommitted_trigger(task: Task) -> Iterator[None]:
    """Hold the lock a trigger's foreign-key check takes, on another connection.

    A wait on that lock would never end here, so it is cut off after two seconds
    and surfaces as an ``OperationalError``.
    """
    other = connection.copy()
    try:
        other.set_autocommit(False)
        with other.cursor() as cursor:
            cursor.execute("SELECT 1 FROM core_task WHERE id = %s FOR KEY SHARE", [task.pk])
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '2s'")
            yield
    finally:
        other.rollback()
        other.close()


def test_enqueueing_does_not_wait_for_an_uncommitted_trigger(task_run: TaskRun) -> None:
    """The scheduler locks the task runs it dispatches, not their shared task."""
    require_postgres()

    with _uncommitted_trigger(task_run.task):
        assert enqueue_ready_tasks(task_run.workflow_run) == 1


def test_reaping_does_not_wait_for_an_uncommitted_trigger(task_run: TaskRun) -> None:
    """The lease reaper reads the task's retry policy without locking it."""
    require_postgres()
    TaskRun.objects.filter(pk=task_run.pk).update(
        state=TaskRunState.RUNNING.value,
        lease_owner="worker-1",
        lease_expires_at=NOW - timedelta(seconds=1),
    )

    with _uncommitted_trigger(task_run.task):
        assert reap_expired_leases(now=NOW) == 1
