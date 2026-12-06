"""Shared progress checkpoints for incremental privilege batch planning."""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import WorkflowRun


def checkpoint_batch_planning(
    db: Session, *, workflow_id: uuid.UUID, completed: int, total: int, unit: str,
) -> None:
    workflow = db.scalar(select(WorkflowRun).where(WorkflowRun.id == workflow_id).with_for_update().execution_options(populate_existing=True))
    if workflow is None:
        raise ValueError("Privilege workflow is unavailable")
    workflow.progress = {
        **(workflow.progress or {}),
        "planning_completed_count": completed,
        "planning_total_count": total,
        "planning_unit": unit,
        "planning_complete": completed == total,
    }
    db.commit()


def await_provider_batch_result(workflow_id: str):
    """Follow durable one-check jobs without occupying a polling queue slot."""
    from dbos import DBOS

    while True:
        result = DBOS.retrieve_workflow(workflow_id).get_result()
        next_id = result.get("next_poll_workflow_id") or result.get("finalization_workflow_id")
        if not next_id:
            return result
        workflow_id = next_id
