from types import SimpleNamespace

import pytest

from aios.cli import _require_forward_restart_preflight


def _capability(
    *,
    label: str,
    available: bool,
    detail: str = "ready",
    blockers: tuple[str, ...] = (),
):
    return SimpleNamespace(
        label=label,
        available=available,
        detail=detail,
        blockers=blockers,
    )


def test_forward_restart_preflight_requires_research_and_operations() -> None:
    snapshot = SimpleNamespace(
        research=_capability(label="Supervised Research", available=True),
        operations=_capability(
            label="Unattended Operations",
            available=False,
            detail="one current data-review case remains",
            blockers=("case-current",),
        ),
    )

    with pytest.raises(ValueError, match="one current data-review case remains"):
        _require_forward_restart_preflight(snapshot, {"incidents": []})


def test_forward_restart_preflight_accepts_both_independent_gates() -> None:
    snapshot = SimpleNamespace(
        research=_capability(label="Supervised Research", available=True),
        operations=_capability(label="Unattended Operations", available=True),
    )

    _require_forward_restart_preflight(snapshot, {"incidents": []})


def test_forward_restart_preflight_rejects_unavailable_state_without_blockers() -> None:
    snapshot = SimpleNamespace(
        research=_capability(label="Supervised Research", available=True),
        operations=_capability(
            label="Unattended Operations",
            available=False,
            detail="the guarded daily workflow is currently running",
        ),
    )

    with pytest.raises(ValueError, match="operations_capability_unavailable"):
        _require_forward_restart_preflight(snapshot, {"incidents": []})


def test_forward_restart_preflight_rejects_unavailable_research() -> None:
    snapshot = SimpleNamespace(
        research=_capability(
            label="Supervised Research",
            available=False,
            detail="current research evidence is incomplete",
            blockers=("readiness_failed",),
        ),
        operations=_capability(label="Unattended Operations", available=True),
    )

    with pytest.raises(ValueError, match="current research evidence is incomplete"):
        _require_forward_restart_preflight(snapshot, {"incidents": []})


def test_forward_restart_preflight_allows_only_its_exact_drift_incident() -> None:
    snapshot = SimpleNamespace(
        research=_capability(label="Supervised Research", available=True),
        operations=SimpleNamespace(
            label="Unattended Operations",
            available=False,
            detail="one drift incident remains",
            blockers=("inc-drift",),
        ),
    )
    operations = {
        "incidents": [
            {
                "incident_id": "inc-drift",
                "code": "forward_policy_drift",
                "state": "open",
                "operationally_blocking": True,
            }
        ]
    }

    _require_forward_restart_preflight(snapshot, operations)


def test_forward_restart_preflight_rejects_an_unrelated_blocker_beside_drift() -> None:
    snapshot = SimpleNamespace(
        research=_capability(label="Supervised Research", available=True),
        operations=SimpleNamespace(
            label="Unattended Operations",
            available=False,
            detail="data review remains",
            blockers=("case-current", "inc-drift"),
        ),
    )
    operations = {
        "incidents": [
            {
                "incident_id": "inc-drift",
                "code": "forward_policy_drift",
                "state": "open",
                "operationally_blocking": True,
            }
        ]
    }

    with pytest.raises(ValueError, match="case-current"):
        _require_forward_restart_preflight(snapshot, operations)
