# backend/test_stage_a.py
"""Stage A tests: Tree-sitter dependency graph, saved embeddings index, and hybrid retrieval."""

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

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND_DIR)

import retrieval
from dep_graph import build_dependency_graph
from retrieval import hybrid_retrieve, index_project_for_retrieval
from store import get_saved_embeddings, init_db


async def _fake_embed_texts(texts, model="nomic-embed-text"):
    """Deterministic local 64-dim hashed token embedding for offline unit tests (no Ollama needed)."""
    dims = 64
    vectors = []
    for text in texts:
        vec = [0.0] * dims
        for tok in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", (text or "").lower()):
            for part in [tok] + [p for p in re.split(r"[_]", tok) if p]:
                idx = int(hashlib.md5(part.encode("utf-8")).hexdigest(), 16) % dims
                vec[idx] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        vectors.append([v / norm for v in vec])
    return vectors


def _run_with_timeout(coro, timeout: float = 10.0):
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))


def _create_sample_project(root: str) -> None:
    os.makedirs(os.path.join(root, "pricing"), exist_ok=True)
    os.makedirs(os.path.join(root, "services"), exist_ok=True)
    os.makedirs(os.path.join(root, "tests"), exist_ok=True)

    files = {
        "pricing/__init__.py": "",
        "pricing/tax.py": (
            "class TaxCalculator:\n"
            "    def __init__(self, rate: float = 0.18):\n"
            "        self.rate = rate\n\n"
            "    def compute_tax(self, amount: float) -> float:\n"
            "        return round(amount * self.rate, 2)\n"
        ),
        "pricing/discount.py": (
            "def apply_discount(amount: float, pct: float) -> float:\n"
            "    return round(amount * (1.0 - pct / 100.0), 2)\n"
        ),
        "services/__init__.py": "",
        "services/invoice.py": (
            "from pricing.tax import TaxCalculator\n"
            "from pricing.discount import apply_discount\n\n"
            "def build_invoice(subtotal: float, discount_pct: float = 0.0) -> dict:\n"
            "    discounted = apply_discount(subtotal, discount_pct)\n"
            "    calc = TaxCalculator()\n"
            "    tax = calc.compute_tax(discounted)\n"
            "    return {'subtotal': discounted, 'tax': tax, 'total': round(discounted + tax, 2)}\n"
        ),
        "app.py": (
            "from services.invoice import build_invoice\n\n"
            "def run_checkout() -> dict:\n"
            "    return build_invoice(100.0, 10.0)\n"
        ),
        "tests/test_invoice.py": (
            "from services.invoice import build_invoice\n\n"
            "def test_build_invoice():\n"
            "    res = build_invoice(100.0, 10.0)\n"
            "    assert res['total'] == 106.2\n"
        ),
    }
    for rel, content in files.items():
        with open(os.path.join(root, rel), "w", encoding="utf-8") as fh:
            fh.write(content)


