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
    return tmp_path, inp, vid


def test_traversal_filename_does_not_escape_input_dir(dirs):
    root, inp, _ = dirs
    victim = root / "victim.txt"
    victim.write_text("keep me")
    assert main._delete_input_file("sid", {"filename": "../victim.txt"}) is True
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
