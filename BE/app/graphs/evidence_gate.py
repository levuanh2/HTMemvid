"""Round 3 PR-R3-06 — Evidence Safety Gate (deterministic provenance and structure check).

What it checks: that every piece of evidence and every citation an answer would show
comes from an evidence item the retriever returned inside the route-built
AuthorizedScope, with chunk id, source stem and text present. What it does NOT check:
whether the answer is true, whether the evidence supports the answer, or whether the
model read the evidence correctly. It is not semantic verification, it calls no model
and no network, and it never creates a citation: the only citations it can allow are
evidence items it was given.

Statuses (exactly five), in precedence order, highest first:

    INVALID_SCOPE > STALE_EVIDENCE > INSUFFICIENT_EVIDENCE > UNVERIFIED > VERIFIED_PROVENANCE

Every rule that fires adds a reason code; the status is the highest-precedence status
among the rules that fired, and VERIFIED_PROVENANCE only when none fired. Reasons are
fixed codes from REASON_CODES, never document text, question text or stems. An
exception inside the gate returns INVALID_SCOPE (reason gate_error): the gate could not
show that what would be displayed is inside the scope, and INVALID_SCOPE is the one
status that withholds everything and that nothing else can outrank.

An empty in-scope evidence set is INSUFFICIENT_EVIDENCE for a retrieval answer. A Memory
Tree summary answer or a cached answer with no chunk evidence in this request is
UNVERIFIED instead (an answer exists, its provenance cannot be shown).

Freshness: VERIFIED_PROVENANCE needs a positive freshness proof. When the data version
read before retrieval or the live one at evaluation time is unknown (None: a delete or
reindex is in progress, or Redis is configured but down), stale evidence cannot be ruled
out, so the result is UNVERIFIED with reason index_version_unknown (evidence withheld).

Answer-text citations (best-effort detection, not a parser of every possible form): the
strict parser reads ``(Nguồn: stem, đoạn N)`` / ``[Nguồn: stem, đoạn N]`` on the NFKC text
and FE chip links ``#cite:<encoded stem>:<id>`` as FE parseCiteHref reads them; each is
checked against the evidence items exactly. On detection copies of the rest (character
references decoded, HTML tags and markdown marks removed, look-alike letters mapped to
Latin, NFKC, Cf removed, casefolded, diacritics folded) any of these is
``citation_unparsed`` (UNVERIFIED): a ``nguon``/``source`` word followed on the same line
within 64 characters by a digit or any colon look-alike; any other ``#cite`` + colon; a
``, doan N`` style locator; a citation label with a colon and a number; a markdown
footnote definition. Forms with none of these (a bare document name) are not detected.
Answers longer than ANSWER_SCAN_MAX_CHARS are not scanned (``answer_too_long_for_gate``,
UNVERIFIED). All patterns are bounded, so the scan is linear in the answer length.

Publication (publishable_payload, checked_plaintext_v2): only a VERIFIED_PROVENANCE answer
is released, as plain prose with the strict citations detached and returned as structured
``answer_citations`` records built from the matched evidence items. Chip links, any
detected mention and characters outside the plain-prose set withhold the answer
(``unsupported_answer_annotation``, UNVERIFIED). Detection is what keeps citation-like
prose out; the plain-prose set and the literal FE rendering are what keep any text from
becoming a link or a citation chip. A false positive withholds a correct answer
(fail-safe).

Wiring (RAG_EVIDENCE_GATE=1, default off; nothing in production config sets it):
RetrieveFAISS / RetrieveMemory record ``index_version_at_retrieval`` (llm_cache
data_version: index mtime + cache epoch), Finalize records
``state["evidence_gate"] = {"status", "reasons"}`` and the /query result shows evidence
only when the status is VERIFIED_PROVENANCE (see apply_to_payload). With the flag off
nothing here runs.
"""
from __future__ import annotations

import html
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence

from shared.interfaces.rag import AuthorizedScope, EvidenceItem, EvidenceSet
from shared.source_id import canonical_source_stem

_log = logging.getLogger(__name__)

VERIFIED_PROVENANCE = "VERIFIED_PROVENANCE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
INVALID_SCOPE = "INVALID_SCOPE"
STALE_EVIDENCE = "STALE_EVIDENCE"
UNVERIFIED = "UNVERIFIED"

# Highest first. The status of a result is the first entry whose rule fired.
PRECEDENCE: tuple[str, ...] = (INVALID_SCOPE, STALE_EVIDENCE, INSUFFICIENT_EVIDENCE,
                               UNVERIFIED, VERIFIED_PROVENANCE)
STATUSES = frozenset(PRECEDENCE)

MEMORY_TREE_LABEL = "Trả lời dựa trên bản tóm tắt tài liệu"

# Answer kinds. Anything else is treated as unknown (UNVERIFIED).
KIND_RETRIEVAL = "retrieval"
KIND_MEMORY_TREE = "memory_tree"
KIND_CACHE = "cache"
KIND_FALLBACK = "fallback"
KIND_NO_RETRIEVAL = "no_retrieval"
_KNOWN_KINDS = frozenset({KIND_RETRIEVAL, KIND_MEMORY_TREE, KIND_CACHE, KIND_FALLBACK,
                          KIND_NO_RETRIEVAL})
# Kinds whose evidence was not produced by this request, so provenance depends on the
# index not having changed since. Unknown versions then cannot be accepted.
_VERSION_DEPENDENT_KINDS = frozenset({KIND_CACHE})

# reason code -> status it forces. Order of this mapping is the order reasons are listed.
_REASON_STATUS: dict[str, str] = {
    # scope (fail closed)
    "scope_missing": INVALID_SCOPE,
    "scope_invalid": INVALID_SCOPE,
    "scope_public_with_auth": INVALID_SCOPE,
    "scope_user_mismatch": INVALID_SCOPE,
    "evidence_scope_mismatch": INVALID_SCOPE,
    "evidence_outside_scope": INVALID_SCOPE,
    "evidence_unscoped": INVALID_SCOPE,
    "cited_source_outside_scope": INVALID_SCOPE,
    "gate_error": INVALID_SCOPE,
    # freshness
    "index_version_mismatch": STALE_EVIDENCE,
    # sufficiency
    "no_evidence": INSUFFICIENT_EVIDENCE,
    # provenance / structure
    "evidence_malformed": UNVERIFIED,
    "evidence_incomplete": UNVERIFIED,
    "evidence_misaligned": UNVERIFIED,
    "evidence_missing_ids": UNVERIFIED,
    "evidence_projection_failed": UNVERIFIED,
    "evidence_degraded": UNVERIFIED,
    "crag_fallback": UNVERIFIED,
    "generation_fallback": UNVERIFIED,
    "cited_id_unknown": UNVERIFIED,
    "citation_stem_mismatch": UNVERIFIED,
    "source_not_in_evidence": UNVERIFIED,
    "memory_summary_without_chunks": UNVERIFIED,
    "cached_without_evidence": UNVERIFIED,
    "citation_unparsed": UNVERIFIED,
    "unsupported_answer_annotation": UNVERIFIED,
    "answer_too_long_for_gate": UNVERIFIED,
    "answer_missing": UNVERIFIED,
    "answer_kind_unknown": UNVERIFIED,
    "index_version_required": UNVERIFIED,
    # stale evidence cannot be ruled out without both versions
    "index_version_unknown": UNVERIFIED,
    # informational: recorded, forces nothing
    "memory_tree_answer": VERIFIED_PROVENANCE,
}
REASON_CODES = frozenset(_REASON_STATUS)
_REASON_ORDER = {code: i for i, code in enumerate(_REASON_STATUS)}

