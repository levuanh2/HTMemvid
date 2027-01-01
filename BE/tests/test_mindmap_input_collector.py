import json
from app.domains.mindmap import input_collector as ic
from app.domains.vectorstore import chunk_text_store


def _write_meta(tmp_path, meta):
    p = tmp_path / "index.json"
    p.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return p


def test_collects_matching_source_with_store_text(tmp_path, monkeypatch):
    monkeypatch.setattr(chunk_text_store, "get_text", lambda cid: f"text-{cid}")
    meta = {
        "0": {"source_stem": "bao_cao_docx", "video": "v.mp4", "heading_path": "1. Mở đầu"},
        "1": {"source_stem": "khac_docx", "video": "k.mp4"},
    }
    out = ic.collect_mindmap_input(_write_meta(tmp_path, meta), ["bao_cao_docx"])
    assert out["sources"] == ["bao_cao_docx"]
    assert len(out["chunks"]) == 1
    c = out["chunks"][0]
    assert c["text"] == "text-0" and c["heading_path"] == "1. Mở đầu" and c["chunk_keys"] == ["0"]


def test_merges_subchunks_by_parent(tmp_path, monkeypatch):
    # Dạng dữ liệu THẬT của ingest: mọi phần đều is_subchunk, parent_id là số thứ tự QR
    # (không phải khoá chunk). Nhóm nằm ở vị trí phần đầu, lấy heading của phần đầu.
    monkeypatch.setattr(chunk_text_store, "get_text", lambda cid: f"t{cid} ")
    meta = {
        "10": {"source_stem": "a_docx", "heading_path": "H0"},
        "11": {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "11", "sub_order": 2, "heading_path": "H1"},
        "12": {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "11", "sub_order": 1, "heading_path": "H1"},
        "13": {"source_stem": "a_docx", "heading_path": "H2"},
    }
    out = ic.collect_mindmap_input(_write_meta(tmp_path, meta), ["a_docx"])
    assert [c["heading_path"] for c in out["chunks"]] == ["H0", "H1", "H2"]
    c = out["chunks"][1]
    assert c["text"] == "t12 t11"          # theo sub_order, khoảng trắng của phần giữ nguyên
    assert c["chunk_keys"] == ["12", "11"]
    assert c["key"] == "12"


def test_subchunks_never_attach_to_chunk_whose_key_equals_parent_id(tmp_path, monkeypatch):
    # Tái hiện lỗi mất mục: chunk 0 tách 2 phần (parent 0), chunk "2" không tách, chunk 2 của
    # tài liệu (parent_id "2", mục H4) tách 2 phần. Bản cũ gộp mục H4 vào chunk khoá "2" (H2).
    monkeypatch.setattr(chunk_text_store, "get_text", lambda cid: f"t{cid}")
    meta = {
        "0": {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "0", "sub_order": 1, "heading_path": "H1"},
        "1": {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "0", "sub_order": 2, "heading_path": "H1"},
        "2": {"source_stem": "a_docx", "heading_path": "H2"},
        "3": {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "2", "sub_order": 1, "heading_path": "H4"},
        "4": {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "2", "sub_order": 2, "heading_path": "H4"},
    }
    out = ic.collect_mindmap_input(_write_meta(tmp_path, meta), ["a_docx"])
    assert [(c["heading_path"], c["chunk_keys"]) for c in out["chunks"]] == [
        ("H1", ["0", "1"]), ("H2", ["2"]), ("H4", ["3", "4"])]


def test_same_parent_id_in_two_sources_is_not_merged(tmp_path, monkeypatch):
    monkeypatch.setattr(chunk_text_store, "get_text", lambda cid: f"t{cid}")
    meta = {
        "0": {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "7", "sub_order": 1},
        "1": {"source_stem": "b_docx", "is_subchunk": True, "parent_id": "7", "sub_order": 1},
    }
    out = ic.collect_mindmap_input(_write_meta(tmp_path, meta), ["a_docx", "b_docx"])
    assert [c["chunk_keys"] for c in out["chunks"]] == [["0"], ["1"]]


