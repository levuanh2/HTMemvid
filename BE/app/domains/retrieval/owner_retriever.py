"""Explicit owner-bound retrieval adapter; legacy graph wiring is not changed here."""
from __future__ import annotations

from pathlib import Path
from dataclasses import replace
from typing import Callable
import faiss
import numpy as np
from rank_bm25 import BM25Okapi

from app.domains.retrieval.hybrid import RetrievedChunk, _meta_match, _rrf_merge, _tokenize
from app.domains.retrieval.scoped_faiss import scoped_search
from app.domains.vectorstore.allowlist import AllowlistError, OwnerGrant
from app.domains.vectorstore.owner_index import read_owner_index, read_owned_texts


class OwnerScopedRetriever:
    """Trusted composition must pass authenticated caller and fixed registry/index paths.

    Owner selection happens before text access and ranking. Raw IDMap preserves chunk
    IDs; LC positions require explicit docstore identity and map back to owner IDs.
    No global fallback, even for an empty source selection or missing vector index.
    """
    def __init__(self, *, registry_path: Path, index_dir: Path, video_root: Path,
                 user_id: str, query_vector: Callable | None = None,
                 decode_frame: Callable | None = None, lc_loader: Callable | None = None,
                 expected_embedding_identity: dict | None = None,
                 expected_grant: OwnerGrant | None = None):
        self.registry_path = Path(registry_path)
        self.index_dir = Path(index_dir)
        self.video_root = Path(video_root)
        self.user_id = user_id
        self.query_vector = query_vector
        self.decode_frame = decode_frame
        self.lc_loader = lc_loader
        self.expected_embedding_identity = expected_embedding_identity
        self.expected_grant = expected_grant

    def _query_vector(self, query):
        if self.query_vector is not None:
            return self.query_vector(query)
        from app.clients.llm_factory import encode_query_cached
        return encode_query_cached(query)

    def _dense(self, snapshot, query, rows, top_k):
        path = snapshot.index_dir / "index.faiss"
        if not path.is_file() or not rows or top_k <= 0:
            return []
        if path.is_symlink():
            raise AllowlistError("vector_index_symlink")
        known = dict(snapshot.embedding_identity)
        # A complete recorded identity is binding. For legacy incomplete metadata
        # we keep the research compatibility path, not an identity/release claim.
        if len(known) == 3:
            expected = self.expected_embedding_identity
            if expected is None and self.query_vector is None:
                from app.domains.vectorstore.store import embedding_identity
                expected = embedding_identity()
            if expected != known:
                raise AllowlistError("embedding_identity_mismatch")
        before = path.stat()
        q = self._query_vector(query)
        if q is None:
            return []
        q = np.asarray(q, dtype="float32")
        if q.ndim == 1:
            q = q[None, :]
        if q.ndim != 2 or q.shape[0] != 1 or q.shape[1] == 0 or not np.isfinite(q).all():
            raise AllowlistError("invalid_query_vector")
        if snapshot.vector_backend == "langchain_faiss":
            if (snapshot.index_dir / "index.pkl").is_symlink():
                raise AllowlistError("docstore_symlink")
            # LC requires a trusted local store. No fallback to positional IDs or
            # emitting docstore page_content when the metadata identity mismatches.
            if self.lc_loader is None:
                from app.domains.vectorstore import store
                with store.read_only_index_override(snapshot.index_dir):
                    vs = store.load_vectorstore()
            else:
                vs = self.lc_loader(snapshot.index_dir)
            if vs is None:
                return []
            idx = vs.index
            candidates = {}
            seen_ids = set()
            mapping = dict(vs.index_to_docstore_id)
            for pos, docid in mapping.items():
                doc = vs.docstore.search(docid)
                md = getattr(doc, "metadata", None)
                if not isinstance(md, dict):
                    continue
                cid = md.get("chunk_id")
                if type(cid) is not int:
                    continue
                row = rows.get(cid)
                if row and (md.get("source_id"), md.get("source_stem")) == (row.source_id, row.source_stem):
                    if cid in seen_ids:
                        raise AllowlistError("duplicate_vector_document")
                    seen_ids.add(cid)
                    candidates[pos] = cid
            if q.shape[1] != idx.d:
                raise AllowlistError("vector_dimension_mismatch")
            if getattr(vs, "_normalize_L2", False):
                faiss.normalize_L2(q)
            hits = []
            for dist, pos in scoped_search(idx, q, top_k, candidates, strategy="subset"):
                cid = candidates[pos]
                if vs.index_to_docstore_id.get(pos) != mapping[pos]:
                    raise AllowlistError("docstore_mapping_changed")
                now = getattr(vs.docstore.search(mapping[pos]), "metadata", {}) or {}
                row = rows[cid]
                if (now.get("chunk_id"), now.get("source_id"), now.get("source_stem")) != (cid, row.source_id, row.source_stem):
                    raise AllowlistError("docstore_mapping_changed")
                hits.append((dist, cid))
        else:
            idx = faiss.read_index(str(path))
            if not isinstance(idx, faiss.IndexIDMap):
                raise AllowlistError("unbound_vector_positions")
            if q.shape[1] != idx.d:
                raise AllowlistError("vector_dimension_mismatch")
            ids = faiss.vector_to_array(idx.id_map).tolist()
            if len(ids) != len(set(ids)):
                raise AllowlistError("duplicate_vector_id")
            hits = scoped_search(idx, q, top_k, set(rows), strategy="subset")
        after = path.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise AllowlistError("vector_index_changed")
        return hits

    def _run(self, query, *, selected_sources=None, top_k=6, category=None, language=None, mode="hybrid"):
        snapshot = read_owner_index(registry_path=self.registry_path, index_dir=self.index_dir,
                                    video_root=self.video_root, user_id=self.user_id,
                                    requested_sources=selected_sources)
        if self.expected_grant is not None:
            requested = self.expected_grant
            current = snapshot.grant
            if (requested.user_id, requested.registry_sha256, requested.documents) != (
                    current.user_id, current.registry_sha256, current.documents):
                raise AllowlistError("scope_grant_changed")
        if type(top_k) is not int or top_k <= 0:
            return []
        texts = read_owned_texts(snapshot, decode_frame=self.decode_frame)
        chunks = {r.chunk_id: RetrievedChunk(r.chunk_id, texts[r.chunk_id], r.source_stem,
                  category=r.category, language=r.language) for r in snapshot.chunks}
        chunks = {cid: c for cid, c in chunks.items() if _meta_match(c, category, language)}
        if not chunks:
            snapshot.assert_current()
            return []
        bm25_hits = []
        if mode != "dense":
            keys = list(chunks)
            tokens = [_tokenize(chunks[c].text) for c in keys]
            if any(tokens):
                scores = BM25Okapi(tokens).get_scores(_tokenize(query))
                bm25_hits = sorted(zip(keys, map(float, scores)), key=lambda pair: -pair[1])[:max(10, top_k)]
        dense_hits = []
        if mode != "bm25":
            rows = {r.chunk_id: r for r in snapshot.chunks if r.chunk_id in chunks}
            dense_hits = self._dense(snapshot, query, rows, max(10, top_k))
        if mode == "dense":
            ordered = [(cid, dist) for dist, cid in dense_hits]
        elif mode == "bm25":
            ordered = bm25_hits
        else:
            ordered = _rrf_merge([cid for _, cid in dense_hits], [cid for cid, _ in bm25_hits], top_k=top_k)
        snapshot.assert_current()
        if any(cid not in chunks for cid, _ in ordered):
            raise AllowlistError("evidence_outside_owner_scope")
        def result(cid, score):
            chunk = chunks[cid]
            if mode == "dense":
                chunk = replace(chunk, vector_score=score)
            elif mode == "bm25":
                chunk = replace(chunk, bm25_score=score)
            return chunk, score
        return [result(cid, score) for cid, score in ordered[:top_k]]

    def retrieve_scored(self, query, **kwargs):
        return self._run(query, **kwargs)

    def retrieve(self, query, **kwargs):
        return [c for c, _ in self._run(query, **kwargs)]

    def retrieve_bm25_only(self, query, **kwargs):
        return [c for c, _ in self._run(query, mode="bm25", **kwargs)]

    def retrieve_faiss_only(self, query, **kwargs):
        return [c for c, _ in self._run(query, mode="dense", **kwargs)]