# Keys of the /query payload that show evidence or citations to the user.
EVIDENCE_PAYLOAD_KEYS = ("chunks", "sources", "evidence", "evidence_chunk_ids", "memory_nodes")


# Fixed server notices (never model text). query_graph uses the same constants, so a notice
# can be recognised by identity of text, not by trusting the payload.
PENDING_SOURCES_NOTICE = "Một số tài liệu đang được xử lý, mình sẽ trả lời đầy đủ hơn khi xong."
CRAG_NOT_FOUND_NOTICE = ("Xin lỗi, mình không tìm thấy thông tin phù hợp trong tài liệu đã "
                         "chọn để trả lời câu hỏi này.")


def fixed_notice_fields(payload: Any) -> dict:
    """The fixed server notices a payload carries, re-created from the constants."""
    if isinstance(payload, Mapping) and payload.get("processing_message") == PENDING_SOURCES_NOTICE:
        return {"processing_message": PENDING_SOURCES_NOTICE}
    return {}


def crag_not_found_publication(payload: Any) -> dict:
    """CRAG's fixed "not found" notice under UNVERIFIED (graded evidence not relevant): the
    constant text, no evidence, no citation, not presented as verified."""
    return {"answer": CRAG_NOT_FOUND_NOTICE, "evidence_status": UNVERIFIED,
            **fixed_notice_fields(payload)}


def blocked_publication(status: str) -> tuple[dict, int]:
    """Fixed public outcomes. Never echo an answer, citation, or exception."""
    if status == INVALID_SCOPE:
        return {"error": "Không thể xác minh phạm vi tài liệu cho câu hỏi này.",
                "evidence_status": status}, 403
    if status == STALE_EVIDENCE:
        return {"error": "Tài liệu đã thay đổi. Vui lòng gửi lại câu hỏi.",
                "evidence_status": status}, 409
    if status == INSUFFICIENT_EVIDENCE:
        return {"answer": "Không đủ căn cứ trong tài liệu để trả lời.",
                "evidence_status": status}, 200
    return {"error": "Không thể xác minh nguồn của câu trả lời.",
            "evidence_status": UNVERIFIED}, 422


def publishable_payload(payload: dict, state: Mapping[str, Any], *,
                        auth_enabled: bool, live_index_version: Any) -> tuple[dict, GateResult]:
    """Select a publishable payload. VERIFIED_PROVENANCE is not answer verification."""
    projected = dict(payload)
    result = apply_to_payload(projected, state, auth_enabled=auth_enabled,
                              live_index_version=live_index_version)
    if result.status != VERIFIED_PROVENANCE:
        return blocked_publication(result.status)[0], result
    # Do not release annotations for the client to reinterpret as Markdown. Only
    # these server-derived citation records may become citation chips in strict mode.
    checked = _publication_text(projected["answer"], result)
    if checked is None:
        result = _with_reason(result, "unsupported_answer_annotation")
        return blocked_publication(result.status)[0], result
    answer, citations = checked
    allowed = set(EVIDENCE_PAYLOAD_KEYS) | {"answer_label", "evidence_status"}
    submission = {k: v for k, v in projected.items() if k in allowed}
    return {**submission, **fixed_notice_fields(payload), "answer": answer,
            "answer_render_mode": "checked_plaintext_v2", "answer_citations": citations}, result

# Answers longer than this are not scanned for citations: UNVERIFIED (fail safe).
ANSWER_SCAN_MAX_CHARS = 200_000
_STEM_MAX_CHARS = 256

# One grammar both validates inline annotations and constructs checked citation records.
# Pairing the delimiters is checked after parsing; all scanner fields are bounded.
_CITE_WS = r"[ \t]{0,32}"
_ANSWER_CITE_RE = re.compile(
    rf"(?P<left>[\[(]){_CITE_WS}Ngu\u1ed3n{_CITE_WS}:{_CITE_WS}"
    rf"(?P<stem>[^\[\]()\r\n;]{{1,{_STEM_MAX_CHARS}}}?),"
    rf"{_CITE_WS}\u0111o\u1ea1n{_CITE_WS}(?P<chunk>[0-9]{{1,12}}){_CITE_WS}(?P<right>[\])])",
    re.IGNORECASE,
)
# Conservative ordinary prose for strict publication, not a Markdown dialect. The
# UI also renders it literally rather than trying to implement another parser.
_PLAIN_PUNCTUATION = frozenset(" \t\r\n.,;:!?'\u2018\u2019\"\u201c\u201d%°…()/-+–—")
# Inert notation: Markdown emphasis, code, strike, heading and table marks and common math
# symbols. None of them can open a link, an image, an HTML element, a character reference
# or a citation chip, in the literal checked renderer or in a Markdown renderer (FE
# processCitations needs "[", a Markdown link "[" or "<", raw HTML "<", an entity "&").
# Generated answers use them routinely; withholding every bold word made strict mode
# withhold nearly every answer. "[", "]", "{", "}", "<", ">", "&", "\\" and "@" stay out.
# "#cite:" in prose is a detected mention (_CITE_LINK_MENTION_RE), so "#" is safe here.
_INERT_NOTATION = frozenset("*_~`|#=^$×÷±≈≠≤≥→←↔⇒⇔∞√∑∏∫∈∉⊂⊆∪∩∀∃∆∂·•")
_PUBLISHABLE_MARKS = _PLAIN_PUNCTUATION | _INERT_NOTATION
# Colon look-alikes (ASCII colon first). NFKC maps the fullwidth, small and vertical
# colons to ":" before the class is used; they are listed anyway so the class does not
# depend on the order of the steps. U+FE30 (vertical two-dot leader) becomes ".." under
# NFKC, so it is mapped to ":" before NFKC (_PRE_NFKC).
_COLON_CLASS = ("[:ː˸׃։܃܄ः፡᛬᠄⁚⁝"
                "∶⸬ꓽ꞉︓︰﹕：]")
