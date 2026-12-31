# backend/test_phase2_retrieval.py
"""Phase 2 tests: NUM_CTX=8192 budget-fitted function selection, /retrieval/search API, and model defaults."""

import asyncio
import hashlib
import math
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND_DIR)

import context as ctx_mod
import llm
import main as backend_main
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


class Phase2RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="p2_ret_")
        self.db_path = os.path.join(self.ws, "p2.db")
        store.init_db(self.db_path)

        with open(os.path.join(self.ws, "billing.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "def calculate_discount(price: float, pct: float) -> float:\n"
                "    return round(price * (1.0 - pct / 100.0), 2)\n\n"
                "def huge_unrelated_helper(x: int) -> int:\n"
                + "".join(f"    x += {i}\n" for i in range(200))
                + "    return x\n"
            )
        with open(os.path.join(self.ws, "checkout.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "from billing import calculate_discount\n\n"
                "def finalize_order(total: float) -> float:\n"
                "    return calculate_discount(total, 10.0)\n"
            )
        with open(os.path.join(self.ws, "noise.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "def unrelated_report() -> str:\n"
                + "".join(f"    line_{i} = 'padding text {i}'\n" for i in range(250))
                + "    return 'done'\n"
            )

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_model_defaults_use_qwen_and_nomic(self):
        self.assertEqual(llm.DEFAULT_MODEL, "qwen2.5:7b-instruct-q4_K_M")
        self.assertEqual(retrieval.EMBED_MODEL, "nomic-embed-text")

    def test_select_functions_within_budget_never_exceeds_num_ctx(self):
        with patch.object(retrieval, "embed_texts", side_effect=_fake_embed_texts):
            ret = asyncio.run(
                retrieval.hybrid_retrieve(
                    self.ws,
                    "Fix calculate_discount rounding in billing",
                    db_path=self.db_path,
                    top_k=5,
                    use_graph=True,
                    use_embeddings=True,
                )
            )
        # Tight budget: NUM_CTX=8192 with large reserved instructions+reply -> small context budget
        packed = retrieval.select_functions_within_budget(
            workspace_root=self.ws,
            query="Fix calculate_discount rounding in billing",
            related_files=ret["related_files"],
            num_ctx=8192,
            instructions_tokens=5600,
            reply_headroom=2048,
            db_path=self.db_path,
        )
        budget = packed["budget_info"]
        self.assertEqual(budget["num_ctx"], 8192)
        self.assertLessEqual(budget["used_tokens"], budget["context_budget_tokens"])
        self.assertGreater(len(packed["selected_functions"]), 0)
        # Targeted function selected, not the entire 250-line noise.py
        fn_names = [f["qualname"] for f in packed["selected_functions"]]
        self.assertIn("calculate_discount", fn_names)

    def test_build_context_with_metadata_includes_selected_files_and_reasons(self):
        with patch.object(retrieval, "embed_texts", side_effect=_fake_embed_texts):
            msgs, meta = asyncio.run(
                ctx_mod.build_context_with_metadata(
                    session_id="s1",
                    user_message="Update calculate_discount in billing",
                    raw_history=[],
                    workspace_root=self.ws,
                    model="qwen2.5:7b-instruct-q4_K_M",
                    db_path=self.db_path,
                )
            )
        self.assertGreaterEqual(len(msgs), 2)
        self.assertGreater(len(meta["selected_files"]), 0)
        self.assertGreater(len(meta["selected_functions"]), 0)
        self.assertTrue(any(f["path"] == "billing.py" for f in meta["selected_files"]))
        self.assertLessEqual(meta["budget_info"]["used_tokens"], meta["budget_info"]["context_budget_tokens"])

    def test_retrieval_search_api_returns_files_functions_and_reasons(self):
        client = TestClient(backend_main.app)
        headers = {"Authorization": f"Bearer {backend_main.STARTUP_SESSION_TOKEN}"}
        with patch.object(retrieval, "embed_texts", side_effect=_fake_embed_texts):
            resp = client.post(
                "/retrieval/search",
                json={"query": "Fix calculate_discount", "workspace_path": self.ws, "top_k": 5},
                headers=headers,
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("selected_files", data)
        self.assertIn("selected_functions", data)
        self.assertIn("budget_info", data)
        self.assertEqual(data["budget_info"]["num_ctx"], 8192)
        self.assertTrue(any(f["path"] == "billing.py" and len(f["reasons"]) > 0 for f in data["selected_files"]))


if __name__ == "__main__":
    unittest.main()
