# backend/eval_phase2_retrieval.py
"""Phase 2 evaluation: 20 real-code requests on a copy of Starlette comparing keyword-only vs combined retrieval."""

import asyncio
import csv
import json
import os
import shutil
import sys
import tempfile
import time

import starlette

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(BACKEND_DIR)
sys.path.insert(0, BACKEND_DIR)

from retrieval import hybrid_retrieve, index_project_for_retrieval
from store import init_db

# 20 test requests written from inspecting Starlette source files, with expected files listed BEFORE searching.
TEST_REQUESTS = [
    {"id": 1, "query": "Fix CORS preflight headers and allow_origins matching", "expected": ["middleware/cors.py"]},
    {"id": 2, "query": "Update SessionMiddleware cookie signing and max_age handling", "expected": ["middleware/sessions.py"]},
    {"id": 3, "query": "Adjust GZipMiddleware minimum_size compression threshold", "expected": ["middleware/gzip.py"]},
    {"id": 4, "query": "Fix TrustedHostMiddleware allowed_hosts wildcard check", "expected": ["middleware/trustedhost.py"]},
    {"id": 5, "query": "Handle HTTPSRedirectMiddleware port redirect URL", "expected": ["middleware/httpsredirect.py"]},
    {"id": 6, "query": "Fix WSGIMiddleware environ SCRIPT_NAME handling", "expected": ["middleware/wsgi.py"]},
    {"id": 7, "query": "Update ServerErrorMiddleware debug traceback response", "expected": ["middleware/errors.py"]},
    {"id": 8, "query": "Fix ExceptionMiddleware handler lookup for HTTPException", "expected": ["middleware/exceptions.py", "exceptions.py"]},
    {"id": 9, "query": "Update AuthenticationMiddleware on_error callback", "expected": ["middleware/authentication.py", "authentication.py"]},
    {"id": 10, "query": "Fix FileResponse range request and stat_result headers", "expected": ["responses.py"]},
    {"id": 11, "query": "Update Request.json() and Request.body() caching", "expected": ["requests.py"]},
    {"id": 12, "query": "Fix WebSocket.accept and receive_json disconnect handling", "expected": ["websockets.py"]},
    {"id": 13, "query": "Update Router path matching and Mount route resolution", "expected": ["routing.py"]},
    {"id": 14, "query": "Fix StaticFiles lookup_path and 304 not modified check", "expected": ["staticfiles.py"]},
    {"id": 15, "query": "Update Jinja2Templates TemplateResponse context handling", "expected": ["templating.py"]},
    {"id": 16, "query": "Fix MultiPartParser file upload temp file handling", "expected": ["formparsers.py"]},
    {"id": 17, "query": "Update BackgroundTasks add_task execution order", "expected": ["background.py"]},
    {"id": 18, "query": "Fix URL.replace and Headers.mutablecopy in datastructures", "expected": ["datastructures.py"]},
    {"id": 19, "query": "Update TestClient lifespan and request cookie persistence", "expected": ["testclient.py"]},
    {"id": 20, "query": "Fix Starlette.add_middleware and exception_handler registration", "expected": ["applications.py"]},
]


def _prf(retrieved: list[str], expected: list[str]) -> tuple[float, float]:
    ret_set = set(retrieved)
    exp_set = set(expected)
    hits = len(ret_set & exp_set)
    precision = hits / len(ret_set) if ret_set else 0.0
    recall = hits / len(exp_set) if exp_set else 0.0
    return round(precision, 4), round(recall, 4)