class StageATests(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="stage_a_ws_")
        self.db_path = os.path.join(self.ws, "stage_a.db")
        init_db(self.db_path)
        _create_sample_project(self.ws)
        self._embed_patcher = patch.object(retrieval, "embed_texts", side_effect=_fake_embed_texts)
        self._embed_patcher.start()

    def tearDown(self):
        self._embed_patcher.stop()
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_tree_sitter_dependency_graph_extracts_symbols_imports_calls(self):
        """Tree-sitter graph extracts classes, functions, imports, calls, and reverse impact."""
        g = build_dependency_graph(self.ws)

        tax_node = g.files["pricing/tax.py"]
        self.assertIn("TaxCalculator", [c.qualname for c in tax_node.classes])
        self.assertIn("TaxCalculator.compute_tax", [f.qualname for f in tax_node.functions])

        self.assertEqual(g.file_edges["services/invoice.py"], {"pricing/tax.py", "pricing/discount.py"})
        self.assertIn("services/invoice.py", g.file_edges["app.py"])
        self.assertIn("services/invoice.py", g.reverse_file_edges["pricing/tax.py"])

        affected = g.affected_files(["pricing/tax.py"], max_hops=2)
        self.assertIn("services/invoice.py", affected)
        self.assertIn("app.py", affected)
        self.assertIn("tests/test_invoice.py", affected)

        callees = {(e["caller_file"], e["target_file"]) for e in g.call_edges}
        self.assertIn(("services/invoice.py", "pricing/discount.py"), callees)
        self.assertIn(("app.py", "services/invoice.py"), callees)

    def test_saved_embeddings_index_and_mocked_ollama_hybrid_retrieval(self):
        """Hybrid retrieval uses keyword + saved embeddings + graph traversal (with mocked Ollama and timeout)."""
        res = _run_with_timeout(
            hybrid_retrieve(
                self.ws,
                "Fix tax rounding inside TaxCalculator compute_tax",
                db_path=self.db_path,
                top_k=5,
                use_graph=True,
                use_embeddings=True,
            ),
            timeout=10.0,
        )
        print(
            f"\n[Stage A Mocked Ollama] embed_used={res['embed_used']} "
            f"elapsed={res['elapsed_seconds']}s "
            f"related={[r['path'] for r in res['related_files']]} "
            f"affected={res['affected_files']}"
        )

        self.assertTrue(res["embed_used"], "Expected mocked embeddings to succeed")
        related_paths = [r["path"] for r in res["related_files"]]
        self.assertIn("pricing/tax.py", related_paths)
        self.assertIn("services/invoice.py", related_paths)
        self.assertIn("services/invoice.py", res["affected_files"])

        saved = get_saved_embeddings(self.ws, db_path=self.db_path)
        self.assertGreater(len(saved), 0)

        # Second index pass must reuse saved embeddings without re-embedding unchanged files
        stats2 = _run_with_timeout(index_project_for_retrieval(self.ws, db_path=self.db_path, use_embeddings=True), timeout=10.0)
        self.assertEqual(stats2["embedded_files"], 0)
        self.assertGreaterEqual(stats2["skipped_cached"], 5)

        # Graph ablation check
        no_graph = _run_with_timeout(
            hybrid_retrieve(
                self.ws,
                "Fix tax rounding inside TaxCalculator compute_tax",
                db_path=self.db_path,
                top_k=5,
                use_graph=False,
                use_embeddings=True,
            ),
            timeout=10.0,
        )
        self.assertEqual(no_graph["affected_files"], [])

    def test_20_plus_files_precision_recall_and_prune_deleted_renamed(self):
        """Evaluate precision/recall on a 22-file project (mostly unrelated) and verify deleted/renamed pruning."""
        big_ws = tempfile.mkdtemp(prefix="stage_a_20_")
        big_db = os.path.join(big_ws, "big.db")
        init_db(big_db)
        try:
            # 4 relevant auth/session files with known imports/calls
            os.makedirs(os.path.join(big_ws, "auth"), exist_ok=True)
            os.makedirs(os.path.join(big_ws, "unrelated"), exist_ok=True)
            relevant_files = {
                "auth/tokens.py": "def sign_token(uid: str) -> str:\n    return f'tok_{uid}'\n",
                "auth/session.py": "from auth.tokens import sign_token\ndef create_user_session(uid: str) -> str:\n    return sign_token(uid)\n",
                "auth/middleware.py": "from auth.session import create_user_session\ndef handle_login(uid: str) -> str:\n    return create_user_session(uid)\n",
                "auth/audit.py": "from auth.tokens import sign_token\ndef log_token(uid: str) -> str:\n    return sign_token(uid)\n",
            }
            for rel, content in relevant_files.items():
                with open(os.path.join(big_ws, rel), "w", encoding="utf-8") as fh:
                    fh.write(content)

            # 18 unrelated modules
            for i in range(18):
                with open(os.path.join(big_ws, "unrelated", f"mod_{i:02d}.py"), "w", encoding="utf-8") as fh:
                    fh.write(f"def compute_metric_{i}(x: int) -> int:\n    return x * {i + 2}\n")

            query = "Fix token signing in sign_token and check dependent login session handlers"
            truth = set(relevant_files.keys())

            with_graph = _run_with_timeout(
                hybrid_retrieve(big_ws, query, db_path=big_db, top_k=5, use_graph=True, use_embeddings=True),
                timeout=10.0,
            )
            without_graph = _run_with_timeout(
                hybrid_retrieve(big_ws, query, db_path=big_db, top_k=5, use_graph=False, use_embeddings=True),
                timeout=10.0,
            )

            ret_g = {r["path"] for r in with_graph["related_files"]}
            ret_ng = {r["path"] for r in without_graph["related_files"]}
            p_g = len(ret_g & truth) / len(ret_g) if ret_g else 0.0
            r_g = len(ret_g & truth) / len(truth)
            p_ng = len(ret_ng & truth) / len(ret_ng) if ret_ng else 0.0
            r_ng = len(ret_ng & truth) / len(truth)
            print(
                f"\n[22-file Retrieval] with_graph: P={p_g:.2f} R={r_g:.2f} files={sorted(ret_g)} | "
                f"without_graph: P={p_ng:.2f} R={r_ng:.2f} files={sorted(ret_ng)}"
            )
            self.assertGreaterEqual(r_g, r_ng)
            self.assertIn("auth/tokens.py", ret_g)

            # Delete one file and rename another, then re-index and verify stale entries are pruned
            os.remove(os.path.join(big_ws, "unrelated", "mod_00.py"))
            os.rename(
                os.path.join(big_ws, "unrelated", "mod_01.py"),
                os.path.join(big_ws, "unrelated", "mod_01_renamed.py"),
            )
            _run_with_timeout(index_project_for_retrieval(big_ws, db_path=big_db, use_embeddings=True), timeout=10.0)
            saved_paths = {row["file_path"] for row in get_saved_embeddings(big_ws, db_path=big_db)}
            self.assertNotIn("unrelated/mod_00.py", saved_paths)
            self.assertNotIn("unrelated/mod_01.py", saved_paths)
            self.assertIn("unrelated/mod_01_renamed.py", saved_paths)
        finally:
            shutil.rmtree(big_ws, ignore_errors=True)

    def test_graph_only_retrieval_through_imports_and_calls(self):
        """Needed file has zero keyword overlap with query and is found only via imports/calls."""
        g_ws = tempfile.mkdtemp(prefix="stage_a_graph_only_")
        g_db = os.path.join(g_ws, "g.db")
        init_db(g_db)
        try:
            os.makedirs(os.path.join(g_ws, "ledger"), exist_ok=True)
            os.makedirs(os.path.join(g_ws, "extra"), exist_ok=True)
            with open(os.path.join(g_ws, "ledger", "__init__.py"), "w", encoding="utf-8") as fh:
                fh.write("")
            # Target file has NO words matching 'checkout' or 'process_payment'
            with open(os.path.join(g_ws, "ledger", "surcharge.py"), "w", encoding="utf-8") as fh:
                fh.write("def apply_tier(x: float) -> float:\n    return round(x * 0.05, 2)\n")
            with open(os.path.join(g_ws, "checkout.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    "from ledger.surcharge import apply_tier\n\n"
                    "def process_payment(total: float) -> float:\n"
                    "    return total + apply_tier(total)\n"
                )
            for i in range(12):
                with open(os.path.join(g_ws, "extra", f"payment_helper_{i}.py"), "w", encoding="utf-8") as fh:
                    fh.write(f"def payment_helper_{i}(amount: float) -> float:\n    return amount + {i}\n")

            query = "Fix bug in process_payment inside checkout"
            with_g = _run_with_timeout(
                hybrid_retrieve(g_ws, query, db_path=g_db, top_k=3, use_graph=True, use_embeddings=True),
                timeout=10.0,
            )
            without_g = _run_with_timeout(
                hybrid_retrieve(g_ws, query, db_path=g_db, top_k=3, use_graph=False, use_embeddings=True),
                timeout=10.0,
            )
            files_g = [r["path"] for r in with_g["related_files"]]
            files_ng = [r["path"] for r in without_g["related_files"]]
            print(f"\n[Graph-Only Retrieval] with_graph={files_g} | without_graph={files_ng}")
            self.assertIn("checkout.py", files_g)
            self.assertIn("ledger/surcharge.py", files_g)
            self.assertNotIn("ledger/surcharge.py", files_ng)
        finally:
            shutil.rmtree(g_ws, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
