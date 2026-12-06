import uuid
from contextlib import nullcontext
from types import SimpleNamespace

from app.search import service


def test_membership_sync_keeps_lock_transaction_alive_between_slow_bulk_pages(monkeypatch):
    batch = SimpleNamespace(id=uuid.uuid4(), matter_id=uuid.uuid4(), status='READY',
                            search_status='FAILED', search_error_message='connection refused')
    document_ids = [uuid.uuid4() for _ in range(3)]
    clock = [0]
    last_database_activity = [0]
    indexed = []

    def database_activity():
        if clock[0] - last_database_activity[0] >= 15:
            raise RuntimeError('idle-in-transaction timeout')
        last_database_activity[0] = clock[0]

    class Database:
        def get(self, model, key):
            database_activity()
            return batch
        def scalars(self, query):
            database_activity()
            return document_ids
        def scalar(self, query):
            database_activity()
        def execute(self, query):
            database_activity()
        def commit(self):
            database_activity()
        def rollback(self):
            last_database_activity[0] = clock[0]

    class Client:
        def bulk(self, index, operations):
            if clock[0] - last_database_activity[0] >= 15:
                raise RuntimeError('idle-in-transaction timeout')
            indexed.extend(row[1] for row in operations)
            clock[0] += 10
        def refresh(self, index):
            clock[0] += 1
        def close(self):
            pass

    db = Database()
    manager = SimpleNamespace(ensure=lambda matter_id: SimpleNamespace(index_name='active'),
                              _lock_matter_search=lambda matter_id: database_activity())
    monkeypatch.setattr(service, 'SessionLocal', lambda: nullcontext(db))
    monkeypatch.setattr(service, 'SearchIndexManager', lambda *args: manager)
    monkeypatch.setattr(service, 'OpenSearchClient', lambda settings: Client())
    service.sync_review_batch_search(batch.id, SimpleNamespace(search_enabled=True, search_bulk_batch_size=1))
    assert indexed == [str(value) for value in document_ids]
    assert batch.search_status == 'READY'
    assert batch.search_error_message is None
    assert clock[0] == 31
