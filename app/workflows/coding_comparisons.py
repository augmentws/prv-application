import uuid

from dbos import DBOS, Queue
from dbos._error import DBOSMaxStepRetriesExceeded
from sqlalchemy.exc import StatementError

from app.coding_comparisons import fail_comparison, run_comparison
from app.database import SessionLocal

COMPARISON_QUEUE = Queue("coding-comparisons", global_concurrency=1)


def _comparison_failure_message(exc: Exception) -> str:
    cause = exc.errors[-1] if isinstance(exc, DBOSMaxStepRetriesExceeded) and exc.errors else exc
    if isinstance(cause, StatementError):
        # The formatted SQLAlchemy exception can include SQL and document parameters.
        diagnostic = str(cause.orig).strip().splitlines() if cause.orig is not None else []
        return (f"Database error: {diagnostic[0]}" if diagnostic else "Database error during comparison.")[:4000]
    return (str(cause).strip() or type(cause).__name__)[:4000]


@DBOS.step(name="build_artifact_backed_coding_comparison", retries_allowed=True, max_attempts=3)
def build_comparison(job_id: str) -> None:
    run_comparison(uuid.UUID(job_id), session_factory=SessionLocal)


@DBOS.step(name="fail_artifact_backed_coding_comparison", retries_allowed=True, max_attempts=3)
def mark_failed(job_id: str, error_message: str) -> None:
    with SessionLocal() as db:
        fail_comparison(db, uuid.UUID(job_id), RuntimeError(error_message))
        db.commit()


@DBOS.workflow(name="matter_coding_comparison_v1")
def matter_coding_comparison(job_id: str) -> None:
    try:
        build_comparison(job_id)
    except Exception as exc:
        mark_failed(job_id, _comparison_failure_message(exc))
        raise