_PRE_NFKC = {0xFE30: ":"}
# Citation-looking mention, matched on a detection copy (see _detection_copies) of what
# the strict parsers did not consume: a "nguon" word (this includes "nguon tham khao",
# which starts with it, and "ngu on" split by up to two spaces or a line break) or
# "source(s)", then on the same line within 64 characters a digit or any colon. The
# window is bounded and lazy and a match can only start at a keyword, so each start costs
# at most 65 steps: linear in the text length. A false positive ("nguon nuoc ... 3%")
# only withholds the answer (UNVERIFIED), which is fail-safe.
_ANSWER_CITE_MENTION_RE = re.compile(
    "(?:nguon|ngu\\s{1,2}on|sources?)[^\\n]{0,64}?(?:\\d|%s)" % _COLON_CLASS)
# "#cite:" is the FE citation-chip link: FE/src/utils/evidence.js processCitations writes
# "[n](#cite:<encodeURIComponent(stem)>:<chunk>)" and parseCiteHref reads it back (the
# chunk id is what follows the last colon). Any "#cite" + colon left after
# _parse_cite_links (unreadable, cut, other case, look-alike letters) is a mention.
_CITE_LINK_MENTION_RE = re.compile("#\\s{0,2}cite\\s{0,2}%s" % _COLON_CLASS)
# A chip link on the decoded text: "#cite:" then the href token (no whitespace, quote,
# bracket, parenthesis, angle bracket, backslash or backtick). Greedy, bounded and last in
# the pattern, so a match never backtracks and finditer resumes after it: linear.
_CITE_LINK_RE = re.compile("#cite:([^\\s\"'<>()\\[\\]\\\\`]{1,512})")
_CITE_LINK_END = frozenset(")\"'>")
_CITE_CHUNK_RE = re.compile("[0-9]{1,12}")
_BAD_PERCENT_RE = re.compile("%(?![0-9A-Fa-f]{2})")
_PERCENT_RUN_RE = re.compile("(?:%[0-9A-Fa-f]{2})+")
_CHAR_REF_PASSES = 2
# Citation shapes with no "nguon"/"source" keyword, matched on the same detection copies.
# A locator: a comma, then "doan"/"chunk"/"para(graph)"/"trang"/"page" and a number
# ("doc_b, doan 5", "(doc_b, chunk 5)"): the shape the chunk tag and the prompt use, left
# over after the strict parser consumed the real citations. The comma must come directly
# before the word, so "giai doan 2" (phase 2) is not one. A citation label ("tai lieu",
# "tham khao", "trich dan", "reference(s)", "citation(s)", "ref(s)", "cite(d)") followed by
# a colon and, on the same line within 64 characters, a digit. A markdown footnote
# definition ("[^1]:"). Every match starts at a fixed token and its window is bounded and
# lazy: linear in the text length. A false positive withholds the answer (fixed 422
# notice): fail-safe, not free.
_LOCATOR_CITE_RE = re.compile(
    ",\\s{0,3}(?:doan|chunk|paragraph|para|trang|page)\\s{0,3}#?\\s{0,2}[0-9]")
_LABEL_CITE_RE = re.compile(
    "(?<![a-z0-9])(?:tai\\s{1,2}lieu|tham\\s{1,2}khao|trich\\s{1,2}dan|references?"
    "|citations?|refs?|cited?)\\s{0,3}%s[^\\n]{0,64}?[0-9]" % _COLON_CLASS)
_FOOTNOTE_DEF_RE = re.compile("\\[\\^[^\\]\\n]{1,64}\\]\\s{0,3}%s" % _COLON_CLASS)
_MENTION_RES = (_ANSWER_CITE_MENTION_RE, _CITE_LINK_MENTION_RE, _LOCATOR_CITE_RE,
                _LABEL_CITE_RE, _FOOTNOTE_DEF_RE)
# Markup removed from the detection copy only (the answer itself is never rewritten): HTML
# tags (bounded, no "<", ">" or newline inside) and markdown emphasis, code, strike,
# escape and table-pipe characters. Removing a character can only join a keyword with
# what follows it; removing a whole tag could hide a digit or colon inside it, so the
# mention search runs on the copy with tags and on the copy without.
_HTML_TAG_RE = re.compile("<[^<>\\n]{0,256}>")
_MARKDOWN_MARK_RE = re.compile("[*_~`\\\\|]")
# Combining marks removed by the fold (after NFD). Vietnamese uses U+0300-U+036F.
_COMBINING_RE = re.compile("[\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f]")
# Look-alike letters that NFKC keeps (Cyrillic, Greek, Armenian, Latin small capitals and
# IPA forms), mapped to the Latin letter they look like. A small explicit subset of the
# UTS #39 confusables data (Python's unicodedata has none), covering every letter of
# "nguon", "tham khao", "source(s)" and "cite" plus the other common ones. Applied to the
# NFD form (base letters) before and after casefolding.
_CONFUSABLES = str.maketrans({
    # Cyrillic lowercase
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c",
    "у": "y", "х": "x", "ѕ": "s", "і": "i", "ј": "j",
    "һ": "h", "ԁ": "d", "ԛ": "q", "ԝ": "w", "к": "k",
    "ӏ": "l", "ɡ": "g",
    # Cyrillic uppercase (mapped directly; casefolding would give the lowercase form)
    "А": "a", "В": "b", "Е": "e", "К": "k", "М": "m",
    "Н": "h", "О": "o", "Р": "p", "С": "c", "Т": "t",
    "Х": "x", "Ѕ": "s", "І": "i", "Ј": "j", "Ү": "y",
    "Ԍ": "g",
    # Greek (capital Nu looks like N, small nu like v: mapped before casefolding)
    "ο": "o", "α": "a", "ι": "i", "κ": "k", "ν": "v",
    "υ": "u", "ϲ": "c", "ϳ": "j", "ρ": "p",
    "Α": "a", "Β": "b", "Ε": "e", "Ζ": "z", "Η": "h",
    "Ι": "i", "Κ": "k", "Μ": "m", "Ν": "n", "Ο": "o",
    "Ρ": "p", "Τ": "t", "Υ": "y", "Χ": "x", "Ϲ": "c",
    # Armenian
    "ո": "n", "ս": "u", "ց": "g", "օ": "o", "հ": "h",
    # Latin small capitals and IPA letters
    "ɴ": "n", "ɢ": "g", "ᴜ": "u", "ᴏ": "o", "ꜱ": "s",
    "ʀ": "r", "ᴄ": "c", "ᴇ": "e", "ı": "i", "ɑ": "a",
    "ɩ": "i",
})
# Default-ignorable code points that are not category Cf (fillers, variation selectors).
_IGNORABLE_EXTRA = frozenset(
    [chr(c) for c in (0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0)]
    + [chr(c) for c in range(0x180B, 0x1810)] + [chr(c) for c in range(0xFE00, 0xFE10)]
    + [chr(c) for c in range(0xE0100, 0xE01F0)])


