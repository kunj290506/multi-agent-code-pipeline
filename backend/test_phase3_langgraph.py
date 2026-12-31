# backend/test_phase3_langgraph.py
"""Phase 3 tests: LangGraph change flow (approve, reject, failed check + retry once, no tests, targeted edits)."""

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND_DIR)

import langgraph_pipeline as lgp
import prompts
import retrieval
import store


async def _fake_embed_texts(texts, model="nomic-embed-text", **kwargs):
    dims = 64
    vectors = []
    for text in texts:
        vec = [0.0] * dims
        for tok in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", (text or "").lower()):
            idx = int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16) % dims
            vec[idx] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        vectors.append([v / norm for v in vec])
    return vectors


class Phase3LangGraphTests(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="p3_lg_")
        self.db_path = os.path.join(self.ws, "p3.db")
        store.init_db(self.db_path)

        with open(os.path.join(self.ws, "calc.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "def add(a: int, b: int) -> int:\n"
                "    return a - b\n\n"
                "def helper(x: int) -> int:\n"
                "    return x * 2\n"
            )
        with open(os.path.join(self.ws, "caller.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "from calc import add\n\n"
                "def compute() -> int:\n"
                "    return add(2, 3)\n"
            )
        with open(os.path.join(self.ws, "test_calc.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "from calc import add\n\n"
                "def test_add():\n"
                "    assert add(2, 3) == 5\n"
            )

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_system_prompt_rewritten_without_webapp_rules(self):
        self.assertIn("TARGETED REPLACEMENTS ONLY", prompts.SYSTEM_PROMPT)
        self.assertNotIn("DOM INTERACTIVITY", prompts.SYSTEM_PROMPT)
        self.assertNotIn("index.html", prompts.SYSTEM_PROMPT)

    def test_approve_flow_saves_and_updates_map(self):
        async def fake_gen(model, prompt, system="", **kwargs):
            if "Planner" in system:
                return json.dumps({
                    "steps": ["Fix add() operator in calc.py"],
                    "target_files": ["calc.py"],
                    "affected_files": ["caller.py"],
                    "notes": "Change subtraction to addition",
                })
            return (
                "FILE: calc.py\n"
                "ACTION: EDIT\n"
                "<<<<<<< SEARCH\n"
                "    return a - b\n"
                "=======\n"
                "    return a + b\n"
                ">>>>>>> REPLACE\n"
            )

        graph = lgp.build_change_graph()
        with patch.object(retrieval, "embed_texts", side_effect=_fake_embed_texts), \
             patch.object(lgp, "generate_single", side_effect=fake_gen):
            paused = asyncio.run(
                lgp.start_langgraph_change(self.ws, "Fix add() in calc.py", db_path=self.db_path, graph=graph)
            )
            self.assertEqual(paused["status"], "awaiting_approval")
            self.assertEqual(paused["tests_status"], "passed")
            self.assertEqual(paused["attempts"], 1)
            self.assertTrue(len(paused["diffs"]) == 1)
            self.assertIn("caller.py", paused["affected_files"])

            # Real workspace untouched before approval
            with open(os.path.join(self.ws, "calc.py"), "r", encoding="utf-8") as fh:
                self.assertIn("return a - b", fh.read())

            resumed = asyncio.run(lgp.resume_langgraph_change(graph, paused["thread_id"], "approve"))
            self.assertEqual(resumed["status"], "saved")
            self.assertEqual(resumed["committed_files"], ["calc.py"])
            self.assertGreaterEqual(resumed["map_update_stats"]["changed_files"], 1)

            with open(os.path.join(self.ws, "calc.py"), "r", encoding="utf-8") as fh:
                self.assertIn("return a + b", fh.read())

    def test_reject_flow_discards_staged_and_leaves_files_untouched(self):
        async def fake_gen(model, prompt, system="", **kwargs):
            if "Planner" in system:
                return json.dumps({"steps": ["Fix add"], "target_files": ["calc.py"], "affected_files": []})
            return (
                "FILE: calc.py\n"
                "ACTION: EDIT\n"
                "<<<<<<< SEARCH\n"
                "    return a - b\n"
                "=======\n"
                "    return a + b\n"
                ">>>>>>> REPLACE\n"
            )

        graph = lgp.build_change_graph()
        with patch.object(retrieval, "embed_texts", side_effect=_fake_embed_texts), \
             patch.object(lgp, "generate_single", side_effect=fake_gen):
            paused = asyncio.run(
                lgp.start_langgraph_change(self.ws, "Fix add() in calc.py", db_path=self.db_path, graph=graph)
            )
            self.assertEqual(paused["status"], "awaiting_approval")
            staged_dir = paused["staged_dir"]
            self.assertTrue(os.path.isdir(staged_dir))

            resumed = asyncio.run(lgp.resume_langgraph_change(graph, paused["thread_id"], "reject"))
            self.assertEqual(resumed["status"], "rejected")
            self.assertEqual(resumed["committed_files"], [])
            self.assertFalse(os.path.isdir(staged_dir))
            with open(os.path.join(self.ws, "calc.py"), "r", encoding="utf-8") as fh:
                self.assertIn("return a - b", fh.read())

    def test_failed_check_retries_once_and_recovers(self):
        edit_calls = {"n": 0}

        async def fake_gen(model, prompt, system="", **kwargs):
            if "Planner" in system:
                return json.dumps({"steps": ["Fix add"], "target_files": ["calc.py"], "affected_files": []})
            edit_calls["n"] += 1
            if edit_calls["n"] == 1:
                # First attempt: wrong replacement -> pytest fails
                return (
                    "FILE: calc.py\n"
                    "ACTION: EDIT\n"
                    "<<<<<<< SEARCH\n"
                    "    return a - b\n"
                    "=======\n"
                    "    return a * b\n"
                    ">>>>>>> REPLACE\n"
                )
            # Second attempt (retry once): fixes it
            return (
                "FILE: calc.py\n"
                "ACTION: EDIT\n"
                "<<<<<<< SEARCH\n"
                "    return a * b\n"
                "=======\n"
                "    return a + b\n"
                ">>>>>>> REPLACE\n"
            )

        graph = lgp.build_change_graph()
        with patch.object(retrieval, "embed_texts", side_effect=_fake_embed_texts), \
             patch.object(lgp, "generate_single", side_effect=fake_gen):
            paused = asyncio.run(
                lgp.start_langgraph_change(self.ws, "Fix add() in calc.py", db_path=self.db_path, graph=graph)
            )
            self.assertEqual(paused["attempts"], 2)
            self.assertEqual(paused["status"], "awaiting_approval")
            self.assertEqual(paused["tests_status"], "passed")

    def test_full_file_rewrite_blocked_and_fails_after_retry(self):
        async def fake_gen(model, prompt, system="", **kwargs):
            if "Planner" in system:
                return json.dumps({"steps": ["Rewrite"], "target_files": ["calc.py"], "affected_files": []})
            return (
                "FILE: calc.py\n"
                "ACTION: WRITE\n"
                "```python\n"
                "def add(a, b):\n    return a + b\n"
                "```\n"
            )

        graph = lgp.build_change_graph()
        with patch.object(retrieval, "embed_texts", side_effect=_fake_embed_texts), \
             patch.object(lgp, "generate_single", side_effect=fake_gen):
            res = asyncio.run(
                lgp.start_langgraph_change(self.ws, "Fix add() in calc.py", db_path=self.db_path, graph=graph)
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["attempts"], 2)
            self.assertIn("Full-file rewrite blocked", res["error"])

    def test_no_tests_project_reports_no_tests_honestly(self):
        os.remove(os.path.join(self.ws, "test_calc.py"))

        async def fake_gen(model, prompt, system="", **kwargs):
            if "Planner" in system:
                return json.dumps({"steps": ["Fix add"], "target_files": ["calc.py"], "affected_files": []})
            return (
                "FILE: calc.py\n"
                "ACTION: EDIT\n"
                "<<<<<<< SEARCH\n"
                "    return a - b\n"
                "=======\n"
                "    return a + b\n"
                ">>>>>>> REPLACE\n"
            )

        graph = lgp.build_change_graph()
        with patch.object(retrieval, "embed_texts", side_effect=_fake_embed_texts), \
             patch.object(lgp, "generate_single", side_effect=fake_gen):
            paused = asyncio.run(
                lgp.start_langgraph_change(self.ws, "Fix add() in calc.py", db_path=self.db_path, graph=graph)
            )
            self.assertEqual(paused["status"], "awaiting_approval")
            self.assertEqual(paused["tests_status"], "no_tests")
            self.assertIn("No tests found", paused["check_report"])


if __name__ == "__main__":
    unittest.main()
