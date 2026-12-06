import uuid
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from app import privilege_adjudication_batches, privilege_evidence_batches
from app.workflows import privilege_review_adjudication, privilege_review_evidence


@pytest.mark.parametrize("kind", ["evidence", "adjudication"])
def test_planning_windows_do_not_reuse_other_windows_and_replay_terminal_batches(kind, monkeypatch):
    module = privilege_evidence_batches if kind == "evidence" else privilege_adjudication_batches
    aid, rid, actor = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assessment = SimpleNamespace(id=aid, review_batch_run_id=rid, use_batching=True)
    review = SimpleNamespace(id=rid, configuration_snapshot={})
    target = SimpleNamespace(provider="openai", model="test-model")
    batches = []
    prepared_ids = []
    class Database:
        def get(self, model, key):
            if key == aid:
                return assessment
            return SimpleNamespace(status="QUEUED")
        def scalars(self, statement):
            return batches[:]
        def add(self, value):
            batches.append(value)
        def flush(self):
            for value in batches:
                value.id = value.id or uuid.uuid4()
        def commit(self):
            pass
    db = Database()
    monkeypatch.setattr(module, "resolve_batch_target", lambda key: (key, target))
    monkeypatch.setattr(module, "_refresh_transport_progress", lambda *args: None)
    if kind == "evidence":
        monkeypatch.setattr(module, "_resolved_extraction_model", lambda value: "openai:test-model")
        def prepare(*args, **kwargs):
            prepared_ids.append(kwargs["document_id"])
            return object()
        monkeypatch.setattr(module, "_prepared_extraction", prepare)
        monkeypatch.setattr(module, "_estimate_prepared_document", lambda value: (1, 100))
    else:
        monkeypatch.setattr(module, "_review_run", lambda *args: review)
        monkeypatch.setattr(module, "_source_assessment_id", lambda value: aid)
        def prepare(*args, **kwargs):
            prepared_ids.append(kwargs["document"]["matter_document_id"])
            return SimpleNamespace(resolved_model="openai:test-model")
        monkeypatch.setattr(module, "_prepare", prepare)
        monkeypatch.setattr(module, "_model_packet_estimate", lambda value: (1, 100))
    ids = [uuid.uuid4() for _ in range(4)]
    def plan(values, partition):
        common = {"actor_user_id": actor, "settings": SimpleNamespace(definition_assessment_provider_batch_size=2), "planning_partition": partition}
        if kind == "evidence":
            return module.plan_privilege_evidence_batches(db, assessment_id=aid, document_ids=values, **common)
        return module.plan_privilege_adjudication_batches(db, review_batch_run_id=rid, documents=[{"matter_document_id": str(value)} for value in values], **common)
    first = plan(ids[:2], "window:0")
    second = plan(ids[2:], "window:2")
    assert len(batches) == 2
    assert first["provider_batch_ids"] != second["provider_batch_ids"]
    assert [value.ordinal for value in batches] == [1, 2]
    batches[0].status = "COMPLETED"
    assert plan(ids[:2], "window:0") == first
    assert len(batches) == 2
    assert len(prepared_ids) == 4


@pytest.mark.parametrize("kind", ["evidence", "adjudication"])
@pytest.mark.parametrize("version", [7, 8])
def test_incremental_workflow_enqueues_first_window_before_planning_next(kind, version, monkeypatch):
    module = privilege_review_evidence if kind == "evidence" else privilege_review_adjudication
    events = []
    documents = ["doc-1", "doc-2", "doc-3"] if kind == "evidence" else [{"matter_document_id": f"doc-{i}"} for i in range(3)]
    names = ("activate_evidence_first_assessment", "activate_records", "merge_family_evidence", "checkpoint_chunk_without_stopping", "complete") if kind == "evidence" else ("activate", "sync_batch_search", "checkpoint_without_stopping", "complete")
    for name in names:
        monkeypatch.setattr(module, name, lambda *args: None)
    monkeypatch.setattr(module, "load_family_member_ids" if kind == "evidence" else "load_documents", lambda *args: documents)
    def plan(owner, values, actor, offset, total):
        events.append(("plan", offset, len(values), total))
        fallback_key = "realtime_document_ids" if kind == "evidence" else "realtime_anchor_document_ids"
        return {"provider_batch_ids": [f"batch-{offset}"], fallback_key: []}
    monkeypatch.setattr(module, "plan_provider_batch_window", plan)
    monkeypatch.setattr(module, "get_settings", lambda: SimpleNamespace(definition_assessment_provider_batch_size=2, definition_assessment_provider_batch_poll_seconds=15))
    monkeypatch.setattr(module, "SetWorkflowID", lambda *args: nullcontext())
    def enqueue(workflow, batch, *args):
        events.append(("enqueue", batch))
        return SimpleNamespace(get_result=lambda: {"poll_workflow_id": batch})
    monkeypatch.setattr(module, "PRIVILEGE_EVIDENCE_SUBMISSION_QUEUE" if kind == "evidence" else "PRIVILEGE_ADJUDICATION_SUBMISSION_QUEUE", SimpleNamespace(enqueue=enqueue))
    monkeypatch.setattr(module.DBOS, "retrieve_workflow", lambda *args: SimpleNamespace(get_result=lambda: {"results_recorded": True}))
    if kind == "evidence":
        getattr(module, f"privilege_review_evidence_workflow_v{version}").__wrapped__("assessment", "actor", "program")
    else:
        getattr(module, f"privilege_review_adjudication_workflow_v{version}").__wrapped__("run", "actor")
    assert events == [("plan", 0, 2, 3), ("enqueue", "batch-0"), ("plan", 2, 1, 3), ("enqueue", "batch-2")]


