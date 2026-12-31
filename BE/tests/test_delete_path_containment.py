"""Delete must never unlink outside INPUT_DIR / VIDEOS_DIR.

The registry keeps the client-supplied display filename verbatim (only the physical
save path is sanitized), so a file uploaded as "../victim.txt" made
`_delete_input_file` unlink `INPUT_DIR/../victim.txt`.
"""
from pathlib import Path

import pytest

import app.main as main


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    inp = tmp_path / "input_docs"
    vid = tmp_path / "videos"
    inp.mkdir()
    vid.mkdir()
    monkeypatch.setattr(main, "INPUT_DIR", str(inp))
    monkeypatch.setattr(main, "VIDEOS_DIR", str(vid))
    monkeypatch.setattr(main, "SOURCE_REGISTRY_PATH", tmp_path / "source_registry.json")
    return tmp_path, inp, vid


def test_traversal_filename_does_not_escape_input_dir(dirs):
    root, inp, _ = dirs
    victim = root / "victim.txt"
    victim.write_text("keep me")
    assert main._delete_input_file("sid", {"filename": "../victim.txt"}) is False
    assert victim.exists()


def test_absolute_input_path_outside_input_dir_is_refused(dirs):
    root, inp, _ = dirs
    victim = root / "victim.txt"
    victim.write_text("keep me")
    main._delete_input_file("sid", {"input_path": str(victim)})
    assert victim.exists()


def test_normal_input_file_is_still_deleted(dirs):
    _, inp, _ = dirs
    f = inp / "report.pdf"
    f.write_bytes(b"x")
    assert main._delete_input_file("sid", {"filename": "report.pdf", "input_path": str(f)}) is True
    assert not f.exists()


def test_symlink_inside_input_dir_pointing_out_is_not_followed(dirs):
    root, inp, _ = dirs
    victim = root / "victim.txt"
    victim.write_text("keep me")
    (inp / "link.pdf").symlink_to(victim)
    main._delete_input_file("sid", {"filename": "link.pdf"})
    assert victim.exists()


def test_contained_path_helper(dirs):
    root, inp, vid = dirs
    assert main._contained_path(inp / "a.pdf", inp) is not None
    assert main._contained_path(inp / ".." / "x", inp) is None
    assert main._contained_path(root / "x", inp) is None
    assert main._contained_path(vid / "a.mp4", inp) is None


# DELETE-PD-001: delete only the exact file registered to the selected source.

def test_registered_input_path_is_the_only_candidate(dirs):
    _, inp, _ = dirs
    # Source A uploaded "a:b.pdf" (saved as a_b.pdf). Source B uploaded "a_b.pdf",
    # saved as a_b_2.pdf but keeping the display name "a_b.pdf".
    a = inp / "a_b.pdf"
    a.write_bytes(b"A")
    b = inp / "a_b_2.pdf"
    b.write_bytes(b"B")
    reg = {
        "A": {"filename": "a:b.pdf", "input_path": str(a)},
        "B": {"filename": "a_b.pdf", "input_path": str(b)},
    }
    assert main._delete_input_file_outcome("B", reg["B"], reg) == "deleted"
    assert not b.exists()
    assert a.exists(), "deleting B must not remove A's file through the filename fallback"


def test_legacy_fallback_is_noop_when_another_source_owns_the_file(dirs):
    _, inp, _ = dirs
    a = inp / "a_b.pdf"
    a.write_bytes(b"A")
    reg = {
        "A": {"filename": "a:b.pdf", "input_path": str(a)},
        "OLD": {"filename": "a_b.pdf"},  # legacy entry, no input_path
    }
    assert main._delete_input_file_outcome("OLD", reg["OLD"], reg) == "skipped"
    assert a.exists()


def test_legacy_fallback_deletes_unclaimed_file(dirs):
    _, inp, _ = dirs
    f = inp / "old.pdf"
    f.write_bytes(b"x")
    reg = {"OLD": {"filename": "old.pdf"}}
    assert main._delete_input_file_outcome("OLD", reg["OLD"], reg) == "deleted"
    assert not f.exists()


def test_outcomes_are_reported(dirs):
    root, inp, _ = dirs
    assert main._delete_input_file_outcome("x", {}, {}) == "missing"
    assert main._delete_input_file_outcome("x", {"input_path": str(inp / "gone.pdf")}, {}) == "missing"
    assert main._delete_input_file_outcome("x", {"input_path": str(root / "v.txt")}, {}) == "skipped"
    (inp / "dir.pdf").mkdir()
    assert main._delete_input_file_outcome("x", {"input_path": str(inp / "dir.pdf")}, {}) == "skipped"
    assert (inp / "dir.pdf").is_dir()


def test_delete_source_reports_input_file_outcomes(client, dirs, monkeypatch, tmp_path):
    """Legacy /delete-source must disclose skipped/failed input-file cleanup."""
    import json as _json
    _, inp, _ = dirs
    mine = inp / "doc_a.pdf"
    mine.write_bytes(b"A")
    meta = tmp_path / "index.json"
    meta.write_text(_json.dumps({"1": {"video": "videos/doc_a.mp4", "source_stem": "doc_a"}}))
    reg = {
        "idA": {"filename": "doc_a.pdf", "source_stem": "doc_a", "input_path": str(mine)},
        "idX": {"filename": "doc_a.pdf", "source_stem": "doc_a",
                "input_path": str(tmp_path / "outside.pdf")},
    }
    monkeypatch.setattr(main, "INDEX_META_JSON_PATH", meta)
    monkeypatch.setattr(main, "_load_source_registry", lambda: dict(reg))
    monkeypatch.setattr(main, "_save_source_registry", lambda r: None)
    monkeypatch.setattr(main, "delete_source_from_index", lambda stored: None)
    monkeypatch.setattr(main, "_auth_protect_enabled", lambda: False)
    resp = client.post("/delete-source", json={"video": "doc_a"})
    assert resp.status_code == 200
    assert resp.get_json()["input_file_outcomes"] == {"idA": "deleted", "idX": "skipped"}
    assert not mine.exists()
