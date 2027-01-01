import json
import os
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.domains.vectorstore.store import append_to_index
from app.domains.ingest.video_utils import decode_frame, decode_video_qr_payloads, parse_qr_payload, qr_checksum
from shared.source_id import canonical_source_stem


def _parse_qr_text(decoded_text: str) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """
    Parse decoded QR payload (định dạng mới có "]" và định dạng cũ thiếu "]"):
    [METADATA:parent=...,order=...,total=...,video=...,ts=...,checksum=...] <chunk_text>
    """
    if not decoded_text or not isinstance(decoded_text, str):
        return None, None
    meta, chunk_text = parse_qr_payload(decoded_text)
    if not meta or chunk_text is None:
        return None, None
    return meta, chunk_text


def _checksum16(text: str) -> str:
    return qr_checksum(text)


def _order_to_tuple(order_raw: Optional[str], fallback_rank: int) -> Tuple[int, int, int]:
    """
    Convert order like:
      - "3" -> (3, 0, fallback_rank)
      - "2.5" -> (2, 5, fallback_rank)
    """
    if not order_raw:
        return (10**9, 0, fallback_rank)
    s = str(order_raw).strip()
    if not s:
        return (10**9, 0, fallback_rank)
    parts = s.split(".")
    try:
        a = int(parts[0])
        b = int(parts[1]) if len(parts) > 1 else 0
        return (a, b, fallback_rank)
    except Exception:
        return (10**9, 0, fallback_rank)


