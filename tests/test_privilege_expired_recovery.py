import uuid
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from app import privilege_evidence_batches as batches


@pytest.fixture(params=["JOB_STATE_EXPIRED", "JOB_STATE_CANCELLED"])
def recovery_case(monkeypatch, request):
    aid, bid, rid, wid, actor = [uuid.uuid4() for _ in range(5)]
    documents = [str(uuid.uuid4()) for _ in range(2)]
    manifest = [{'custom_id': str(i), 'document_id': documents[i // 2], 'workflow_run_id': str(wid),
                 'unit_id': f'unit-{i}', 'plan_hash': 'frozen'} for i in range(3)]
    batch = SimpleNamespace(id=bid, assessment_run_id=aid, review_batch_run_id=rid,
                            provider_batch_id='remote', provider='openai', model='test-model',
                            provider_status=request.param, status='FAILED',
                            manifest={'mode': batches.PRIVILEGE_BATCH_MANIFEST_MODE, 'requests': manifest},
                            document_ids=documents)
    assessment = SimpleNamespace(id=aid, workflow_run_id=wid, status='SUMMARIZING')
    workflow = SimpleNamespace(initiated_by_user_id=actor)
    docs = {d: SimpleNamespace(status='QUEUED', failure_retriable=True) for d in documents}
    done, events = set(), []

    class Database:
        def get(self, model, key, **kwargs):
            if key == bid:
                return batch
            if key == aid:
                return assessment
            if key == wid:
                return workflow
            return docs[str(key[1])]
        def commit(self):
            pass
        def refresh(self, value):
            pass
        def scalars(self, statement):
            return [batch]

    def apply(db, *, batch, item, response, actor_user_id):
        cid = item['custom_id']
        if cid in done:
            return
        if response is None or response.error:
            raise ValueError('provider expired or overloaded')
        done.add(cid)
        events.append(('import', cid))

    def recover(db, *, batch, item, actor_user_id):
        events.append(('standard', item['custom_id']))
        done.add(item['custom_id'])
        return {'status': 'COMPLETED', 'attempt': 1, 'error': None}

    responses = [SimpleNamespace(custom_id='0', error=None), SimpleNamespace(custom_id='1', error='batch_expired')]
    monkeypatch.setattr(batches, 'get_batch_adapter', lambda provider: SimpleNamespace(results=lambda remote_id: (batch.provider_status, responses)))
    monkeypatch.setattr(batches, '_apply_batch_unit', apply)
    monkeypatch.setattr(batches, '_recover_batch_unit', recover)
    monkeypatch.setattr(batches, '_fail_batch_skill_run', lambda *args: None)
    monkeypatch.setattr(batches, '_refresh_transport_progress', lambda *args: None)
    monkeypatch.setattr(batches, '_expired_recovery_guard', lambda *args: nullcontext())
    monkeypatch.setattr(batches, '_prepared_extraction', lambda db, **kw: kw['document_id'])
    monkeypatch.setattr(batches, '_document_has_complete_units', lambda db, doc, wid: all(i['custom_id'] in done for i in manifest if i['document_id'] == doc))
    monkeypatch.setattr(batches, 'finalize_prepared_evidence_shadow', lambda *args, **kw: {'documents': [{'evidence_complete': True, 'observations_artifact_id': 'artifact'}]})
    monkeypatch.setattr(batches, '_record_completed_document', lambda db, **kw: setattr(docs[str(kw['document_id'])], 'status', 'COMPLETED'))
    return SimpleNamespace(db=Database(), batch=batch, assessment=assessment, documents=docs,
                           events=events, done=done, actor=actor, provider_state=request.param)


def test_expiration_salvages_successes_and_recovers_only_failed_and_missing_units(recovery_case):
    case = recovery_case
    assert batches.fail_privilege_evidence_batch_to_fallback(case.db, batch_id=case.batch.id, message='expired') == []
    assert case.events == [('import', '0'), ('standard', '1'), ('standard', '2')]
    assert all(d.status == 'COMPLETED' for d in case.documents.values())
    recovery = case.batch.manifest['expired_recovery']
    assert recovery['transport'] == 'STANDARD_API'
    assert recovery['provider_terminal_state'] == case.provider_state
    assert recovery['completed_request_count'] == 2
    assert recovery['status'] == 'COMPLETED'
    assert case.batch.provider_status == case.provider_state
    batches.recover_expired_privilege_evidence_batch(case.db, batch_id=case.batch.id)
    assert len(case.events) == 3


def test_expired_recovery_resumes_after_result_checkpoint_before_manifest_checkpoint(recovery_case, monkeypatch):
    case = recovery_case
    original = batches._recover_batch_unit

    def interrupted(db, **kwargs):
        original(db, **kwargs)
        raise RuntimeError('crash after durable unit result')

    monkeypatch.setattr(batches, '_recover_batch_unit', interrupted)
    with pytest.raises(RuntimeError, match='crash'):
        batches.recover_expired_privilege_evidence_batch(case.db, batch_id=case.batch.id)
    assert case.batch.manifest['expired_recovery']['requests']['1']['status'] == 'PENDING'

    def resumed(db, **kwargs):
        if kwargs['item']['custom_id'] in case.done:
            return {'status': 'COMPLETED', 'attempt': 1, 'error': None}
        return original(db, **kwargs)

    monkeypatch.setattr(batches, '_recover_batch_unit', resumed)
    batches.recover_expired_privilege_evidence_batch(case.db, batch_id=case.batch.id)
    assert [e for e in case.events if e[0] == 'standard'] == [('standard', '1'), ('standard', '2')]
    assert case.batch.manifest['expired_recovery']['completed_request_count'] == 2


def test_failed_recovery_remains_exception_without_document_fallback(recovery_case, monkeypatch):
    case = recovery_case
    monkeypatch.setattr(batches, '_recover_batch_unit', lambda *args, **kw: {'status': 'FAILED', 'attempt': 3, 'error': 'overloaded'})
    result = batches.recover_expired_privilege_evidence_batch(case.db, batch_id=case.batch.id)
    assert result['fallback_document_ids'] == []
    assert case.batch.status == 'COMPLETED_WITH_ERRORS'
    assert all(d.status == 'FAILED' and not d.failure_retriable for d in case.documents.values())
    assert case.batch.manifest['expired_recovery']['failed_request_count'] == 2
    expected = 'CANCELLED_BATCH_RECOVERY_INCOMPLETE' if case.provider_state == 'JOB_STATE_CANCELLED' else 'EXPIRED_BATCH_RECOVERY_INCOMPLETE'
    assert all(d.failure_code == expected for d in case.documents.values())


def test_catch_up_finds_expired_batch_for_legacy_document_fallback(recovery_case):
    case = recovery_case
    batches.recover_expired_batches_for_document(case.db, assessment_id=case.assessment.id, document_id=next(iter(case.documents)))
    assert case.batch.manifest['expired_recovery']['status'] == 'COMPLETED'


def test_canceled_assessment_makes_no_recovery_calls(recovery_case):
    case = recovery_case
    case.assessment.status = 'CANCELED'
    with pytest.raises(ValueError, match='canceled'):
        batches.recover_expired_privilege_evidence_batch(case.db, batch_id=case.batch.id)
    assert not case.events


def test_recovery_guard_releases_waiting_connections_and_unlocks_on_exception(monkeypatch):
    events = []

    class Connection:
        def execution_options(self, **kwargs):
            return self
        def __enter__(self):
            events.append('connect')
            return self
        def __exit__(self, *args):
            events.append('close')
        def execute(self, statement, params):
            if 'try_advisory' in str(statement):
                events.append('try')
                return SimpleNamespace(scalar=lambda: events.count('try') > 1)
            events.append('unlock')

    db = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name='postgresql'), connect=Connection))
    monkeypatch.setattr(batches.time, 'sleep', lambda seconds: events.append('wait'))
    with pytest.raises(RuntimeError, match='interrupted'), batches._expired_recovery_guard(db, uuid.uuid4()):
        events.append('run')
        raise RuntimeError('interrupted')
    assert events == ['connect', 'try', 'close', 'wait', 'connect', 'try', 'run', 'unlock', 'close']