# Markers for answer-text citations that could not be read (see citations_from_payload).
UNPARSED_CITATION = "\x00unparsed_citation"
ANSWER_TOO_LONG = "\x00answer_too_long_for_gate"


def strip_invisible(text: str) -> str:
    """Remove format characters (Unicode category Cf: zero-width space/joiners, BOM, bidi
    controls, soft hyphen, ...) and the other default-ignorable fillers."""
    if text.isascii():
        return text  # no Cf character is ASCII
    return "".join(c for c in text if c not in _IGNORABLE_EXTRA
                   and unicodedata.category(c) != "Cf")


def normalize_answer(text: str) -> str:
    """Text the strict citation parser reads: invisible characters removed, then NFKC
    (fullwidth brackets, colons and digits, NBSP, NFD-decomposed letters)."""
    return unicodedata.normalize("NFKC", strip_invisible(text).translate(_PRE_NFKC))


def fold_for_detection(text: str) -> str:
    """Detection copy: invisible characters removed, NFKC, look-alike letters mapped to
    Latin, casefolded, diacritics removed (đ -> d; NFD alone keeps đ)."""
    folded = unicodedata.normalize("NFD", normalize_answer(text)).translate(_CONFUSABLES)
    folded = unicodedata.normalize("NFD", folded.casefold())
    return _COMBINING_RE.sub("", folded).replace("\u0111", "d").translate(_CONFUSABLES)


def _decode_char_refs(text: str) -> str:
    """HTML character references decoded as the FE markdown renderer does (twice, for a
    double-encoded "&amp;#58;"), then invisible characters removed and NFKC again."""
    for _ in range(_CHAR_REF_PASSES):
        if "&" not in text:
            break
        text = html.unescape(text)
    return normalize_answer(text)


def _decode_uri_component(encoded: str) -> str:
    """JavaScript decodeURIComponent: every %XX run is UTF-8; invalid UTF-8 raises (the
    caller has already rejected a "%" not followed by two hex digits)."""
    return _PERCENT_RUN_RE.sub(
        lambda m: bytes.fromhex(m.group(0).replace("%", "")).decode("utf-8", "strict"), encoded)


def _parse_cite_links(text: str) -> tuple[list[tuple[str, str]], str]:
    """FE chip links ("#cite:<encoded stem>:<chunk>") read exactly as parseCiteHref reads
    them: (stem, chunk id) for each link, and the text without the links that parsed. A
    link is read only when its href token ends where the FE href would end (")", a quote,
    ">", whitespace or the end), the chunk id is 1 to 12 ASCII digits and the stem
    percent-decodes (decodeURIComponent would throw otherwise). Anything else stays in the
    text, where _CITE_LINK_MENTION_RE counts it as an unparsed mention."""
    links: list[tuple[str, str]] = []
    rest: list[str] = []
    last = 0
    for m in _CITE_LINK_RE.finditer(text):
        nxt = text[m.end():m.end() + 1]
        if nxt and nxt not in _CITE_LINK_END and not nxt.isspace():
            continue
        token = m.group(1)
        cut = token.rfind(":")
        if cut <= 0 or not _CITE_CHUNK_RE.fullmatch(token[cut + 1:]):
            continue
        encoded = token[:cut]
        if _BAD_PERCENT_RE.search(encoded):
            continue
        try:
            stem = _decode_uri_component(encoded)
        except UnicodeDecodeError:
            continue
        if not stem.strip():
            continue
        links.append((stem.strip(), token[cut + 1:]))
        rest.append(text[last:m.start()])
        last = m.end()
    rest.append(text[last:])
    return links, "".join(rest)


def _detection_copies(text: str) -> tuple[str, str]:
    """Folded copies the mention search reads: markdown marks removed, with and without
    HTML tags. Detection only; nothing here changes the answer that is returned."""
    unmarked = _MARKDOWN_MARK_RE.sub("", text)
    return fold_for_detection(unmarked), fold_for_detection(_HTML_TAG_RE.sub("", unmarked))


def _valid_delimiters(match: re.Match[str]) -> bool:
    return (match.group("left"), match.group("right")) in (("[", "]"), ("(", ")"))


def strip_chunk_citation_prefix(text: str) -> str:
    """Remove one bounded canonical chunk prefix; leave the chunk body untouched."""
    # The tag is produced by the retrieval adapter at the start of the chunk.
    max_prefix = _STEM_MAX_CHARS + 256
    prefix = text[:max_prefix]
    start = len(prefix) - len(prefix.lstrip(" \t"))
    if start > 32:
        return text
    match = _ANSWER_CITE_RE.match(prefix, start)
    if match is None or match.group("left") != "[" or not _valid_delimiters(match):
        return text
    return text[match.end():]


def _bounded_answer(answer: str) -> Optional[str]:
    if len(answer) > ANSWER_SCAN_MAX_CHARS:
        return None
    text = normalize_answer(answer)
    return text if len(text) <= ANSWER_SCAN_MAX_CHARS else None


def _split_answer(text: str) -> tuple[tuple[tuple[str, str], ...],
                                     tuple[tuple[str, str], ...], str, bool]:
    """(strict citations, FE chip links, prose without the strict citations, any
    unparsed mention). Chip links and mentions are read on detection copies only;
    the prose returned is the input with the strict citations detached."""
    parsed: list[tuple[str, str]] = []
    rest: list[str] = []
    last = 0
    for match in _ANSWER_CITE_RE.finditer(text):
        stem = match.group("stem").strip()
        if not stem or not _valid_delimiters(match):
            continue
        parsed.append((stem, match.group("chunk")))
        piece = text[last:match.start()]
        last = match.end()
        if last == len(text) or text[last] in " \t\r\n.,;:!?":
            piece = piece.rstrip(" \t")
        elif piece and piece[-1].isalnum() and text[last].isalnum():
            # Detaching a tag between two words must not concatenate them.
            piece += " "
        rest.append(piece)
    rest.append(text[last:])
    prose = "".join(rest)
    # Joining without a separator can only create mentions, never hide one.
    links, remaining = _parse_cite_links(_decode_char_refs(prose))
    unparsed = any(pattern.search(copy) is not None
                   for copy in _detection_copies(remaining) for pattern in _MENTION_RES)
    return tuple(parsed), tuple(links), prose, unparsed


