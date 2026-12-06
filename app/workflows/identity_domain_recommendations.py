import logging
import uuid

from dbos import DBOS, Queue

from app.database import SessionLocal
from app.identity_domain_recommendations import (
    fail_identity_domain_recommendations,
    run_identity_domain_recommendations,
)
from app.legal_team_discovery import LegalTeamDiscoveryError, fail_legal_team_discovery, run_legal_team_discovery

logger = logging.getLogger(__name__)

IDENTITY_DOMAIN_RECOMMENDATION_QUEUE = Queue("identity-domain-recommendations", global_concurrency=1)


@DBOS.step(name="review_matter_identity_domains", retries_allowed=False)
def review_identity_domains(run_id: str) -> None:
    run_identity_domain_recommendations(uuid.UUID(run_id), session_factory=SessionLocal)


@DBOS.step(name="fail_matter_identity_domain_review", retries_allowed=True, max_attempts=3)
def mark_identity_domain_review_failed(run_id: str, error_message: str) -> None:
    with SessionLocal() as db:
        fail_identity_domain_recommendations(db, uuid.UUID(run_id), RuntimeError(error_message))
        db.commit()


@DBOS.workflow(name="matter_identity_domain_recommendations_v1")
def matter_identity_domain_recommendations(run_id: str) -> None:
    try:
        review_identity_domains(run_id)
    except Exception as exc:
        mark_identity_domain_review_failed(run_id, str(exc)[:4000])
        raise


@DBOS.step(name="discover_matter_legal_team", retries_allowed=False)
def discover_matter_legal_team(run_id: str) -> None:
    run_legal_team_discovery(uuid.UUID(run_id), session_factory=SessionLocal)


@DBOS.step(name="fail_matter_legal_team_discovery", retries_allowed=True, max_attempts=3)
def mark_legal_team_discovery_failed(run_id: str, message: str | None) -> None:
    with SessionLocal() as db:
        fail_legal_team_discovery(db, uuid.UUID(run_id), message)
        db.commit()


@DBOS.workflow(name="matter_legal_team_discovery_v1")
def matter_legal_team_discovery(run_id: str) -> None:
    try:
        discover_matter_legal_team(run_id)
    except Exception as exc:
        logger.exception("Legal team discovery failed run_id=%s", run_id)
        message = (
            str(exc) if isinstance(exc, (LegalTeamDiscoveryError, PermissionError))
            else None
        )
        mark_legal_team_discovery_failed(run_id, message)
        raise