def test_legacy_document_preparation_recovers_before_fanout(monkeypatch):
    from app.workflows import evidence_assessments

    events = []
    aid = uuid.uuid4()
    prepared = SimpleNamespace(assessment=SimpleNamespace(id=aid, configuration_snapshot={'privilege_review_program_run_id': 'program'}))
    monkeypatch.setattr(evidence_assessments, 'SessionLocal', lambda: nullcontext(object()))
    monkeypatch.setattr(evidence_assessments, '_prepared_extraction', lambda *args, **kw: prepared)
    monkeypatch.setattr(batches, 'recover_expired_batches_for_document', lambda *args, **kw: events.append('recover'))
    monkeypatch.setattr(evidence_assessments, 'initialize_prepared_evidence_shadow', lambda *args: events.append('fanout') or {})
    evidence_assessments.prepare_extraction_fanout.__wrapped__(str(aid), 'document', 'actor')
    assert events == ['recover', 'fanout']


def test_recovery_json_checkpoints_do_not_mutate_previous_orm_values(recovery_case):
    case = recovery_case
    checkpoints = []

    def commit():
        recovery = case.batch.manifest.get('expired_recovery')
        if recovery:
            checkpoints.append(recovery)

    case.db.commit = commit
    batches.recover_expired_privilege_evidence_batch(case.db, batch_id=case.batch.id)
    # Sessions use expire_on_commit=False. Mutating a previous JSON value in
    # place would make ORM equality checks miss the next persisted checkpoint.
    assert checkpoints[0]['status'] == 'RUNNING'
    assert all(r['status'] == 'PENDING' for r in checkpoints[0]['requests'].values())
    assert checkpoints[-1]['status'] == 'COMPLETED'
    assert checkpoints[-1]['completed_request_count'] == 2


def test_legacy_transport_failure_reconciles_stale_provider_status_before_recovery(recovery_case, monkeypatch):
    case = recovery_case
    case.batch.provider_status = 'JOB_STATE_RUNNING'
    polls = []

    def poll(db, batch_id):
        polls.append(batch_id)
        case.batch.provider_status = 'JOB_STATE_EXPIRED'
        return 'JOB_STATE_EXPIRED'

    monkeypatch.setattr(batches, 'poll_privilege_evidence_batch', poll)
    batches.recover_expired_batches_for_document(case.db, assessment_id=case.assessment.id, document_id=next(iter(case.documents)))
    assert polls == [case.batch.id]
    assert case.batch.manifest['expired_recovery']['status'] == 'COMPLETED'


@pytest.mark.parametrize('state', ['JOB_STATE_RUNNING', 'JOB_STATE_PENDING'])
def test_partial_recovery_waits_for_terminal_provider_state(recovery_case, state):
    case = recovery_case
    case.batch.provider_status = state
    with pytest.raises(ValueError, match='expired or cancelled'):
        batches.recover_expired_privilege_evidence_batch(case.db, batch_id=case.batch.id)
    assert not case.events