def test_api_exposes_planning_progress_for_both_jobs():
    from app.routers.review_programs import _live_privilege_planning_progress

    first, second = uuid.uuid4(), uuid.uuid4()
    workflows = {
        first: SimpleNamespace(progress={"planning_completed_count": 50, "planning_total_count": 100, "planning_unit": "documents", "planning_complete": False, "private_detail": "hidden"}),
        second: SimpleNamespace(progress={"planning_completed_count": 40, "planning_total_count": 40, "planning_unit": "families", "planning_complete": True}),
    }
    progress = {
        "privilege_evidence": {"workflow_run_id": str(first), "provider_batch_count": 2},
        "privilege_adjudication": {"workflow_run_id": str(second)},
    }
    result = _live_privilege_planning_progress(SimpleNamespace(get=lambda model, key: workflows[key]), progress)
    assert result["privilege_evidence"]["planning_completed_count"] == 50
    assert result["privilege_evidence"]["provider_batch_count"] == 2
    assert result["privilege_adjudication"]["planning_complete"] is True
    assert "private_detail" not in result["privilege_evidence"]
    assert "planning_completed_count" not in progress["privilege_evidence"]


@pytest.mark.parametrize("kind", ["evidence", "adjudication"])
@pytest.mark.parametrize("outcome", ["pending", "error", "complete"])
def test_status_check_releases_slot_and_queues_only_next_action(kind, outcome, monkeypatch):
    module = privilege_review_evidence if kind == "evidence" else privilege_review_adjudication
    prefix = "PRIVILEGE_EVIDENCE" if kind == "evidence" else "PRIVILEGE_ADJUDICATION"
    events = []
    def poll(batch):
        events.append("poll")
        if outcome == "error":
            raise RuntimeError("temporary transport failure")
        return "JOB_STATE_SUCCEEDED" if outcome == "complete" else "JOB_STATE_RUNNING"
    monkeypatch.setattr(module, "poll_provider_batch_once", poll)
    monkeypatch.setattr(module, "SetWorkflowID", lambda value: nullcontext())
    def delay(**options):
        events.append(("delay", options["delay_seconds"]))
        return nullcontext()
    monkeypatch.setattr(module, "SetEnqueueOptions", delay)
    monkeypatch.setattr(module.DBOS, "sleep", lambda *args: pytest.fail("A status check must never sleep in a queue slot"))
    monkeypatch.setattr(module, prefix + "_POLL_QUEUE", SimpleNamespace(enqueue=lambda *args: events.append("next-check")))
    monkeypatch.setattr(module, prefix + "_FINALIZATION_QUEUE", SimpleNamespace(enqueue=lambda *args: events.append("finalize")))
    args = ["batch", "actor", 15] + (["run"] if kind == "adjudication" else [])
    result = module.provider_batch_status_check.__wrapped__(*args, 8)
    if outcome == "complete":
        assert events == ["poll", "finalize"]
        assert result == {"finalization_workflow_id": f"privilege-{kind}-finalize:batch"}
    else:
        assert events == ["poll", ("delay", 15), "next-check"]
        assert result == {"next_poll_workflow_id": f"privilege-{kind}-poll:batch:9"}


def test_parent_follows_poll_chain_to_separate_finalizer(monkeypatch):
    from dbos import DBOS

    from app.workflows.privilege_batch_planning import await_provider_batch_result

    results = {
        "first": {"next_poll_workflow_id": "second"},
        "second": {"finalization_workflow_id": "finalize"},
        "finalize": {"completed": 50},
    }
    visited = []
    def retrieve(workflow_id):
        visited.append(workflow_id)
        return SimpleNamespace(get_result=lambda: results[workflow_id])
    monkeypatch.setattr(DBOS, "retrieve_workflow", retrieve)
    assert await_provider_batch_result("first") == {"completed": 50}
    assert visited == ["first", "second", "finalize"]


@pytest.mark.parametrize("kind", ["evidence", "adjudication"])
def test_new_submission_routes_to_short_check_queue(kind, monkeypatch):
    module = privilege_review_evidence if kind == "evidence" else privilege_review_adjudication
    prefix = "PRIVILEGE_EVIDENCE" if kind == "evidence" else "PRIVILEGE_ADJUDICATION"
    events = []
    monkeypatch.setattr(module, "submit_provider_batch", lambda *args: events.append("submit") or "JOB_STATE_PENDING")
    monkeypatch.setattr(module, "SetWorkflowID", lambda *args: nullcontext())
    def enqueue(workflow, *args):
        assert workflow is module.provider_batch_status_check
        events.append("status-check")
    monkeypatch.setattr(module, prefix + "_POLL_QUEUE", SimpleNamespace(enqueue=enqueue))
    args = ["batch", "actor", 15] + (["run"] if kind == "adjudication" else [])
    result = module.submit_batch_workflow_v2.__wrapped__(*args)
    assert events == ["submit", "status-check"]
    assert result == {"poll_workflow_id": f"privilege-{kind}-poll:batch:0"}


@pytest.mark.parametrize("kind", ["evidence", "adjudication"])
def test_separate_finalizer_publishes_result_and_returns(kind, monkeypatch):
    module = privilege_review_evidence if kind == "evidence" else privilege_review_adjudication
    monkeypatch.setattr(module, "finalize_provider_batch", lambda *args: {"completed": 50})
    if kind == "adjudication":
        monkeypatch.setattr(module, "_publish_provider_batch_result", lambda run, result: {**result, "results_recorded": True})
    args = ["batch", "actor", "JOB_STATE_SUCCEEDED"] + (["run"] if kind == "adjudication" else [])
    result = module.finalize_batch_workflow.__wrapped__(*args)
    assert result["completed"] == 50
    if kind == "adjudication":
        assert result["results_recorded"] is True
