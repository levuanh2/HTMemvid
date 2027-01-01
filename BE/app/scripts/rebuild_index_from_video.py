import os
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.domains.vectorstore.store import append_to_index
from app.domains.ingest.video_utils import decode_video_qr_payloads, parse_qr_payload, qr_checksum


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


class IncompleteRebuildError(RuntimeError):
    """Rebuild refused: some parents or frames are missing or inconsistent (QR-PD-004)."""

    def __init__(self, report: Dict[str, Any]):
        super().__init__(
            f"incomplete video rebuild: {report.get('num_incomplete', 0)} incomplete parent(s), "
            f"{report.get('num_missing_frames', 0)} missing frame(s)")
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

    # Backup old index for safety
    if index_faiss.exists():
        shutil.copy2(index_faiss, backup_faiss)
    if index_json.exists():
        shutil.copy2(index_json, backup_json)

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
            if exact:
                # fmt=2 parts are a lossless split: join exactly, dedupe identical repeats.
                by_order: Dict[int, str] = {}
                for _o, t, _v, m in parts:
                    by_order.setdefault(int(m["order"]), t)
                merged_text = "".join(by_order[i] for i in sorted(by_order))
            else:
                # QR-PD-006: a frame repeated by transcoding (same declared order, same
                # verified text) must not repeat content. _check_parent already refused
                # conflicting duplicates; for unverified legacy parts, dedupe on
                # (order, text) so only exact repeats collapse.
                texts: List[str] = []
                seen_parts = set()
                for _o, t, _v, m in parts:
                    key = (str(m.get("order")), t)
                    if key in seen_parts:
                        continue
                    seen_parts.add(key)
                    if t and str(t).strip():
                        texts.append(t.strip())
                merged_text = "\n\n".join(texts).strip()
            if not merged_text.strip():
                continue

            # Use first video_name found for filtering
            video_name = parts[0][2]
            reconstructed.append(merged_text)
            custom_metadata.append({
                "video": video_name,
                # Preserve stable ordering cues for Memory Tree sorting
                "parent_id": str(parent_id),
                "sub_order": 1,
                "total_parts": 1,
                "is_subchunk": False,
                "rebuild_completeness": state,
                "rebuild_exact": exact,
            })

        report = {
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

        print(f"[REBUILD] reconstructed chunks={len(reconstructed)} decoded={decoded_count} used={used_count} skipped={skipped_count}")
        if not reconstructed:
            raise RuntimeError("No reconstructed chunks from videos")
        _report(85, {"num_chunks": len(reconstructed)})

        # Delete current index before rebuild
        if index_faiss.exists():
            index_faiss.unlink()
        if index_json.exists():
            index_json.unlink()

        # Rebuild FAISS from reconstructed chunks (video name per chunk via custom_metadata['video'])
        _report(90)
        append_to_index(
            chunks=reconstructed,
            video_name="__rebuild_from_video__",
            custom_metadata=custom_metadata,
            batch_size=32,
        )

        print("[REBUILD] completed successfully")
        _report(100, {"num_chunks": len(reconstructed)})
        return {
            "status": "partial" if partial else "ok",
            "num_chunks": len(reconstructed),
            "num_videos": num_videos,
            **report,
        }
    except Exception as exc:
        print(f"[REBUILD] failed err={exc} -> restoring backup")
        # Restore backups best-effort
        try:
            if backup_faiss.exists():
                shutil.copy2(backup_faiss, index_faiss)
            if backup_json.exists():
                shutil.copy2(backup_json, index_json)
        except Exception as restore_exc:
            print(f"[REBUILD] restore failed err={restore_exc}")
        raise

