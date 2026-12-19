import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.authorization import ResourceRef, can
from app.dependencies import Principal
from app.models import Matter, ReviewBatch


def require_review_batch_matter(
    db: Session,
    matter_id: uuid.UUID,
    principal: Principal,
    permission_key: str = "batch.view",
) -> Matter:
    matter = db.get(Matter, matter_id)
    if matter is None:
        raise HTTPException(status_code=404, detail="Matter not found")
    if not can(db, principal, permission_key, ResourceRef.matter(matter.id)):
        raise HTTPException(status_code=403, detail=f"Permission required: {permission_key}")
    return matter


def get_scoped_review_batch(db: Session, matter_id: uuid.UUID, batch_id: uuid.UUID) -> ReviewBatch:
    batch = db.scalar(select(ReviewBatch).where(ReviewBatch.id == batch_id, ReviewBatch.matter_id == matter_id))
    if batch is None:
        raise HTTPException(status_code=404, detail="Review batch not found")
    return batch


def can_manage_batch_assignment(db: Session, principal: Principal, matter_id: uuid.UUID) -> bool:
    resource = ResourceRef.matter(matter_id)
    return any(
        can(db, principal, permission_key, resource)
        for permission_key in (
            "batch.assign",
            "batch.configure",
            "batch.run_analysis",
            "batch.publish_coding",
            "batch.publish_analysis",
        )
    )


def require_batch_assignment(
    db: Session,
    principal: Principal,
    batch: ReviewBatch,
) -> None:
    """Restrict ordinary reviewers to unassigned or personally assigned work.

    Users who can assign batches retain administrative visibility over every
    batch in the matter.
    """

    if can_manage_batch_assignment(db, principal, batch.matter_id):
        return
    if batch.assigned_user_id not in {None, principal.user.id}:
        raise HTTPException(status_code=403, detail="This review batch is assigned to another user")
