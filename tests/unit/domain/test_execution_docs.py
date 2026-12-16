"""Keep the execution guide's diagrams and lease tables tied to the machines."""

from __future__ import annotations

from pathlib import Path

import pytest
from core.domain.machines import MACHINES, TASK_RUN_MACHINE
from core.domain.services import initial_task_run_state
from core.domain.states import TaskRunState, WorkflowRunState
from core.domain.transitions import StateMachine

GUIDE = Path(__file__).resolve().parents[3] / "docs/architecture/execution-model.md"
Machine = StateMachine[WorkflowRunState] | StateMachine[TaskRunState]


def _section(machine: Machine) -> str:
    guide = GUIDE.read_text(encoding="utf-8")
    return guide.split(f"### {machine.name}\n", 1)[1].split("\n##", 1)[0]


@pytest.mark.parametrize("machine", MACHINES, ids=lambda machine: machine.name)
def test_guide_transition_table(machine: Machine) -> None:
    """Check all four columns; explanatory prose and row order are not contracts."""
    rows = []
    for line in _section(machine).splitlines():
        if line.startswith("| `"):
            name, source, target, lease = (cell.strip(" `") for cell in line.strip("|").split("|"))
            flag = lease.split()[0].strip("*")
            assert flag in {"yes", "no"}
            rows.append((name, source, target, flag == "yes"))
    assert sorted(rows) == sorted(machine.rows())


@pytest.mark.parametrize("machine", MACHINES, ids=lambda machine: machine.name)
def test_guide_state_diagram(machine: Machine) -> None:
    """Also compare initial states, terminal arrows and the labels on ordinary edges."""
    diagram = _section(machine).split("```mermaid", 1)[1].split("```", 1)[0]
    actual = []
    for line in diagram.splitlines():
        if "-->" in line:
            route, _, label = line.partition(":")
            source, target = (s.strip() for s in route.split("-->"))
            actual.append((source, target, label.strip().partition(" ")[0]))

    starts = {WorkflowRunState.PENDING.value}
    if machine is TASK_RUN_MACHINE:
        starts = {initial_task_run_state(dependency_count=n).value for n in (0, 1)}
    expected = [(source, target, name) for name, source, target, _ in machine.rows()]
    expected.extend(("[*]", state, "") for state in starts)
    expected.extend((state.value, "[*]", "") for state in machine.terminal)
    assert sorted(actual) == sorted(expected)