def test_tree_sections_included(tmp_path, monkeypatch):
    monkeypatch.setattr(chunk_text_store, "get_text", lambda cid: "t")
    monkeypatch.setattr(ic, "_load_tree_sections", lambda stems: [{"title": "Tổng quan", "chunk_refs": ["0"]}])
    meta = {"0": {"source_stem": "a_docx"}}
    out = ic.collect_mindmap_input(_write_meta(tmp_path, meta), ["a_docx"])
    assert out["tree_sections"] == [{"title": "Tổng quan", "chunk_refs": ["0"]}]


def test_title_single_vs_multi(tmp_path, monkeypatch):
    monkeypatch.setattr(chunk_text_store, "get_text", lambda cid: "t")
    p = _write_meta(tmp_path, {"0": {"source_stem": "bao_cao_docx"}})
    assert ic.collect_mindmap_input(p, ["bao_cao.docx"])["title"] == "bao_cao"
    out = ic.collect_mindmap_input(p, ["a.docx", "b.docx", "c.docx", "d.docx"])
    assert out["title"].startswith("Tổng hợp:")


def test_collects_pointer_metadata_when_present_additive(tmp_path, monkeypatch):
    # Summary v3 Phase 2: page/source_id/chunk_index propagate KHI CÓ; vắng khi thiếu.
    # Field mindmap (heading_path/chunk_keys/text) KHÔNG đổi → skeleton vẫn build được.
    monkeypatch.setattr(chunk_text_store, "get_text", lambda cid: f"t{cid}")
    meta = {
        "0": {"source_stem": "a_docx", "video": "a.mp4", "heading_path": "1. A",
              "source_id": "src-a", "page": 3, "chunk_index": 12},
        "1": {"source_stem": "a_docx", "heading_path": "2. B"},   # thiếu page/source_id/chunk_index
    }
    out = ic.collect_mindmap_input(_write_meta(tmp_path, meta), ["a_docx"])
    by_key = {c["key"]: c for c in out["chunks"]}
    c0 = by_key["0"]
    assert c0["source_stem"] == "a_docx" and c0["source_id"] == "src-a"
    assert c0["page"] == 3 and c0["chunk_index"] == 12
    assert c0["heading_path"] == "1. A" and c0["chunk_keys"] == ["0"]   # mindmap fields intact
    c1 = by_key["1"]
    assert "page" not in c1 and "source_id" not in c1 and "chunk_index" not in c1  # additive
    assert c1["source_stem"] == "a_docx"


def test_split_chunk_group_excludes_empty_parts(tmp_path, monkeypatch):
    # phần 21 rỗng text phải bị loại khỏi chunk_keys; khoá nhóm là phần đầu có text
    monkeypatch.setattr(chunk_text_store, "get_text", lambda cid: "" if cid == 21 else f"t{cid}. ")
    meta = {
        "20": {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "99", "sub_order": 2},
        "21": {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "99", "sub_order": 1},
        "22": {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "99", "sub_order": 3},
    }
    out = ic.collect_mindmap_input(_write_meta(tmp_path, meta), ["a_docx"])
    assert len(out["chunks"]) == 1
    c = out["chunks"][0]
    assert c["key"] == "20"
    assert c["text"] == "t20. t22."
    assert c["chunk_keys"] == ["20", "22"]


def test_legacy_stripped_sentence_parts_get_a_space(tmp_path, monkeypatch):
    texts = {0: "Câu một.", 1: "Câu hai."}
    monkeypatch.setattr(chunk_text_store, "get_text", lambda cid: texts[cid])
    meta = {str(i): {"source_stem": "a_docx", "is_subchunk": True, "parent_id": "5", "sub_order": i + 1}
            for i in range(2)}
    out = ic.collect_mindmap_input(_write_meta(tmp_path, meta), ["a_docx"])
    assert out["chunks"][0]["text"] == "Câu một. Câu hai."
