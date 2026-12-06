"""Queue idempotent partial-batch recovery on the existing worker; never start a worker."""
from __future__ import annotations

import argparse
import json
import uuid

from sqlalchemy import select

from app.config import get_settings
from app.database import SessionLocal
from app.models import MatterDefinitionAssessmentProviderBatch as ProviderBatch
from app.models import MatterDefinitionAssessmentRun, WorkflowRun
from app.privilege_evidence_batches import PRIVILEGE_BATCH_MANIFEST_MODE, RECOVERABLE_PROVIDER_STATES
from app.workflows.dispatcher import get_dbos_client


def enqueue_recovery_checks(db, *, assessment_id: uuid.UUID, provider_ids: set[str], execute: bool) -> list[str]:
    assessment = db.get(MatterDefinitionAssessmentRun, assessment_id)
    if assessment is None or assessment.status in {"CANCELED", "COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED"}:
        raise ValueError("Recovery requires the original active evidence assessment")
    workflow = db.get(WorkflowRun, assessment.workflow_run_id)
    if workflow is None:
        raise ValueError("Evidence workflow is unavailable")
    settings = get_settings()
    if execute and not settings.dbos_enabled:
        raise ValueError("DBOS must be enabled to queue recovery")
    workflow_ids = []
    for batch in db.scalars(select(ProviderBatch).where(ProviderBatch.assessment_run_id == assessment_id)):
        manifest = batch.manifest or {}
        if manifest.get("mode") != PRIVILEGE_BATCH_MANIFEST_MODE or not batch.provider_batch_id:
            continue
        if batch.provider_status not in RECOVERABLE_PROVIDER_STATES and batch.provider_batch_id not in provider_ids:
            continue
        if (manifest.get("expired_recovery") or {}).get("status") == "COMPLETED":
            continue
        workflow_id = f"privilege-evidence-poll:{batch.id}:0"
        workflow_ids.append(workflow_id)
        if execute:
            get_dbos_client().enqueue_in_transaction(db, {
                "workflow_name": "privilege_evidence_status_check_v1",
                "queue_name": "privilege-evidence-status-checks",
                "workflow_id": workflow_id,
                "application_name": settings.dbos_application_name,
            }, str(batch.id), str(workflow.initiated_by_user_id),
                settings.definition_assessment_provider_batch_poll_seconds, 0)
    if execute:
        db.commit()
    return workflow_ids


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assessment-id", required=True, type=uuid.UUID)
    parser.add_argument("--snapshot", help="Optional provider monitoring inventory for stale local batch states")
    parser.add_argument("--execute", action="store_true", help="Default is a read-only preview")
    args = parser.parse_args()
    provider_ids = set()
    if args.snapshot:
        with open(args.snapshot) as stream:
            snapshot = json.load(stream)
        if str(snapshot.get("assessment_id")) != str(args.assessment_id):
            parser.error("Snapshot belongs to another assessment")
        provider_ids = {r["provider_batch_id"] for r in snapshot["results"]
                        if r.get("remote_status") in {"expired", "cancelled", "cancelling"}}
    with SessionLocal() as db:
        ids = enqueue_recovery_checks(db, assessment_id=args.assessment_id, provider_ids=provider_ids, execute=args.execute)
    print(json.dumps({"assessment_id": str(args.assessment_id), "execute": args.execute,
                      "recovery_checks": len(ids), "queue": "privilege-evidence-status-checks"}), flush=True)


if __name__ == "__main__":
    main()