def scan_answer(answer: str) -> tuple[tuple[tuple[str, str], ...], bool, bool]:
    """(parsed (stem, id) citations, any unparsed mention, too long to scan)."""
    text = _bounded_answer(answer)
    if text is None:
        return (), False, True
    parsed, links, _, unparsed = _split_answer(text)
    # Chip links are checked against the evidence like strict citations (an out-of-scope
    # stem is INVALID_SCOPE); publication never releases them as text.
    return parsed + links, unparsed, False


def _publication_text(answer: str, result: GateResult) -> Optional[tuple[str, list[dict[str, str]]]]:
    if len(answer) > ANSWER_SCAN_MAX_CHARS:
        return None
    # Detection may fold compatibility characters. Publication must not do so:
    # compatibility folding can change the meaning of ordinary notation.
    normalized = unicodedata.normalize("NFC", answer)
    if len(normalized) > ANSWER_SCAN_MAX_CHARS:
        return None
    citations, links, prose, unparsed = _split_answer(normalized)
    if unparsed or links or any(
        char not in _PUBLISHABLE_MARKS and unicodedata.category(char)[0] not in "LMN"
        for char in prose
    ):
        return None
    prose = prose.strip()
    if not prose or not any(unicodedata.category(char)[0] in "LN" for char in prose):
        return None
    checked: list[dict[str, str]] = []
    seen: set[int] = set()
    for stem, chunk in citations:
        index = _match_allowed(result, stem, chunk)
        if index is None:
            return None
        if index not in seen:
            seen.add(index)
            checked.append({"stem": result.allowed_citations[index][0], "chunk_id": chunk})
    return prose, checked


def enabled() -> bool:
    return (os.getenv("RAG_EVIDENCE_GATE", "0") or "").strip() == "1"


@dataclass(frozen=True, slots=True)
class GateResult:
    status: str
    reasons: tuple[str, ...]
    # (canonical stem, chunk id) of every evidence item the result allows to be shown.
    # Empty unless status is VERIFIED_PROVENANCE.
    allowed_citations: tuple[tuple[str, str], ...]
    # Text of each allowed item (parallel to allowed_citations), used only to check that a
    # displayed snippet is that item's text. In memory only: never in to_state or repr.
    allowed_texts: tuple[str, ...] = field(default=(), repr=False, compare=False)

    def to_state(self) -> dict[str, Any]:
        """Codes only: no text, no stems, no ids (safe for checkpoints and traces)."""
        return {"status": self.status,
                "reasons": [r for r in self.reasons if r in REASON_CODES]}

    def allows(self, stem: Any, chunk_id: Any) -> bool:
        if self.status != VERIFIED_PROVENANCE:
            return False
        if stem is None or (isinstance(stem, str) and not stem.strip()):
            # No source named: the entry is shown under the allowed item's id alone.
            return any(_same_id(chunk_id, cid) for _, cid in self.allowed_citations)
        canonical = canonical_source_stem(stem) if isinstance(stem, str) else ""
        return bool(canonical) and any(canonical == s and _same_id(chunk_id, cid)
                                       for s, cid in self.allowed_citations)

    def allows_source(self, stem: Any) -> bool:
        if self.status != VERIFIED_PROVENANCE or not isinstance(stem, str):
            return False
        canonical = canonical_source_stem(stem)
        return bool(canonical) and any(canonical == s for s, _ in self.allowed_citations)


def _fail_closed() -> GateResult:
    return GateResult(INVALID_SCOPE, ("gate_error",), ())


def _status_for(reasons: Iterable[str]) -> str:
    fired = {_REASON_STATUS.get(r, INVALID_SCOPE) for r in reasons}
    for status in PRECEDENCE:
        if status in fired and status != VERIFIED_PROVENANCE:
            return status
    return VERIFIED_PROVENANCE


def stricter(a: GateResult, b: Optional[Mapping[str, Any]]) -> GateResult:
    """Combine a fresh result with a recorded {status, reasons}: the stricter one wins.

    A recorded status that is not one of the five is corrupt state: fail closed.
    """
    if b is None:
        return a
    if not isinstance(b, Mapping):
        return _fail_closed()
    status = b.get("status")
    if status not in STATUSES:
        return _fail_closed()
    if PRECEDENCE.index(status) < PRECEDENCE.index(a.status):
        reasons = [r for r in (b.get("reasons") or []) if r in REASON_CODES]
        return GateResult(status, _ordered(reasons), ())
    return a


def _ordered(reasons: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(set(reasons), key=lambda r: _REASON_ORDER.get(r, len(_REASON_ORDER))))


def _same_id(cited: Any, chunk_id: str) -> bool:
    """A cited id matches an item id directly, or the legacy FAISS form ``legacy:<int>``."""
    if isinstance(cited, bool) or cited is None:
        return False
    text = str(cited).strip()
    if not text:
        return False
    return text == chunk_id or (chunk_id.startswith("legacy:") and chunk_id[len("legacy:"):] == text) \
        or (text.startswith("legacy:") and text[len("legacy:"):] == chunk_id)


def _coerce_scope(scope: Any) -> tuple[Optional[AuthorizedScope], Optional[str]]:
    if scope is None:
        return None, "scope_missing"
    if type(scope) is AuthorizedScope:
        # Revalidate anyway: object.__setattr__ can bypass the frozen guard.
        scope = scope.to_dict()
    try:
        return AuthorizedScope.from_json(scope), None
    except (TypeError, ValueError):
        return None, "scope_invalid"


@dataclass(frozen=True, slots=True)
class _Item:
    chunk_id: str
    stem: str
    text_present: bool
    legacy_id: Optional[int]
    text: str = ""


