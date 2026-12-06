import uuid

from app import privilege_adjudication_identity as identity_matching


def test_matches_unique_names_and_addresses_with_family_provenance(monkeypatch):
    target, sibling, other, related_item = [uuid.uuid4() for _ in range(4)]
    sara, carol, alex1, alex2 = [str(uuid.uuid4()) for _ in range(4)]
    identity = {
        "entities": [
            {"id": sara, "entity_type": "PERSON", "display_name": "Sara Shackleton", "title": "Senior Counsel"},
            {
                "id": carol,
                "entity_type": "PERSON",
                "display_name": "Carol St. Clair",
                "email": "carol@example.com",
                "title": "Assistant General Counsel",
            },
            {"id": alex1, "entity_type": "PERSON", "display_name": "Alex Holt", "title": "Counsel"},
            {"id": alex2, "entity_type": "PERSON", "display_name": "Alex Holt", "email": "alex.holt@example.org"},
        ],
    }
    packets = {
        "packets": [
            {
                "family_key": "family1",
                "review_target_document_ids": [str(target), str(sibling)],
                "members": [
                    {
                        "matter_document_id": str(target),
                        "email": {
                            "sender": "Shackleton, Sara",
                            "recipients": {
                                "TO": ["Alex Holt", "Alex Holt <alex.holt@example.org>"],
                                "CC": ["Carol St Clair <different@example.com>"],
                            },
                        },
                    },
                    {
                        "collection_item_id": str(related_item),
                        "matter_document_id": None,
                        "email": {
                            "sender": "Carol St Clair",
                        },
                    },
                ],
            },
            {"family_key": "family2", "review_target_document_ids": [str(other)], "members": []},
        ],
    }
    indexed = identity_matching.build_family_identity_signals(packets, identity)
    monkeypatch.setattr(identity_matching, "_load_family_identity_signals", lambda *args: indexed)
    reference = {"artifact_id": str(uuid.uuid4()), "content_hash": "hash"}
    configuration = {
        "adjudication_identity_context": reference,
        "privilege_evidence_packets": reference,
        "review_program_id": str(uuid.uuid4()),
    }
    scope = {field: uuid.uuid4() for field in ("matter_id", "actor_user_id", "tenant_id", "client_id")}
    signals = identity_matching.load_adjudication_identity_signals(
        configuration=configuration,
        target_document_id=target,
        **scope,
    )
    assert {(str(row.entity_id), row.header, row.matched_by, row.source_is_target) for row in signals} == {
        (sara, "FROM", "CONFIRMED_NAME", True),
        (alex2, "TO", "EMAIL", True),
        (carol, "FROM", "CONFIRMED_NAME", False),
    }
    assert next(row for row in signals if str(row.entity_id) == carol).source_collection_item_id == related_item
    assert (
        identity_matching.load_adjudication_identity_signals(
            configuration=configuration,
            target_document_id=other,
            **scope,
        )
        == ()
    )
