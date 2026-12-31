"""Owner-bound adaptation of StudyMap d8b3e0d2 test_mr_pr1c_memory_tree_safety."""
import json
from dataclasses import replace
from unittest.mock import Mock

import faiss
import numpy as np
import pytest

from app.domains.auth.query_scope import authorize_sources
from app.domains.memory import tree
from app.domains.retrieval.owner_retriever import OwnerScopedRetriever
from app.domains.vectorstore import chunk_text_store
from app.domains.vectorstore.owner_index import text_digest


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    for key in ("MEMORY_TREE_ROUTE_POLICY", "MEMORY_TREE_MIN_SIMILARITY",
                "MEMORY_TREE_THRESHOLD_IDENTITY"):
        monkeypatch.delenv(key, raising=False)
    registry = tmp_path / "sources.json"
    registry.write_text(json.dumps({
        "a": dict(user_id="alice", status="ready", source_stem="alpha"),
        "b": dict(user_id="bob", status="ready", source_stem="beta"),
    }))
    rows = {str(i): dict(source_id="a", source_stem="alpha", text=str(i) * 600)
            for i in range(7)}
    rows["7"] = dict(source_id="b", source_stem="beta", text="foreign")
    rows["8"] = dict(source_stem="alpha", text="unbound")
    (tmp_path / "index.json").write_text(json.dumps(rows))
    _, grant = authorize_sources(registry, user_id="alice", raw_sources=["alpha"])
    retriever = OwnerScopedRetriever(registry_path=registry, index_dir=tmp_path,
                                     video_root=tmp_path, user_id="alice", expected_grant=grant)
    index = faiss.IndexFlatL2(2)
    index.add(np.eye(2, dtype="float32"))
    nodes = [dict(memory_id="same", tree_id=s, type="document", source_stem=s)
             for s in ("beta", "alpha")]
    trees = [dict(**row, nodes=[dict(**row, chunk_refs=[7, 8, 90, 0, 0, *range(1, 7)],
                                     summary="unsafe")]) for row in reversed(nodes)]
    model = Mock()
    model.encode.return_value = np.array([[1., 0.]])
    monkeypatch.setattr(tree, "_require_mem_model", lambda: model)
    monkeypatch.setattr(tree, "_load_memory_index", lambda: (
        index, dict(nodes=nodes, embedding_model_name=tree._get_current_model_name())))
    monkeypatch.setattr(tree, "_load_memory_trees", lambda: trees)
    monkeypatch.setattr(tree, "ask_ai", Mock(return_value="answer"))
    monkeypatch.setattr(chunk_text_store, "get_text", lambda *a: pytest.fail("legacy read"))
    return retriever


def test_exact_prompt_and_evidence(corpus):
    cand = tree.find_memory_candidates("Tóm tắt", ["alpha"], retriever=corpus)
    tree.ask_ai.assert_not_called()
    assert cand["best_similarity"] == pytest.approx(1 / 3)
    out = tree.answer_from_memory_candidates("Tóm tắt", cand, retriever=corpus)
    tree.ask_ai.assert_called_once()
    prompt = tree.ask_ai.call_args.args[0]
    assert out["answer"] == "answer"
    assert out["evidence_chunk_ids"] == list("01234")
    assert out["evidence"] == [dict(chunk_id=i, stem="alpha", text=i * 400) for i in "01234"]
    assert all(i * 400 in prompt and i * 401 not in prompt for i in "01234")
    assert all(x not in prompt for x in ("foreign", "unsafe", "unbound", "55555"))


@pytest.mark.parametrize("attack", ["grant", "index", "revoke", "node", "text", "cancel", "missing"])
def test_no_generation_on_invalid_candidate(corpus, attack):
    cand = tree.find_memory_candidates("Tóm tắt", retriever=corpus)
    if attack == "grant":
        corpus.expected_grant = replace(corpus.expected_grant, documents=(("b", "beta"),))
    elif attack == "index":
        (corpus.index_dir / "index.json").write_text("{}")
    elif attack == "revoke":
        corpus.registry_path.write_text("{}")
    elif attack == "node":
        cand["top_nodes"][0]["summary"] = "foreign"
    elif attack == "text":
        cand["evidence_chunks"][0]["text"] = "foreign"
    elif attack == "missing":
        corpus = None
    assert tree.answer_from_memory_candidates("Tóm tắt", cand, retriever=corpus,
                                              cancel_cb=lambda: attack == "cancel") is None
    tree.ask_ai.assert_not_called()


@pytest.mark.parametrize("payload", ["verified", None, "wrong"])
def test_bound_qr_only(corpus, payload):
    path = corpus.video_root / "alpha_20250101_000000.mp4"
    path.touch()
    (corpus.index_dir / "index.json").write_text(json.dumps({
        "0": dict(source_id="a", source_stem="alpha", video=path.name, frame_index=0,
                  text_sha256=text_digest("verified"))}))
    corpus.decode_frame = Mock(return_value=payload)
    cand = tree.find_memory_candidates("Tóm tắt", retriever=corpus)
    corpus.decode_frame.assert_not_called()
    out = tree.answer_from_memory_candidates("Tóm tắt", cand, retriever=corpus)
    corpus.decode_frame.assert_called_once_with(str(path), 0)
    if payload == "verified":
        assert out["evidence"] == [dict(chunk_id="0", stem="alpha", text=payload)]
    else:
        assert out is None
        tree.ask_ai.assert_not_called()