def _coerce_items(evidence_set: Any, scope: Optional[AuthorizedScope],
                  reasons: list[str]) -> list[_Item]:
    """Read evidence items one by one; every item is scope-checked here, not trusted."""
    if evidence_set is None:
        return []
    if isinstance(evidence_set, EvidenceSet):
        raw_scope: Any = evidence_set.scope.to_dict()
        raw_items: Any = [x.to_dict() for x in evidence_set.items]
    elif isinstance(evidence_set, Mapping):
        raw_scope = evidence_set.get("scope")
        raw_items = evidence_set.get("items")
    else:
        reasons.append("evidence_malformed")
        return []
    if raw_scope is not None and scope is not None:
        try:
            if AuthorizedScope.from_json(raw_scope).to_dict() != scope.to_dict():
                reasons.append("evidence_scope_mismatch")
        except (TypeError, ValueError):
            reasons.append("evidence_scope_mismatch")
    if not isinstance(raw_items, (list, tuple)):
        reasons.append("evidence_malformed")
        return []
    items: list[_Item] = []
    seen: set[str] = set()
    for raw in raw_items:
        if isinstance(raw, EvidenceItem):
            raw = raw.to_dict()
        stem = raw.get("source_stem") if isinstance(raw, Mapping) else None
        canonical = canonical_source_stem(stem) if isinstance(stem, str) else ""
        if not canonical:
            # Without a readable stem the item cannot be shown to be in scope.
            reasons.append("evidence_unscoped")
            continue
        if scope is not None and not scope.allows(canonical):
            reasons.append("evidence_outside_scope")
            continue
        chunk_id = raw.get("chunk_id")
        text = raw.get("text")
        if not isinstance(chunk_id, str) or not chunk_id.strip():
            reasons.append("evidence_incomplete")
            continue
        if chunk_id in seen:
            reasons.append("evidence_malformed")
            continue
        seen.add(chunk_id)
        try:
            EvidenceItem(chunk_id, canonical, text if isinstance(text, str) else "",
                         raw.get("retrieval_score"), raw.get("rerank_score"),
                         raw.get("legacy_embedding_id"), int(raw.get("rank") or 0))
        except (TypeError, ValueError):
            reasons.append("evidence_malformed")
        present = isinstance(text, str) and bool(
            strip_invisible(strip_chunk_citation_prefix(text)).strip())
        if not present:
            reasons.append("evidence_incomplete")
        legacy = raw.get("legacy_embedding_id")
        items.append(_Item(chunk_id.strip(), canonical, present,
                           legacy if type(legacy) is int else None,
                           text if isinstance(text, str) else ""))
    return items


def _split_citation(cited: Any) -> tuple[Optional[str], Any]:
    """(stem or None, id). An empty stem names no source, so only the id is checked."""
    if isinstance(cited, (tuple, list)) and len(cited) == 2:
        stem, cid = cited
        if stem is None or (isinstance(stem, str) and not stem.strip()):
            return None, cid
        return (stem if isinstance(stem, str) else ""), cid
    return None, cited


def evaluate(scope: Any, evidence_set: Any, answer_sources: Sequence[Any] = (),
             cited_ids: Sequence[Any] = (), answer_kind: str = KIND_RETRIEVAL,
             index_versions: Optional[Mapping[str, Any]] = None, auth_enabled: bool = True,
             *, basis_sources: Sequence[Any] = (), degraded: Sequence[str] = (),
             expected_cache_scope: Optional[str] = None) -> GateResult:
    """Pure and deterministic: same input, same output; no I/O, no model, no clock.

    scope           AuthorizedScope or its dict/JSON form (revalidated through the factory).
    evidence_set    EvidenceSet, its to_dict() form, or None.
    answer_sources  stems the answer shows as its sources; each must be an evidence stem.
    cited_ids       citations the answer shows: an id, or a (stem, id) pair.
    basis_sources   stems that shaped the answer without being chunk evidence (Memory Tree
                    node summaries): checked against the scope only.
    index_versions  {"at_retrieval": v1, "live": v2}; None or a missing side = unknown.
    degraded        reason codes the caller observed (projection failed, fallbacks).

    Any exception inside returns INVALID_SCOPE with reason gate_error (fail closed).
    """
    try:
        return _evaluate(scope, evidence_set, answer_sources, cited_ids, answer_kind,
                         index_versions, auth_enabled, basis_sources, degraded,
                         expected_cache_scope)
    except Exception as exc:  # noqa: BLE001 - the gate must never fail open
        _log.warning("evidence_gate_error exception=%s", type(exc).__name__)
        return _fail_closed()


def _evaluate(scope, evidence_set, answer_sources, cited_ids, answer_kind, index_versions,
              auth_enabled, basis_sources, degraded, expected_cache_scope) -> GateResult:
    if type(auth_enabled) is not bool:
        raise TypeError("auth_enabled must be a bool")
    reasons: list[str] = []
    sc, scope_err = _coerce_scope(scope)
    if scope_err:
        reasons.append(scope_err)
    elif auth_enabled and not sc.auth_protected:
        reasons.append("scope_public_with_auth")
    elif expected_cache_scope is not None and sc.cache_scope != expected_cache_scope:
        reasons.append("scope_user_mismatch")

    items = _coerce_items(evidence_set, sc, reasons)
    if not items:
        # An empty in-scope set means nothing was retrieved for this question, except for
        # answers whose basis is not chunk evidence by design: a Memory Tree summary
        # answer and a cached answer have an answer but no evidence from this request,
        # which the owner rules list as UNVERIFIED, not INSUFFICIENT_EVIDENCE.
        if answer_kind == KIND_MEMORY_TREE:
            reasons.append("memory_summary_without_chunks")
        elif answer_kind == KIND_CACHE:
            reasons.append("cached_without_evidence")
        else:
            reasons.append("no_evidence")

    for code in degraded or ():
        reasons.append(code if code in REASON_CODES else "evidence_degraded")

    if answer_kind not in _KNOWN_KINDS:
        reasons.append("answer_kind_unknown")
    elif answer_kind in (KIND_FALLBACK, KIND_NO_RETRIEVAL):
        reasons.append("evidence_degraded")
    if answer_kind == KIND_MEMORY_TREE:
        reasons.append("memory_tree_answer")

    item_stems = {i.stem for i in items}

    def _scope_check(stem: Any) -> Optional[str]:
        canonical = canonical_source_stem(stem) if isinstance(stem, str) else ""
        if not canonical:
            reasons.append("evidence_unscoped")
            return None
        if sc is not None and not sc.allows(canonical):
            reasons.append("cited_source_outside_scope")
            return None
        return canonical

    for stem in basis_sources or ():
        _scope_check(stem)
    for stem in answer_sources or ():
        canonical = _scope_check(stem)
        if canonical is not None and canonical not in item_stems:
            reasons.append("source_not_in_evidence")

    cited_any = False
    for cited in cited_ids or ():
        if cited == UNPARSED_CITATION:
            reasons.append("citation_unparsed")
            continue
        if cited == ANSWER_TOO_LONG:
            reasons.append("answer_too_long_for_gate")
            continue
        stem, cid = _split_citation(cited)
        canonical = None
        if stem is not None:
            canonical = _scope_check(stem)
            if canonical is None:
                continue
        matches = [i for i in items if _same_id(cid, i.chunk_id)
                   or (i.legacy_id is not None and _same_id(cid, str(i.legacy_id)))]
        if not matches:
            reasons.append("cited_id_unknown")
            continue
        cited_any = True
        if canonical is not None and all(m.stem != canonical for m in matches):
            reasons.append("citation_stem_mismatch")
    if answer_kind == KIND_MEMORY_TREE and not cited_any:
        reasons.append("memory_summary_without_chunks")

    at = live = None
    if isinstance(index_versions, Mapping):
        at, live = index_versions.get("at_retrieval"), index_versions.get("live")
    if at is not None and live is not None:
        if str(at) != str(live):
            reasons.append("index_version_mismatch")
    else:
        # Unknown on either side: stale evidence cannot be ruled out (UNVERIFIED).
        reasons.append("index_version_unknown")
        if answer_kind in _VERSION_DEPENDENT_KINDS:
            reasons.append("index_version_required")

    ordered = _ordered(reasons)
    status = _status_for(ordered)
    if status != VERIFIED_PROVENANCE:
        return GateResult(status, ordered, ())
    return GateResult(status, ordered, tuple((i.stem, i.chunk_id) for i in items),
                      tuple(i.text for i in items))