async def run_eval() -> None:
    tmp = tempfile.mkdtemp(prefix="p2_eval_starlette_")
    proj_dir = os.path.join(tmp, "starlette")
    shutil.copytree(os.path.dirname(starlette.__file__), proj_dir)
    db_path = os.path.join(tmp, "eval.db")
    init_db(db_path)

    try:
        t_idx = time.perf_counter()
        idx_stats = await index_project_for_retrieval(proj_dir, db_path=db_path, use_embeddings=True)
        idx_time = round(time.perf_counter() - t_idx, 3)
        print(f"Indexed Starlette: {idx_stats} in {idx_time}s", flush=True)

        rows = []
        kw_p_list, kw_r_list, kw_t_list = [], [], []
        cb_p_list, cb_r_list, cb_t_list = [], [], []
        kw_failures, cb_failures = [], []

        for item in TEST_REQUESTS:
            qid = item["id"]
            query = item["query"]
            expected = item["expected"]

            res_kw = await hybrid_retrieve(
                proj_dir, query, db_path=db_path, top_k=5, use_graph=False, use_embeddings=False
            )
            kw_files = [r["path"] for r in res_kw["related_files"]]
            kw_p, kw_r = _prf(kw_files, expected)
            kw_t = res_kw["elapsed_seconds"]

            res_cb = await hybrid_retrieve(
                proj_dir, query, db_path=db_path, top_k=5, use_graph=True, use_embeddings=True
            )
            cb_files = [r["path"] for r in res_cb["related_files"]]
            cb_p, cb_r = _prf(cb_files, expected)
            cb_t = res_cb["elapsed_seconds"]

            kw_p_list.append(kw_p)
            kw_r_list.append(kw_r)
            kw_t_list.append(kw_t)
            cb_p_list.append(cb_p)
            cb_r_list.append(cb_r)
            cb_t_list.append(cb_t)

            if kw_r < 1.0:
                kw_failures.append({"id": qid, "query": query, "expected": expected, "got": kw_files, "recall": kw_r})
            if cb_r < 1.0:
                cb_failures.append({"id": qid, "query": query, "expected": expected, "got": cb_files, "recall": cb_r})

            rows.append({
                "id": qid,
                "query": query,
                "expected_files": ";".join(expected),
                "keyword_files": ";".join(kw_files),
                "keyword_precision": kw_p,
                "keyword_recall": kw_r,
                "keyword_time_s": kw_t,
                "combined_files": ";".join(cb_files),
                "combined_precision": cb_p,
                "combined_recall": cb_r,
                "combined_time_s": cb_t,
            })

        summary = {
            "project": "starlette (local copy)",
            "num_requests": len(TEST_REQUESTS),
            "index_time_s": idx_time,
            "index_stats": idx_stats,
            "keyword_only": {
                "mean_precision_at_5": round(sum(kw_p_list) / len(kw_p_list), 4),
                "mean_recall_at_5": round(sum(kw_r_list) / len(kw_r_list), 4),
                "mean_search_time_s": round(sum(kw_t_list) / len(kw_t_list), 4),
                "failures_recall_lt_1": len(kw_failures),
            },
            "combined_keyword_qdrant_graph": {
                "mean_precision_at_5": round(sum(cb_p_list) / len(cb_p_list), 4),
                "mean_recall_at_5": round(sum(cb_r_list) / len(cb_r_list), 4),
                "mean_search_time_s": round(sum(cb_t_list) / len(cb_t_list), 4),
                "failures_recall_lt_1": len(cb_failures),
            },
            "keyword_failures": kw_failures,
            "combined_failures": cb_failures,
            "requests": rows,
        }

        results_dir = os.path.join(ROOT_DIR, "results")
        os.makedirs(results_dir, exist_ok=True)
        json_out = os.path.join(results_dir, "phase2_retrieval_eval.json")
        csv_out = os.path.join(results_dir, "phase2_retrieval_eval.csv")

        with open(json_out, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=2)

        with open(csv_out, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

        print("\n=== PHASE 2 EVALUATION SUMMARY ===")
        print("Keyword-only:", summary["keyword_only"])
        print("Combined (keyword+Qdrant+graph):", summary["combined_keyword_qdrant_graph"])
        print("Saved:", json_out, "and", csv_out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_eval())
