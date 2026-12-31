# backend/test_stage_b.py
"""Stage B tests: strict agent schemas, staged copy + Docker isolation, test guard, rollback, and ablations."""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND_DIR)

import pipeline
from pipeline import (
    EditorOutput,
    PlannerOutput,
    ReviewerOutput,
    parse_editor_blocks,
    parse_strict_json,
    reject_placeholder_paths,
    run_pipeline,
    run_tester_agent,
)
from staging import check_test_preservation, commit_staged_changes, discard_staged_changes, rollback_files
from store import init_db


class StageBTests(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="stage_b_ws_")
        self.db_path = os.path.join(self.ws, "stage_b.db")
        init_db(self.db_path)

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_strict_schema_validation(self):
        """Planner, Editor, and Reviewer outputs must pass strict Pydantic schema checks."""
        p_ok, err1 = parse_strict_json('{"steps": ["step 1"], "target_files": ["a.py"]}', PlannerOutput)
        self.assertIsNotNone(p_ok)
        self.assertEqual(err1, "")

        p_bad, err2 = parse_strict_json('{"steps": []}', PlannerOutput)
        self.assertIsNone(p_bad)
        self.assertNotEqual(err2, "")

        e_bad, _ = parse_strict_json('{"edits": [{"path": "a.py", "action": "invalid"}]}', EditorOutput)
        self.assertIsNone(e_bad)

        r_ok, _ = parse_strict_json('<think>reasoning</think>\n{"approved": true, "issues": [], "summary": "LGTM"}', ReviewerOutput)
        self.assertIsNotNone(r_ok)
        self.assertTrue(r_ok.approved)

    def test_editor_block_parser_search_replace_and_placeholder_rejection(self):
        """Editor parser handles fenced WRITE, SEARCH/REPLACE EDIT, <think> tags, and rejects 'file.py'."""
        raw_write = (
            "<think>plan first</think>\n"
            "FILE: todo.py\n"
            "ACTION: WRITE\n"
            "```python\n"
            "def greet() -> str:\n"
            "    return 'hi'\n"
            "```\n"
        )
        parsed_w, err_w = parse_editor_blocks(raw_write)
        self.assertIsNotNone(parsed_w, err_w)
        self.assertEqual(parsed_w.edits[0].path, "todo.py")
        self.assertEqual(parsed_w.edits[0].action, "write")
        self.assertIn("def greet", parsed_w.edits[0].content or "")

        raw_edit = (
            "FILE: todo.py\n"
            "ACTION: EDIT\n"
            "<<<<<<< SEARCH\n"
            "return 'hi'\n"
            "=======\n"
            "return 'hello'\n"
            ">>>>>>> REPLACE\n"
        )
        parsed_e, err_e = parse_editor_blocks(raw_edit)
        self.assertIsNotNone(parsed_e, err_e)
        self.assertEqual(parsed_e.edits[0].action, "edit")
        self.assertEqual(parsed_e.edits[0].old_text, "return 'hi'")
        self.assertEqual(parsed_e.edits[0].new_text, "return 'hello'")

        raw_placeholder = (
            "FILE: file.py\n"
            "ACTION: WRITE\n"
            "```python\n"
            "print('placeholder')\n"
            "```\n"
        )
        parsed_ph, _ = parse_editor_blocks(raw_placeholder)
        self.assertIsNotNone(parsed_ph)
        err_ph = reject_placeholder_paths(parsed_ph.edits, existing_files=[], target_files=["todo.py"], user_prompt="Create a todo CLI")
        self.assertIsNotNone(err_ph)
        self.assertIn("file.py", err_ph)

    def test_test_preservation_guard_blocks_deleting_or_weakening_tests(self):
        """Editor must not delete existing test files, remove test functions, or drop assertions."""
        orig = "def test_add():\n    assert 1 + 1 == 2\n    assert 2 + 2 == 4\n"
        ok_del, msg_del = check_test_preservation("tests/test_math.py", orig, "", is_delete=True)
        self.assertFalse(ok_del)
        self.assertIn("delete", msg_del.lower())

        fewer_tests = "# cleared\n"
        ok_fn, msg_fn = check_test_preservation("test_math.py", orig, fewer_tests)
        self.assertFalse(ok_fn)
        self.assertIn("removed existing tests", msg_fn.lower())

        fewer_asserts = "def test_add():\n    assert 1 + 1 == 2\n"
        ok_as, msg_as = check_test_preservation("test_math.py", orig, fewer_asserts)
        self.assertFalse(ok_as)
        self.assertIn("weakened", msg_as.lower())

        stronger = orig + "\ndef test_sub():\n    assert 5 - 2 == 3\n"
        ok_good, _ = check_test_preservation("test_math.py", orig, stronger)
        self.assertTrue(ok_good)

    def test_js_html_tester_reports_tests_not_run(self):
        """For HTML/JS projects, Tester must state clearly that runtime tests were not run."""
        with open(os.path.join(self.ws, "index.html"), "w", encoding="utf-8") as fh:
            fh.write(
                "<!doctype html><html><body>"
                "<div id='out'>0</div><button id='btn' onclick='inc()'>+</button>"
                "<script>function inc(){document.getElementById('out').textContent='1';}</script>"
                "</body></html>"
            )
        res = asyncio.run(run_tester_agent(self.ws))
        self.assertTrue(res["passed"])
        self.assertTrue(res["js_tests_not_run"])
        self.assertTrue(any("not run" in n.lower() for n in res["notes"]))

    def test_staged_isolation_max_3_attempts_commit_and_rollback(self):
        """All edits & Docker tests run on staged copy; real workspace untouched until commit; rollback restores."""
        app_path = os.path.join(self.ws, "calc.py")
        test_path = os.path.join(self.ws, "test_calc.py")
        with open(app_path, "w", encoding="utf-8") as fh:
            fh.write("def add(a: int, b: int) -> int:\n    return a + b\n")
        with open(test_path, "w", encoding="utf-8") as fh:
            fh.write("from calc import add\ndef test_add() -> None:\n    assert add(2, 3) == 5\n")

        call_log = []

        async def fake_generate(model, prompt, system=None, **kwargs):
            s = (system or "").lower()
            call_log.append(s[:30])
            if "planner" in s:
                return json.dumps({
                    "steps": ["Add multiply function", "Add unit test for multiply"],
                    "target_files": ["calc.py", "test_calc.py"],
                    "affected_files": [],
                    "notes": "Keep add intact",
                })
            if "editor" in s:
                # Attempt 1 intentionally fails pytest to verify retry, Attempt 2 fixes it
                editor_calls = sum(1 for c in call_log if "editor" in c)
                if editor_calls == 1:
                    return (
                        "FILE: calc.py\n"
                        "ACTION: WRITE\n"
                        "```python\n"
                        "def add(a: int, b: int) -> int:\n"
                        "    return a + b\n\n"
                        "def mul(a: int, b: int) -> int:\n"
                        "    return a + b\n"
                        "```\n"
                        "FILE: test_calc.py\n"
                        "ACTION: WRITE\n"
                        "```python\n"
                        "from calc import add, mul\n"
                        "def test_add() -> None:\n"
                        "    assert add(2, 3) == 5\n"
                        "def test_mul() -> None:\n"
                        "    assert mul(3, 4) == 12\n"
                        "```\n"
                    )
                return (
                    "FILE: calc.py\n"
                    "ACTION: EDIT\n"
                    "<<<<<<< SEARCH\n"
                    "def mul(a: int, b: int) -> int:\n"
                    "    return a + b\n"
                    "=======\n"
                    "def mul(a: int, b: int) -> int:\n"
                    "    return a * b\n"
                    ">>>>>>> REPLACE\n"
                )
            if "reviewer" in s:
                return json.dumps({"approved": True, "issues": [], "summary": "All tests pass and diff is clean."})
            return "{}"

        with patch.object(pipeline, "generate_single", side_effect=fake_generate):
            result = asyncio.run(
                run_pipeline(
                    self.ws,
                    "Add mul(a, b) with tests",
                    db_path=self.db_path,
                    use_graph=True,
                    use_reviewer=True,
                    max_attempts=3,
                )
            )

        staged_dir = result["staged_dir"]
        try:
            self.assertEqual(result["status"], "awaiting_approval")
            self.assertEqual(result["attempts"], 2)
            self.assertTrue(result["tester"]["passed"])
            # Real workspace MUST NOT be modified before approval
            with open(app_path, "r", encoding="utf-8") as fh:
                self.assertNotIn("def mul", fh.read())

            # Commit staged changes -> real workspace updated
            committed = commit_staged_changes(staged_dir, self.ws, result["diffs"], db_path=self.db_path)
            self.assertEqual(set(committed), {"calc.py", "test_calc.py"})
            with open(app_path, "r", encoding="utf-8") as fh:
                self.assertIn("def mul", fh.read())

            # Rollback -> real workspace restored to original state
            restored = rollback_files(self.ws, committed, db_path=self.db_path)
            self.assertEqual(set(restored), {"calc.py", "test_calc.py"})
            with open(app_path, "r", encoding="utf-8") as fh:
                self.assertNotIn("def mul", fh.read())
        finally:
            discard_staged_changes(staged_dir)


if __name__ == "__main__":
    unittest.main()
