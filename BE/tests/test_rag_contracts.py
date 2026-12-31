"""Contract tests for the three Round 2 RAG value types."""
from __future__ import annotations

import json
from dataclasses import FrozenInstanceError, replace

import pytest

from shared.interfaces.rag import AuthorizedScope, EvidenceItem, EvidenceSet


def scope(stems=("First.pdf", "Second.pdf"), *, all_sources=False, auth=False, user_id=None):
    return AuthorizedScope.from_authorized(
        user_id, stems, all_sources=all_sources, auth_protected=auth)


def item(number: int, stem: str = "First.pdf", **overrides) -> EvidenceItem:
    fields = {"chunk_id": f"chunk-{number}", "source_stem": stem, "text": f"text {number}",
              "retrieval_score": 0.2, "rerank_score": None,
              "legacy_embedding_id": number, "rank": number}
    fields.update(overrides)
    return EvidenceItem(**fields)


def test_scope_factory_and_direct_constructor_guard():
    with pytest.raises((TypeError, ValueError)):
        AuthorizedScope(None, ("first_pdf",), False, False, "public")
    authorized = scope()
    assert authorized.source_stems == ("first_pdf", "second_pdf")
    assert authorized.allows("folder/First.pdf")
    with pytest.raises(FrozenInstanceError):
        authorized.cache_scope = "changed"
    with pytest.raises(ValueError):
        replace(authorized, source_stems=("other_pdf",))


def test_scope_empty_and_all_sources_are_explicit():
    assert not scope((), all_sources=False).allows("anything")
    assert scope((), all_sources=True).allows("anything")
    owned = scope(("First.pdf",), all_sources=True, auth=True, user_id="u1")
    assert owned.allows("First.pdf")
    assert not owned.allows("Second.pdf")  # auth all_sources means listed owned stems


def test_auth_protected_requires_user_and_nonpublic_cache():
    with pytest.raises(ValueError):
        scope(auth=True)
    with pytest.raises(ValueError):
        AuthorizedScope.from_authorized("u1", ("First.pdf",), all_sources=False,
                                        auth_protected=True, cache_scope="public")
    assert scope(auth=True, user_id="u1").cache_scope != "public"


def test_scope_json_roundtrip_revalidates():
    original = scope(auth=True, user_id="u1")
    assert AuthorizedScope.from_json(original.to_json()) == original
    assert json.dumps(original.to_dict())
    bad = original.to_dict() | {"cache_scope": "public"}
    with pytest.raises(ValueError):
        AuthorizedScope.from_json(json.dumps(bad))
    with pytest.raises(ValueError):
        AuthorizedScope.from_json(json.dumps(bad | {"auth_protected": False}))


def test_evidence_item_validation_and_json():
    assert item(1).source_stem == "first_pdf"
    assert json.dumps(item(1).to_dict())
    for changes in ({"chunk_id": ""}, {"source_stem": ""},
                    {"retrieval_score": float("nan")}, {"retrieval_score": float("inf")},
                    {"rerank_score": -0.01}, {"rerank_score": 1.01},
                    {"rerank_score": float("nan")}):
        with pytest.raises((TypeError, ValueError)):
            item(1, **changes)


def test_evidence_set_rejects_out_of_scope_and_duplicate_ids():
    with pytest.raises(ValueError):
        EvidenceSet(scope(), (item(1, "Other.pdf"),), "retrieval", None)
    with pytest.raises(ValueError):
        EvidenceSet(scope(), (item(1), item(1)), "retrieval", None)


def test_rerank_reorders_cuts_and_cannot_add_or_change_items():
    original = EvidenceSet(scope(), (item(1), item(2), item(3)), "retrieval", None)
    ranked = original.then_rerank([2, 0], [0.9, 0.3], "applied")
    assert [x.chunk_id for x in ranked.items] == ["chunk-3", "chunk-1"]
    assert [x.rank for x in ranked.items] == [1, 2]
    assert [x.rerank_score for x in ranked.items] == [0.9, 0.3]
    assert original.items[0].rerank_score is None
    for indices in ([0, 0], [3], [-1], [0, item(4)], [replace(item(1), text="changed")]):
        with pytest.raises((TypeError, ValueError)):
            original.then_rerank(indices, None, "fallback")
    with pytest.raises(ValueError):
        original.then_rerank([0], [0.2], "fallback")
    with pytest.raises(ValueError):
        original.then_rerank([0], [0.2, 0.3], "applied")
    reordered = original.reorder_by([1, 0])
    assert reordered.items[0].chunk_id == original.items[1].chunk_id
    assert reordered.items[0].text == original.items[1].text
    assert reordered.items[0].rank == 1