def test_route_and_identity(corpus, monkeypatch):
    q = "Thủ đô của Pháp là gì?"
    assert tree.find_memory_candidates(q) is None
    for selection in ([], ["beta"]):
        assert tree.find_memory_candidates(q, selection, retriever=corpus) is None
    assert tree.find_memory_candidates("ở đâu", retriever=corpus) is None
    monkeypatch.setenv("MEMORY_TREE_MIN_SIMILARITY", "0.3")
    monkeypatch.setenv("MEMORY_TREE_THRESHOLD_IDENTITY", "other")
    cand = tree.find_memory_candidates(q, retriever=corpus)
    assert cand["route"] == "hybrid"
    cand["route"] = "memory"
    assert tree.answer_from_memory_candidates(q, cand, retriever=corpus) is None
    tree.ask_ai.assert_not_called()
    monkeypatch.setenv("MEMORY_TREE_THRESHOLD_IDENTITY", tree._identity_label())
    assert tree.find_memory_candidates(q, retriever=corpus)["route"] == "memory"
    monkeypatch.setenv("MEMORY_TREE_MIN_SIMILARITY", "0.9")
    assert tree.find_memory_candidates(q, retriever=corpus)["route"] == "hybrid"
    monkeypatch.setenv("MEMORY_TREE_ROUTE_POLICY", "legacy")
    assert tree.find_memory_candidates(q, retriever=corpus)["route"] == "memory"
    assert tree.find_memory_candidates(q, ["beta"], retriever=corpus) is None


def test_legacy_entry_point(corpus, monkeypatch):
    monkeypatch.setattr(tree, "_load_index_meta", lambda: {"0": {"text": "legacy"}})
    monkeypatch.setattr(chunk_text_store, "get_text", lambda cid: "legacy")
    assert tree.query_with_memory_tree("Tóm tắt", ["alpha"], 1)["answer"] == "answer"


@pytest.mark.parametrize("q", ["Tóm tắt", "Các ý chính của tài liệu là gì?", "Nội dung chính là gì?",
                               "Tóm tắt bài giảng này", "Video này nói về gì?"])
def test_document_scoped_summaries_still_use_the_tree(corpus, q):
    cand = tree.find_memory_candidates(q, ["alpha"], retriever=corpus)
    assert cand["route"] == "memory", q


@pytest.mark.parametrize("q,expected", [
    ("So sánh A nói về gì và B nói về gì", "compare"),
    ("Phân tích chi tiết phần A nói về gì", "detail"),
    ("Tại sao chương 2 nói về điều gì", "why"),
    ("Tài liệu này nói về gì?", "overview"),
])
def test_noi_ve_gi_does_not_override_task_intent(q, expected):
    """P2: the "nói về gì" overview rule must not win over compare/detail/why."""
    assert tree._classify_query_type(q) == expected


@pytest.mark.parametrize("q", ["Tóm tắt chương trình vũ trụ của NASA", "Tóm tắt video games",
                               "Tóm tắt thủ đô của Pháp", "Tóm tắt lịch sử Python"])
def test_topic_words_inside_summary_go_hybrid(corpus, q):
    """Delta P1: a doc noun ("chương", "video") inside a topic must not mark the
    question as document-scoped."""
    assert tree._is_document_scoped(q) is False, q
    assert tree.find_memory_candidates(q, ["alpha"], retriever=corpus)["route"] == "hybrid", q


@pytest.mark.parametrize("q", ["Tóm tắt PDF này", "Tóm tắt nguồn đã chọn", "Tóm tắt nó",
                               "Nội dung chính của chương 2 này", "Tóm tắt", "Nội dung chính là gì?",
                               "Tóm tắt tài liệu này ngắn gọn", "Tóm tắt tài liệu này bằng ba ý"])
def test_selected_item_references_are_document_scoped(q):
    """Delta P2: common references to the selected source stay on the tree."""
    assert tree._is_document_scoped(q) is True, q


@pytest.mark.parametrize("q", ["Tóm tắt video về giáo trình", "Tóm tắt tài liệu",
                               "Tóm tắt nội dung của video về giáo trình"])
def test_document_noun_without_deictic_is_not_trusted(q):
    """A document noun with no "này/đó/đã chọn/nó" may be the topic itself."""
    assert tree._is_document_scoped(q) is False, q


def test_real_qr_generation_and_revocation(corpus, monkeypatch):
    import qrcode
    from app.domains.ingest import video_utils

    monkeypatch.setattr(video_utils, "VIDEOS_DIR", str(corpus.video_root))
    pixels = np.asarray(qrcode.make("qr snippet").convert("RGB"))
    video = video_utils.save_qr_frames_to_video([pixels], prefix="alpha")
    (corpus.index_dir / "index.json").write_text(json.dumps({
        "0": dict(source_id="a", source_stem="alpha", video=str(video), frame_index=0,
                  text_sha256=text_digest("qr snippet"))}))
    cand = tree.find_memory_candidates("Tóm tắt", retriever=corpus)
    out = tree.answer_from_memory_candidates("Tóm tắt", cand, retriever=corpus)
    assert out["evidence"][0]["text"] == "qr snippet"
    assert "qr snippet" in tree.ask_ai.call_args.args[0]

    def revoke(*args, **kwargs):
        corpus.registry_path.write_text("{}")
        return "discard"

    tree.ask_ai.side_effect = revoke
    assert tree.answer_from_memory_candidates("Tóm tắt", cand, retriever=corpus) is None
