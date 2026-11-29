"""Keep a pipeline evaluation's ``decision_logs`` row when its transaction is rolled back (invariant 6).

The engine writes the row in the cluster's open transaction; a crash later in the same cluster
(an alert reconcile, a failed record) rolls it back with everything else, leaving no audit row.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from greenhouse_core.logic.decision import IrrigationDecision
    from greenhouse_core.models import TriggeredBy
    from greenhouse_core.repository import IrrigationRepository


def restore_decision_log(
    repo: "IrrigationRepository", decision: "IrrigationDecision", *, triggered_by: "TriggeredBy"
) -> None:
    """Re-insert the row of a decision whose transaction was rolled back, as not actuated (the caller commits).

    Call it only for a decision whose row was not committed before the rollback. The row is
    written as the decision stood when the cluster crashed, a gate's skip included; a decision
    the engine never persisted gets none.
    """
    if decision.decision_log_id is None:
        return
    decision.decision_log_id = repo.add_decision_log(
        cluster_id=decision.cluster_id,
        evaluated_at=decision.evaluated_at,
        action=decision.action.value,
        duration_minutes=decision.duration_minutes,
        interval_hours=decision.interval_hours,
        confidence=decision.confidence,
        primary_code=decision.primary_code.value if decision.primary_code else None,
        reason_text=decision.reason_text,
        payload=decision.model_dump(mode="json"),
        triggered_by=triggered_by,
        actuated=False,
    )