# ---- adapters from the query graph's state and the /query payload ------------------------

def answer_kind_for(state: Mapping[str, Any]) -> str:
    path = state.get("runtime_path")
    if state.get("crag_fallback") or state.get("gen_fallback"):
        return KIND_FALLBACK
    if path == KIND_MEMORY_TREE:
        return KIND_MEMORY_TREE
    if path == "cache":
        return KIND_CACHE
    if path in ("retrieval_empty", "empty_scope", "invalid_scope"):
        return KIND_NO_RETRIEVAL
    if path in (None, "", "full_retrieval", "retrieval"):
        return KIND_RETRIEVAL
    return str(path)


def is_memory_tree_answer(state: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """Memory Tree answers, including a Memory Tree answer served from the answer cache."""
    if state.get("runtime_path") == KIND_MEMORY_TREE:
        return True
    if state.get("runtime_path") == "cache":
        prov = state.get("evaluation_provenance")
        if isinstance(prov, Mapping) and prov.get("path") == KIND_MEMORY_TREE:
            return True
        return isinstance(payload, Mapping) and "memory_nodes" in payload
    return False


def evidence_from_state(state: Mapping[str, Any]) -> tuple[Optional[dict], list[str]]:
    """Build a to_dict()-shaped evidence set from the graph's final parallel lists.

    The legacy lists are what the model saw and what /query displays, so they are the
    evidence the gate checks. Items are not validated here (evaluate does it item by
    item), so a scope violation surfaces as INVALID_SCOPE rather than as an exception.
    """
    degraded: list[str] = []
    if "evidence_set" in state and state.get("evidence_set") is None:
        degraded.append("evidence_projection_failed")
    chunks = state.get("retrieved_chunks")
    if not isinstance(chunks, list) or not chunks:
        return None, degraded
    ids = state.get("retrieved_chunk_ids")
    stems = state.get("retrieved_stems")
    if not isinstance(ids, list) or not ids:
        degraded.append("evidence_missing_ids")
        return None, degraded
    if not isinstance(stems, list) or len(ids) != len(chunks) or len(stems) != len(chunks):
        degraded.append("evidence_misaligned")
        return None, degraded
    items = []
    for rank, (text, identifier, stem) in enumerate(zip(chunks, ids, stems), 1):
        legacy = identifier if type(identifier) is int and identifier >= 0 else None
        if legacy is not None:
            chunk_id: Any = f"legacy:{legacy}"
        elif isinstance(identifier, str):
            chunk_id = identifier
        else:
            chunk_id = None
        items.append({"chunk_id": chunk_id, "source_stem": stem, "text": text,
                      "retrieval_score": None, "rerank_score": None,
                      "legacy_embedding_id": legacy, "rank": rank})
    return {"scope": None, "items": items, "stage": "legacy",
            "rerank_status": state.get("rerank_status")}, degraded


def citations_from_payload(state: Mapping[str, Any], payload: Mapping[str, Any]
                           ) -> tuple[list[Any], list[Any], list[Any]]:
    """(answer_sources, cited_ids, basis_sources) that the payload would show."""
    if not isinstance(payload, Mapping):
        return [], [], []
    sources: list[Any] = []
    if isinstance(payload.get("sources"), list):
        sources.extend(payload["sources"])
    cited: list[Any] = []
    for c in payload.get("chunks") or []:
        if isinstance(c, Mapping):
            cited.append((c.get("stem"), c.get("chunk_id")))
        else:
            cited.append(c)
    for e in payload.get("evidence") or []:
        if isinstance(e, Mapping):
            cited.append((e.get("stem"), e.get("chunk_id")))
        else:
            cited.append(e)
    cited.extend(payload.get("evidence_chunk_ids") or [])
    answer = payload.get("answer")
    if isinstance(answer, str):
        parsed, unparsed, too_long = scan_answer(answer)
        cited.extend(parsed)
        if unparsed:
            cited.append(UNPARSED_CITATION)
        if too_long:
            cited.append(ANSWER_TOO_LONG)
    basis: list[Any] = []
    for node in payload.get("memory_nodes") or []:
        basis.append(node.get("source_stem") if isinstance(node, Mapping) else node)
    if not cited:
        # Finalize runs before /query builds payload["chunks"]: the same lists will be
        # shown, so their ids are the citations to check.
        ids = state.get("retrieved_chunk_ids")
        stems = state.get("retrieved_stems")
        if isinstance(ids, list) and isinstance(stems, list) and len(ids) == len(stems):
            cited.extend((s if isinstance(s, str) else None, i) for s, i in zip(stems, ids))
        if not sources and isinstance(state.get("retrieved_sources"), list):
            sources.extend(state["retrieved_sources"])
    return sources, cited, basis


def terminal_scope_rejection(state: Mapping[str, Any], payload: Optional[Mapping[str, Any]] = None) -> bool:
    """True when the graph has already rejected this request as INVALID_SCOPE."""
    if not isinstance(state, Mapping):
        return False
    if state.get("runtime_path") == "invalid_scope":
        return True
    for p in (payload, state.get("payload")):
        if isinstance(p, Mapping) and p.get("scope_status") == INVALID_SCOPE:
            return True
    return False


def evaluate_query_state(state: Mapping[str, Any], payload: Optional[Mapping[str, Any]], *,
                         auth_enabled: bool, live_index_version: Any = None) -> GateResult:
    """Collect the gate's inputs from a query-graph state and payload, then evaluate.

    ``live_index_version`` is a value or a zero-argument callable; the at-retrieval
    version is ``state["index_version_at_retrieval"]`` (set by the retrieval nodes under
    the flag with llm_cache.data_version, the same token as the live side). The
    PR-R3-05 ``evidence_set["index_version"]`` is NOT used: it is llm_cache.index_version
    (no cache epoch) read after retrieval, so it is a different token and comparing it
    with data_version would report STALE_EVIDENCE on every request. Either side None
    means ``index_version_unknown`` (UNVERIFIED): stale cannot be ruled out.
    """
    try:
        payload = payload if isinstance(payload, Mapping) else {}
        if terminal_scope_rejection(state, payload):
            # SI-PD-001: a scope rejection already made by the graph (CheckSources or the
            # retrieval-evidence check) is authoritative. Re-deriving a verdict from the
            # emptied state would read "no evidence" and turn the fixed 403 into
            # INSUFFICIENT_EVIDENCE / 200.
            return GateResult(INVALID_SCOPE, ("scope_invalid",), ())
        evidence, degraded = evidence_from_state(state)
        kind = answer_kind_for(state)
        sources, cited, basis = citations_from_payload(state, payload)
        at = state.get("index_version_at_retrieval")
        live = None
        if at is not None:
            # A callable is read only here, when there is something to compare it with.
            live = live_index_version() if callable(live_index_version) else live_index_version
        cache_scope = state.get("cache_scope")
        return evaluate(state.get("authorized_scope"), evidence, sources, cited, kind,
                        {"at_retrieval": at, "live": live}, bool(auth_enabled),
                        basis_sources=basis, degraded=degraded,
                        expected_cache_scope=cache_scope if isinstance(cache_scope, str) else None)
    except Exception as exc:  # noqa: BLE001
        _log.warning("evidence_gate_error exception=%s", type(exc).__name__)
        return _fail_closed()


def _with_reason(result: GateResult, code: str) -> GateResult:
    """Add one reason code and recompute the status (can only make it stricter)."""
    reasons = _ordered((*result.reasons, code))
    status = _status_for(reasons)
    if status == VERIFIED_PROVENANCE:
        return GateResult(status, reasons, result.allowed_citations, result.allowed_texts)
    return GateResult(status, reasons, ())


def _shown_texts(item_text: str) -> tuple[str, ...]:
    """What a displayed entry may hold for an item: its text, or the text without the chunk
    tag, as `_attach_evidence` and the Memory Tree payload build it."""
    raw = item_text.strip().replace("\x00", "")
    body = strip_chunk_citation_prefix(item_text).strip().replace("\x00", "")
    return (body, raw) if body != raw else (body,)


def _text_matches(value: Any, item_text: str) -> bool:
    """A displayed snippet/text must equal the item's text or be a prefix of it (the
    600-character cut adds a trailing ellipsis). Anything else is not that item's text."""
    if not isinstance(value, str):
        return False
    candidates = _shown_texts(item_text)
    for shown in {value, value.strip()}:
        for text in candidates:
            if text.startswith(shown):
                return True
            if shown.endswith("\u2026") and text.startswith(shown[:-1]):
                return True
    return False


def _match_allowed(result: GateResult, stem: Any, chunk_id: Any) -> Optional[int]:
    """Index of the allowed item a displayed entry names, or None."""
    if stem is None or (isinstance(stem, str) and not stem.strip()):
        canonical = None
    elif isinstance(stem, str):
        canonical = canonical_source_stem(stem)
        if not canonical:
            return None
    else:
        return None
    for index, (s, cid) in enumerate(result.allowed_citations):
        if (canonical is None or canonical == s) and _same_id(chunk_id, cid):
            return index
    return None


def _kept_entries(entries: list, result: GateResult) -> list:
    """Entries naming an allowed item, at most one per item, whose shown text is that
    item's text. Duplicates and entries with other text are dropped."""
    kept: list = []
    used: set[int] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        index = _match_allowed(result, entry.get("stem"), entry.get("chunk_id"))
        if index is None or index in used:
            continue
        item_text = result.allowed_texts[index] if index < len(result.allowed_texts) else None
        if any(key in entry and (item_text is None or not _text_matches(entry[key], item_text))
               for key in ("snippet", "text")):
            continue
        used.add(index)
        kept.append(entry)
    return kept


def apply_to_payload(payload: dict, state: Mapping[str, Any], *, auth_enabled: bool,
                     live_index_version: Any = None) -> GateResult:
    """Mutate a /query payload: evidence stays only under VERIFIED_PROVENANCE.

    Evidence keys are removed first and put back (filtered to allowed items, one entry
    per item, shown text bound to the item's text) only after a VERIFIED_PROVENANCE
    result, so an exception anywhere leaves them withheld. A payload without an answer
    (error payloads) is UNVERIFIED (answer_missing): its evidence is always withheld. The
    answer text is not changed. Memory Tree answers get MEMORY_TREE_LABEL.
    """
    withheld = {k: payload.pop(k) for k in EVIDENCE_PAYLOAD_KEYS if k in payload}
    result = _fail_closed()
    memory = False
    try:
        memory = is_memory_tree_answer(state, {**payload, **withheld})
        result = evaluate_query_state(state, {**payload, **withheld}, auth_enabled=auth_enabled,
                                      live_index_version=live_index_version)
        result = stricter(result, state.get("evidence_gate"))
        answer = payload.get("answer")
        if not isinstance(answer, str) or not strip_invisible(answer).strip():
            result = _with_reason(result, "answer_missing")
    except Exception as exc:  # noqa: BLE001
        _log.warning("evidence_gate_error exception=%s", type(exc).__name__)
        result = _fail_closed()
    payload["evidence_status"] = result.status
    if memory:
        payload["answer_label"] = MEMORY_TREE_LABEL
    if result.status != VERIFIED_PROVENANCE:
        return result
    # Memory Tree node summaries are not chunk provenance: never shown under the gate.
    for key in ("chunks", "evidence"):
        value = withheld.get(key)
        if isinstance(value, list):
            kept = _kept_entries(value, result)
            if kept:
                payload[key] = kept
    if isinstance(withheld.get("evidence_chunk_ids"), list):
        allowed_ids: list = []
        used: set[int] = set()
        for cid in withheld["evidence_chunk_ids"]:
            index = _match_allowed(result, None, cid)
            if index is not None and index not in used:
                used.add(index)
                allowed_ids.append(cid)
        if allowed_ids:
            payload["evidence_chunk_ids"] = allowed_ids
    if isinstance(withheld.get("sources"), list):
        kept_sources: list = []
        seen_stems: set[str] = set()
        for source in withheld["sources"]:
            if result.allows_source(source) and canonical_source_stem(source) not in seen_stems:
                seen_stems.add(canonical_source_stem(source))
                kept_sources.append(source)
        if kept_sources:
            payload["sources"] = kept_sources
    return result
