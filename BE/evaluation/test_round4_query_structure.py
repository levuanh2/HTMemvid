"""Synthetic B1 contracts; no corpus or model is needed."""
from __future__ import annotations

import json
import subprocess
import sys
import unicodedata
import unittest

from evaluation.round4_shadow import (
    Intent,
    QueryStructure,
    choose_route,
    extract_features,
)


class QueryStructureTests(unittest.TestCase):
    def test_single_intent_shapes_and_conservative_routes(self) -> None:
        cases = (
            ("Nội dung chính của tài liệu này là gì?", QueryStructure.DOCUMENT_OVERVIEW, "D"),
            ("Tài liệu này gồm những chương nào?", QueryStructure.DOCUMENT_OVERVIEW, "D"),
            ("Tóm tắt chương 2 của tài liệu này", QueryStructure.CHAPTER_SUMMARY, "D"),
            ("Chương IV nói về điều gì?", QueryStructure.CHAPTER_SUMMARY, "D"),
            ("Ý chính của mục 3.2 là gì?", QueryStructure.CHAPTER_SUMMARY, "D"),
            ("Định nghĩa độ dẫn điện là gì?", QueryStructure.DEFINITION, "B"),
            ("Các bước đo độ dẫn điện là gì?", QueryStructure.EXPLANATION, "A"),
            ("Giải thích vì sao công thức đổi đơn vị này đúng?", QueryStructure.EXPLANATION, "A"),
            ("Thời gian hoàn thành là bao lâu?", QueryStructure.NUMBER, "A"),
            ("Cần bao nhiêu bộ phận cho mẫu thử?", QueryStructure.NUMBER, "B"),
            ("Công thức tính thể tích là gì?", QueryStructure.FORMULA, "A"),
            ("Hãy viết phương trình mô tả chuyển động.", QueryStructure.FORMULA, "A"),
            ("Khác biệt giữa A và B là gì?", QueryStructure.COMPARISON, "A"),
            ("Các mục này nằm ở đâu?", QueryStructure.FACTOID, "B"),
        )
        for query, expected_shape, expected_route in cases:
            with self.subTest(query=query):
                features = extract_features(query)
                self.assertEqual(features.structure, expected_shape)
                self.assertIsNone(features.resolved_structure)
                self.assertEqual(choose_route(features, selected_source_count=1).pipeline_id, expected_route)

    def test_summary_scope_and_false_source_cues(self) -> None:
        for query in ("Tóm tắt chương trình nghiên cứu mới", "Tóm tắt phần mềm chỉnh ảnh"):
            with self.subTest(query=query):
                features = extract_features(query)
                self.assertEqual(features.structure, QueryStructure.SUMMARY_UNSPECIFIED)
                self.assertEqual(choose_route(features, selected_source_count=1).pipeline_id, "A")
        chapter = extract_features("Tóm tắt chương 2")
        self.assertEqual(chapter.structure, QueryStructure.CHAPTER_SUMMARY)
        for selected in (0, 2):
            self.assertEqual(choose_route(chapter, selected_source_count=selected).pipeline_id, "A")

    def test_multi_intent_and_unknown_followup_targets(self) -> None:
        for query in (
            "Tóm tắt tài liệu này và giải thích vì sao phần cuối quan trọng.",
            "Hãy viết công thức rồi giải thích các ký hiệu.",
            "Độ dài là bao nhiêu và tiến độ mất bao lâu?",
            "Chương 1 nói về điều gì? So sánh với chương 2.",
        ):
            with self.subTest(query=query):
                f = extract_features(query)
                self.assertEqual(f.structure, QueryStructure.MULTI_INTENT)
                self.assertTrue(f.multi_intent)
                self.assertEqual(choose_route(f, selected_source_count=1).pipeline_id, "A")
        for query in ("?", "Nó là gì?", "Không rõ phần nào đó"):
            with self.subTest(query=query):
                f = extract_features(query)
                self.assertEqual(f.structure, QueryStructure.AMBIGUOUS)
                self.assertTrue(f.ambiguous)
                self.assertEqual(choose_route(f, selected_source_count=1).pipeline_id, "A")

    def test_followup_keeps_separate_rewrite_shape_without_expanding_scope(self) -> None:
        original = "Còn phần đó thì sao?"
        unresolved = extract_features(original)
        self.assertEqual(unresolved.structure, QueryStructure.FOLLOW_UP)
        self.assertIsNone(unresolved.resolved_structure)
        self.assertEqual(choose_route(unresolved, selected_source_count=1).pipeline_id, "A")
        resolved = extract_features(original, rewritten_query="Chương II nói về điều gì?")
        self.assertEqual(resolved.structure, QueryStructure.FOLLOW_UP)
        self.assertEqual(resolved.resolved_structure, QueryStructure.CHAPTER_SUMMARY)
        self.assertEqual(choose_route(resolved, selected_source_count=1).pipeline_id, "D")
        self.assertEqual(choose_route(resolved, selected_source_count=2).pipeline_id, "A")
        conflicting = extract_features("Còn so sánh A và B?", rewritten_query="Chương II nói về gì?")
        self.assertEqual(conflicting.resolved_structure, QueryStructure.MULTI_INTENT)
        self.assertEqual(choose_route(conflicting, selected_source_count=1).pipeline_id, "A")
        unsure = extract_features("Còn không rõ phần nào đó?", rewritten_query="Chương II nói về điều gì?")
        self.assertEqual(unsure.resolved_structure, QueryStructure.AMBIGUOUS)
        self.assertEqual(choose_route(unsure, selected_source_count=1).pipeline_id, "A")
        self.assertFalse(extract_features("Con bò là gì?").followup)

    def test_accented_and_unaccented_structure_equivalence(self) -> None:
        query = "Tóm tắt chương 2 của tài liệu này"
        expected = extract_features(query)
        self.assertEqual(extract_features(unicodedata.normalize("NFD", query)), expected)
        self.assertEqual(extract_features("Tom tat chuong 2 cua tai lieu nay"), expected)

    def test_formula_intent_does_not_substitute_for_evidence(self) -> None:
        formula = extract_features("Công thức tính lực là gì?")
        self.assertEqual(formula.intent, Intent.FORMULA)
        self.assertEqual(choose_route(formula, selected_source_count=1).pipeline_id, "A")
        with self.assertRaises(TypeError):
            choose_route(formula, selected_source_count=1, evidence_state="empty")

    def test_public_cli_reports_candidate_not_execution(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "evaluation.round4_shadow", "Tóm tắt chương 2", "--source-count", "1"],
            check=True, capture_output=True, text=True, timeout=5,
        )
        trace = json.loads(result.stdout)
        self.assertEqual((trace["would_route"], trace["actual_route"]), ("D", "A"))


if __name__ == "__main__":
    unittest.main()