def test_legacy_projection_roundtrip_two_documents_six_chunks():
    items = tuple(item(i, "First.pdf" if i <= 3 else "Second.pdf") for i in range(1, 7))
    original = EvidenceSet(scope(), items, "retrieval", None)
    legacy = original.to_legacy_lists()
    assert len(legacy["retrieved_chunks"]) == len(legacy["retrieved_chunk_ids"]) == 6
    assert len(legacy["retrieved_stems"]) == 6
    assert legacy["rerank_scores"] == []
    assert legacy["retrieved_sources"] == ["first_pdf", "second_pdf"]
    rebuilt = EvidenceSet.from_legacy_lists(scope(), legacy)
    assert rebuilt.to_legacy_lists() == legacy
    assert json.dumps(original.to_dict())
    with pytest.raises(ValueError):
        EvidenceSet.from_legacy_lists(scope(), legacy | {"retrieved_stems": ["first_pdf"]})
    with pytest.raises(ValueError):
        EvidenceSet.from_legacy_lists(scope(), legacy | {"retrieved_sources": ["second_pdf", "first_pdf"]})


def test_legacy_applied_scores_and_fallback_semantics():
    original = EvidenceSet(scope(), (item(1), item(2)), "retrieval", None)
    ranked = original.then_rerank([1, 0], [0.8, 0.2], "applied")
    legacy = ranked.to_legacy_lists()
    assert legacy["rerank_scores"] == [0.8, 0.2]
    assert EvidenceSet.from_legacy_lists(scope(), legacy | {"rerank_status": "applied"}).to_legacy_lists() == legacy
    with pytest.raises(ValueError):
        EvidenceSet.from_legacy_lists(scope(), legacy | {"rerank_status": "fallback"})


# ---- review agy (65d139bf) -----------------------------------------------------

def test_scope_cannot_be_widened_by_dict_subclass_pickle_or_replace():
    import copy, dataclasses, pickle
    s = scope()
    assert not hasattr(s, "__dict__")
    with pytest.raises(TypeError):
        class Wider(AuthorizedScope):
            pass
    for clone in (pickle.loads(pickle.dumps(s)), copy.copy(s), copy.deepcopy(s)):
        assert clone == s and type(clone) is AuthorizedScope
    with pytest.raises((ValueError, TypeError)):
        dataclasses.replace(s, all_sources=True)


def test_pickle_of_a_forged_payload_is_revalidated():
    import pickle
    s = scope(user_id="user-a", auth=True)
    payload = pickle.dumps(s).replace(b"user-a", b"public")
    with pytest.raises(ValueError):
        pickle.loads(payload)


def test_user_id_public_is_rejected():
    with pytest.raises(ValueError):
        AuthorizedScope.from_authorized("public", ["a.pdf"], all_sources=False, auth_protected=True)
    with pytest.raises(ValueError):
        AuthorizedScope.from_authorized(" Public ", ["a.pdf"], all_sources=False, auth_protected=False)


def test_allows_rejects_non_string():
    assert scope().allows(123) is False and scope().allows(None) is False


def test_applied_status_requires_scores_and_scores_must_be_a_sequence():
    s = scope()
    base = EvidenceSet(s, (item(1),), "retrieval", None)
    with pytest.raises(ValueError):
        EvidenceSet(s, base.items, "rerank", "applied")
    with pytest.raises(ValueError):
        base.then_rerank([0], None, "applied")
    with pytest.raises(TypeError):
        base.then_rerank([0], {0: 0.5}, "applied")
    legacy = base.to_legacy_lists() | {"rerank_status": "applied"}
    with pytest.raises(ValueError):
        EvidenceSet.from_legacy_lists(s, legacy)


def test_duplicate_legacy_embedding_id_is_rejected():
    s = scope()
    a = item(1, legacy_embedding_id=7)
    b = item(2, legacy_embedding_id=7)
    with pytest.raises(ValueError):
        EvidenceSet(s, (a, b), "retrieval", None)


def test_legacy_projection_carries_status_and_round_trips():
    s = scope()
    base = EvidenceSet(s, (item(1), item(2)), "retrieval", None)
    for ranked in (base.then_rerank([1, 0], [0.9, 0.2], "applied"), base.then_rerank([1, 0], None, "fallback")):
        legacy = ranked.to_legacy_lists()
        assert legacy["rerank_status"] == ranked.rerank_status
        assert EvidenceSet.from_legacy_lists(s, legacy).to_legacy_lists() == legacy
