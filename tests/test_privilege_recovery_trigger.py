import uuid
from types import SimpleNamespace

import pytest

from scripts import recover_privilege_evidence_batches as trigger


def test_trigger_scopes_recovery_and_reuses_worker_queues(monkeypatch):
    aid, wid, actor = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    def batch(state, remote, recovery=None):
        return SimpleNamespace(id=uuid.uuid4(), provider_status=state, provider_batch_id=remote,
                               manifest={'mode': trigger.PRIVILEGE_BATCH_MANIFEST_MODE, 'expired_recovery': recovery})
    rows = [batch('JOB_STATE_EXPIRED', 'expired'), batch('JOB_STATE_RUNNING', 'cancelling'),
            batch('JOB_STATE_SUCCEEDED', 'success'), batch('JOB_STATE_EXPIRED', 'done', {'status': 'COMPLETED'})]
    enqueued = []
    class Database:
        commits = 0
        def get(self, model, key):
            if key == aid:
                return SimpleNamespace(status='SUMMARIZING', workflow_run_id=wid)
            return SimpleNamespace(initiated_by_user_id=actor)
        def scalars(self, statement):
            assert str(aid) == str(statement.compile().params['assessment_run_id_1'])
            return rows
        def commit(self):
            self.commits += 1
    db = Database()
    monkeypatch.setattr(trigger, 'get_settings', lambda: SimpleNamespace(dbos_enabled=True, dbos_application_name='app', definition_assessment_provider_batch_poll_seconds=15))
    monkeypatch.setattr(trigger, 'get_dbos_client', lambda: SimpleNamespace(enqueue_in_transaction=lambda *args: enqueued.append(args)))
    preview = trigger.enqueue_recovery_checks(db, assessment_id=aid, provider_ids={'cancelling'}, execute=False)
    assert len(preview) == 2 and not enqueued and db.commits == 0
    ids = trigger.enqueue_recovery_checks(db, assessment_id=aid, provider_ids={'cancelling'}, execute=True)
    assert ids == preview
    assert db.commits == 1
    assert [e[1]['workflow_id'] for e in enqueued] == ids
    assert all(e[1]['queue_name'] == 'privilege-evidence-status-checks' for e in enqueued)
    assert all(e[1]['workflow_name'] == 'privilege_evidence_status_check_v1' for e in enqueued)
    assert all(e[3:] == (str(actor), 15, 0) for e in enqueued)


@pytest.mark.parametrize('status', ['CANCELED', 'COMPLETED', 'FAILED'])
def test_trigger_does_not_reopen_terminal_assessment(status):
    db = SimpleNamespace(get=lambda *args: SimpleNamespace(status=status))
    with pytest.raises(ValueError, match='active'):
        trigger.enqueue_recovery_checks(db, assessment_id=uuid.uuid4(), provider_ids=set(), execute=True)