def _load_old_rows(index_json: Path) -> Tuple[Dict[Tuple[str, int], Tuple[int, Dict[str, Any]]], List[int]]:
    """(tên file video, frame) -> (chunk_id, metadata) của index hiện có, và mọi chunk_id cũ.

    Dựng lại từ video chỉ khôi phục được VĂN BẢN; source_id, source_stem, heading_path, metadata
    tài liệu và chính chunk_id nằm ở index. Khi index cũ còn, ghép theo (video, frame) để giữ
    nguyên chúng; không thì sơ đồ tư duy / tóm tắt / Memory Tree đã lưu trỏ nhầm đoạn và
    phạm vi chủ sở hữu loại mọi dòng (thiếu source_id)."""
    rows: Dict[Tuple[str, int], Tuple[int, Dict[str, Any]]] = {}
    ids: List[int] = []
    if not index_json.exists():
        return rows, ids
    try:
        meta = json.loads(index_json.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return rows, ids
    for k, v in meta.items():
        if not (isinstance(k, str) and k.isdigit() and isinstance(v, dict)):
            continue
        ids.append(int(k))
        # Logical identity: `qr_frame` (the frame the ingest wrote, header `frame` for fmt=2),
        # kept apart from the physical seek pointer `frame_index` (QR-PD-009). Rows from before
        # `qr_frame` existed were written by the ingest, whose frame_index IS the logical frame.
        video = v.get("video")
        frame = v.get("qr_frame") if isinstance(v.get("qr_frame"), int) else v.get("frame_index")
        if isinstance(video, str) and video and isinstance(frame, int) and frame >= 0:
            rows[(Path(video.replace("\\", "/")).name, frame)] = (int(k), v)
    return rows, ids


def _registry_identity(index_dir: Path, video_file: str) -> Dict[str, str]:
    """source_id/source_stem của video khi registry có ĐÚNG MỘT nguồn cùng canonical stem."""
    try:
        reg = json.loads((index_dir / "source_registry.json").read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}
    stem = canonical_source_stem(video_file)
    hits = [(sid, info) for sid, info in reg.items() if isinstance(info, dict) and
            canonical_source_stem(info.get("source_stem") or info.get("filename") or "") == stem]
    if len(hits) != 1:
        return {}
    sid, info = hits[0]
    return {"source_id": str(sid), "source_stem": canonical_source_stem(info.get("source_stem") or info.get("filename") or "")}


_QUERYABLE_STATUSES = ("index_ready", "ready")  # both answer can_query in main.py


def _source_key(source_id: Any, stem: Any) -> Tuple[str, str]:
    return (str(source_id or ""), canonical_source_stem(str(stem or "")))


def _expected_sources(index_json: Path, index_dir: Path) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Every source a rebuild must account for, read BEFORE anything is changed (QR-PD-010).

    A source counts when the current index has rows for it, or the registry lists it as
    queryable (index_ready or ready). A source accepted without a QR copy
    (capability qr_recovery=false) has no video to scan, so without this inventory the
    rebuild published an index without it and still reported ok."""
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    try:
        meta = json.loads(index_json.read_text(encoding="utf-8")) if index_json.exists() else {}
    except (OSError, ValueError):
        meta = {}
    for k, v in (meta or {}).items():
        if not (isinstance(k, str) and k.isdigit() and isinstance(v, dict)):
            continue
        stem = v.get("source_stem") or Path(str(v.get("video") or "").replace("\\", "/")).stem
        if not (v.get("source_id") or stem):
            continue
        e = out.setdefault(_source_key(v.get("source_id"), stem),
                           {"source_id": v.get("source_id"), "source_stem": canonical_source_stem(str(stem)),
                            "rows": 0, "status": None})
        e["rows"] += 1
    try:
        reg = json.loads((index_dir / "source_registry.json").read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        reg = {}
    for sid, info in reg.items():
        if not isinstance(info, dict) or info.get("status") not in _QUERYABLE_STATUSES:
            continue
        caps = info.get("capabilities") if isinstance(info.get("capabilities"), dict) else {}
        if caps.get("chunk_query") is False:
            continue
        stem = info.get("source_stem") or info.get("filename") or ""
        key = _source_key(sid, stem)
        # An index row without source_id for the same stem is the same source.
        twin = _source_key("", stem)
        if twin in out and key not in out:
            out[key] = out.pop(twin)
            out[key]["source_id"] = sid
        e = out.setdefault(key, {"source_id": sid, "source_stem": canonical_source_stem(str(stem)),
                                 "rows": 0, "status": None})
        e["status"] = info.get("status")
        e["qr_recovery"] = caps.get("qr_recovery")
    return out


def _pointer_reads_back(video_path: str, frame_index: int, text: str) -> bool:
    try:
        return decode_frame(video_path, frame_index) == text
    except Exception:
        return False


class IncompleteRebuildError(RuntimeError):
    """Rebuild refused: some parents or frames are missing or inconsistent (QR-PD-004)."""

    def __init__(self, report: Dict[str, Any]):
        super().__init__(
            f"incomplete video rebuild: {report.get('num_incomplete', 0)} incomplete parent(s), "
            f"{report.get('num_missing_frames', 0)} missing frame(s), "
            f"{report.get('num_missing_sources', 0)} source(s) with no QR copy")
        self.report = report


def _int_or_none(v: Any) -> Optional[int]:
    try:
        return int(str(v).strip())
    except Exception:
        return None


def _check_parent(parts: List[Tuple[Tuple[int, int, int], str, str, Dict[str, str]]]) -> Tuple[str, Optional[str]]:
    """Return (completeness, reason) for one parent's decoded parts.

    "complete": every declared part 1..total is present once (any format with an integer
    total, legacy headers included); "unverified": a legacy header whose total is missing
    or dotted ("3.2"), so completeness cannot be checked; "incomplete": missing,
    conflicting duplicate or inconsistent parts."""
    metas = [m for _o, _t, _v, m in parts]
    fmts = {m.get("fmt") for m in metas}
    if len(fmts) > 1:
        return "incomplete", "mixed_format"
    totals = {m.get("total") for m in metas}
    integer_totals = all(_int_or_none(t) is not None and "." not in str(t) for t in totals)
    if fmts != {"2"} and not integer_totals:
        return "unverified", "legacy_header"
    if len(totals) != 1:
        return "incomplete", "inconsistent_total"
    total = _int_or_none(next(iter(totals)))
    if not total or total < 1:
        return "incomplete", "bad_total"
    seen: Dict[int, str] = {}
    for (_o, text, _v, m) in parts:
        order = _int_or_none(m.get("order"))
        if order is None or "." in str(m.get("order")) or not 1 <= order <= total:
            return "incomplete", "bad_order"
        if order in seen and seen[order] != text:
            return "incomplete", "conflicting_duplicate"
        seen[order] = text
    if len(seen) != total:
        return "incomplete", f"missing_parts:{total - len(seen)}"
    return "complete", None


def rebuild_faiss_index_from_videos(
    progress_cb: Optional[Callable[[int, Optional[Dict[str, Any]]], None]] = None,
    *,
    allow_partial: bool = False,
    allow_missing_sources: bool = False,
) -> Dict[str, Any]:
    """
    Video-as-source-of-truth:
    - Decode all MP4 videos in VIDEO_DIR
    - Reconstruct original chunks by grouping QR frames by parent_id and sorting by order
    - Rebuild /app/index/index.faiss and index.json from reconstructed chunk texts

    QR-PD-004: a parent with missing, duplicate or inconsistent parts (checked for every
    header with an integer total, legacy included), or a video whose declared frame count
    is not fully decoded, is incomplete; a legacy parent whose total is missing or dotted
    is unverified. By default an incomplete
    rebuild raises IncompleteRebuildError and the old index is restored, so a partial
    rebuild never replaces an intact index as if it were complete; unverified parents
    also refuse by default. allow_partial=True rebuilds complete and unverified parents
    (incomplete ones are always left out) and returns status "partial" with the report.

    QR-PD-010: a source the current index or registry expects but no video covers (accepted
    without a QR copy, or its video is gone) refuses the rebuild by default, before anything is
    changed, and is listed in report["missing_sources"]. allow_partial does NOT cover it:
    dropping whole sources needs its own opt-in, allow_missing_sources=True, and still returns
    status "partial" with the list.
    """
    from shared.paths import BE_ROOT
    data_dir = Path(os.environ.get("DATA_DIR", str(BE_ROOT)))
    video_dir = Path(os.environ.get("VIDEO_DIR", str(data_dir / "videos")))
    index_dir = Path(os.environ.get("INDEX_DIR", str(data_dir / "index")))

    index_dir.mkdir(parents=True, exist_ok=True)

    index_faiss = index_dir / "index.faiss"
    index_json = index_dir / "index.json"
    backup_faiss = index_dir / "index_backup.faiss"
    backup_json = index_dir / "index_backup.json"
    # LangChain store (USE_LC_VECTOR_STORE=1, the app default) keeps its docstore next to
    # index.faiss. Leaving it behind made the strict LC append refuse the rebuild
    # ("existing_lc_index_unreadable"), and before that it silently kept stale documents.
    index_pkl = index_dir / "index.pkl"
    backup_pkl = index_dir / "index_backup.pkl"

    def _report(progress: int, extra: Optional[Dict[str, Any]] = None) -> None:
        if not progress_cb:
            return
        try:
            progress_cb(int(progress), extra or None)
        except Exception:
            # never crash rebuild because of progress reporting
            pass

    print("[REBUILD] start video->index")
    video_files = sorted(video_dir.glob("*.mp4"))
    num_videos = len(video_files)
    print(f"[REBUILD] found videos: {num_videos} in {video_dir}")
    _report(0, {"num_videos": num_videos})

    old_rows, old_ids = _load_old_rows(index_json)
    expected_sources = _expected_sources(index_json, index_dir)
    mutated = False  # nothing is restored over the stores unless this run changed them

    # Backup old index for safety
    if index_faiss.exists():
        shutil.copy2(index_faiss, backup_faiss)
    if index_json.exists():
        shutil.copy2(index_json, backup_json)
    if index_pkl.exists():
        shutil.copy2(index_pkl, backup_pkl)
    elif backup_pkl.exists():
        backup_pkl.unlink()  # a stale docstore from an older rebuild must not come back

    # Groups: parent_id -> list[(order_tuple, chunk_text, video_name)]
    grouped: Dict[str, List[Tuple[Tuple[int, int, int], str, str, Dict[str, str]]]] = defaultdict(list)
    missing_frames: Dict[str, int] = {}
    decoded_count = 0
    used_count = 0
    skipped_count = 0

    try:
        # Stage A: decode videos -> progress [0..70]
        for i, v in enumerate(video_files):
            print(f"[REBUILD] decoding video: {v.name}")
            try:
                # [(frame_index, meta, text)] — chỉ frame đọc được và đúng checksum
                decoded_list = decode_video_qr_payloads(str(v))
            except Exception as exc:
                print(f"[REBUILD] decode failed video={v.name} err={exc}")
                missing_frames[v.name] = max(missing_frames.get(v.name, 0), 1)
                continue
            if not decoded_list:
                # Nothing readable in this video: its content is lost, not "absent".
                missing_frames[v.name] = max(missing_frames.get(v.name, 0), 1)

            declared = {_int_or_none(m.get("frames")) for _fi, m, _t in decoded_list if m and m.get("frames")}
            declared.discard(None)
            if declared:
                n_frames = max(declared)
                got_frames = {_int_or_none(m.get("frame")) for _fi, m, _t in decoded_list if m}
                lost = n_frames - len({f for f in got_frames if f is not None and 0 <= f < n_frames})
                if lost or len(declared) > 1:
                    missing_frames[v.name] = max(lost, 1)

            for rank, (_frame_index, meta, chunk_text) in enumerate(decoded_list):
                decoded_count += 1
                if not meta or chunk_text is None:
                    skipped_count += 1
                    continue

                parent_id = meta.get("parent")
                order_raw = meta.get("order")
                video_name = meta.get("video") or ""
                checksum = meta.get("checksum")

                if not parent_id or not video_name:
                    skipped_count += 1
                    continue

                if checksum:
                    expected = _checksum16(chunk_text)
                    if str(checksum) != expected:
                        # Skip wrong QR content
                        print(f"[REBUILD] checksum mismatch parent={parent_id} expected={expected} got={checksum}")
                        skipped_count += 1
                        continue

                order_tuple = _order_to_tuple(order_raw, fallback_rank=rank)
                pos = _int_or_none(meta.get("frame"))
                # _pos: LOGICAL frame (header `frame`, the index the ingest wrote) to match the
                # old index row; _phys: the PHYSICAL frame this copy was read from, which is
                # what decode_frame seeks. They differ once a frame is repeated or dropped by
                # transcoding (QR-PD-008).
                meta = {**meta, "_pos": pos if pos is not None and pos >= 0 else _frame_index,
                        "_phys": _frame_index}
                grouped[(v.name, parent_id)].append((order_tuple, chunk_text, video_name, meta))
                used_count += 1
            
            # Update coarse progress after each video
            if num_videos > 0:
                p = 5 + int((i + 1) / num_videos * 65)  # 5..70
                _report(p)

        # Reconstruct chunks
        reconstructed: List[str] = []
        custom_metadata: List[Dict[str, Any]] = []
        _report(75)

        # Keep deterministic output by sorting parent_id lexicographically as int when possible
        def _parent_sort_key(pid: str) -> int:
            try:
                return int(pid)
            except Exception:
                return 10**18

        completeness: Dict[str, int] = {"complete": 0, "unverified": 0, "incomplete": 0}
        restored_ids: List[Optional[int]] = []
        pointer_refused = 0
        incomplete: List[Dict[str, str]] = []
        for key in sorted(grouped.keys(), key=lambda k: (k[0], _parent_sort_key(k[1]))):
            vid_file, parent_id = key
            parts = grouped[key]
            if not parts:
                continue
            parts.sort(key=lambda x: x[0])
            state, reason = _check_parent(parts)
            completeness[state] += 1
            if state == "incomplete":
                incomplete.append({"video": vid_file, "parent": str(parent_id), "reason": reason or ""})
                continue
            exact = state == "complete" and parts[0][3].get("fmt") == "2"
            # Một phần mỗi order (trùng y hệt do nén lại bị bỏ; trùng khác nội dung đã bị từ chối).
            uniq: List[Tuple[str, Dict[str, str]]] = []
            seen_orders = set()
            for _o, t, _v, m in parts:
                ok = str(m.get("order"))
                if ok in seen_orders:
                    continue
                seen_orders.add(ok)
                uniq.append((t, m))
            video_path = str(video_dir / vid_file)
            olds = [old_rows.get((vid_file, m.get("_pos"))) for _t, m in uniq]
            if all(olds) and len({o[0] for o in olds}) == len(olds):
                # Index cũ còn: khôi phục TỪNG PHẦN với đúng chunk_id và metadata cũ.
                for (t, m), (cid, row) in zip(uniq, olds):
                    md = {k: vv for k, vv in row.items() if k not in ("text", "embedding", "frame_index")}
                    md.update({"video": video_path, "qr_frame": int(m["_pos"]),
                               "rebuild_completeness": state,
                               # exact only for the lossless fmt=2 split, never because an
                               # old row matched (legacy parts stay non-exact).
                               "rebuild_exact": exact})
                    # Publish a QR pointer only after reading it back from THIS video: the
                    # physical frame must decode to exactly this part. Otherwise no pointer,
                    # and the text stays inline (append_to_index keeps text without one).
                    phys = int(m["_phys"])
                    if _pointer_reads_back(video_path, phys, t):
                        md["frame_index"] = phys
                        md["qr_checksum"] = qr_checksum(t)
                    else:
                        pointer_refused += 1
                    reconstructed.append(t)
                    custom_metadata.append(md)
                    restored_ids.append(cid)
                continue
            if exact:
                # fmt=2 parts are a lossless split: join exactly.
                merged_text = "".join(t for t, _m in sorted(uniq, key=lambda x: int(x[1]["order"])))
            else:
                texts = [t.strip() for t, _m in uniq if t and str(t).strip()]
                merged_text = "\n\n".join(texts).strip()
            if not merged_text.strip():
                continue

            reconstructed.append(merged_text)
            custom_metadata.append({
                # Đường dẫn video THẬT (không phải tên tài liệu), để xoá tài liệu xoá được cả
                # video; nếu không, lần dựng lại sau tài liệu đã xoá sống lại.
                "video": video_path,
                **_registry_identity(index_dir, vid_file),
                # Preserve stable ordering cues for Memory Tree sorting
                "parent_id": str(parent_id),
                "sub_order": 1,
                "total_parts": 1,
                "is_subchunk": False,
                "rebuild_completeness": state,
                "rebuild_exact": exact,
            })
            restored_ids.append(None)

        covered_ids = {str(md.get("source_id")) for md in custom_metadata if md.get("source_id")}
        covered_stems = {canonical_source_stem(str(md.get("source_stem") or Path(md["video"]).name))
                         for md in custom_metadata}
        missing_sources = [
            {"source_id": e["source_id"], "source_stem": e["source_stem"], "rows": e["rows"],
             "status": e.get("status"), "qr_recovery": e.get("qr_recovery")}
            for e in expected_sources.values()
            if not ((e["source_id"] and str(e["source_id"]) in covered_ids) or
                    (e["source_stem"] and e["source_stem"] in covered_stems))
        ]
        report = {
            "num_missing_sources": len(missing_sources),
            "missing_sources": missing_sources,
            "num_complete": completeness["complete"],
            "num_unverified": completeness["unverified"],
            "num_incomplete": completeness["incomplete"],
            "incomplete": incomplete,
            "num_missing_frames": sum(missing_frames.values()),
            "missing_frames": missing_frames,
        }
        # Unverified legacy parents cannot prove completeness either, so they too need
        # an explicit opt-in before they replace the index.
        partial = bool(incomplete or missing_frames or completeness["unverified"])
        if partial and not allow_partial:
            raise IncompleteRebuildError(report)
        if missing_sources and not allow_missing_sources:
            raise IncompleteRebuildError(report)
        partial = partial or bool(missing_sources)

        print(f"[REBUILD] reconstructed chunks={len(reconstructed)} decoded={decoded_count} used={used_count} skipped={skipped_count}")
        if not reconstructed:
            raise RuntimeError("No reconstructed chunks from videos")
        _report(85, {"num_chunks": len(reconstructed)})

        # Delete current index before rebuild
        mutated = True
        if index_faiss.exists():
            index_faiss.unlink()
        if index_json.exists():
            index_json.unlink()
        if index_pkl.exists():
            index_pkl.unlink()

        # Rebuild FAISS from reconstructed chunks (video name per chunk via custom_metadata['video'])
        _report(90)
        next_id = max([i for i in restored_ids if i is not None] + old_ids + [-1]) + 1
        ids: List[int] = []
        for cid in restored_ids:
            if cid is None:
                cid, next_id = next_id, next_id + 1
            ids.append(cid)
        append_to_index(
            chunks=reconstructed,
            video_name="__rebuild_from_video__",
            custom_metadata=custom_metadata,
            batch_size=32,
            ids=ids,
        )
        # chunks.sqlite is derived: drop texts of ids that are no longer in the index.
        try:
            import app.domains.vectorstore.chunk_text_store as chunk_text_store
            chunk_text_store.delete_except(ids)
        except Exception as exc:
            print(f"[REBUILD] chunk text cleanup failed err={exc}")

        print("[REBUILD] completed successfully")
        _report(100, {"num_chunks": len(reconstructed)})
        return {
            "status": "partial" if partial else "ok",
            "num_chunks": len(reconstructed),
            "num_videos": num_videos,
            "num_restored_ids": sum(1 for i in restored_ids if i is not None),
            "num_pointers_refused": pointer_refused,
            **report,
        }
    except Exception as exc:
        if not mutated:
            # Refused before any change: leave the current stores byte-for-byte as they are
            # (restoring could copy an older backup over them).
            print(f"[REBUILD] refused err={exc} (nothing changed)")
            raise
        print(f"[REBUILD] failed err={exc} -> restoring backup")
        # Restore backups best-effort
        try:
            if backup_faiss.exists():
                shutil.copy2(backup_faiss, index_faiss)
            if backup_json.exists():
                shutil.copy2(backup_json, index_json)
            if backup_pkl.exists():
                shutil.copy2(backup_pkl, index_pkl)
        except Exception as restore_exc:
            print(f"[REBUILD] restore failed err={restore_exc}")
        raise

