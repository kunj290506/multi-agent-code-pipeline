# backend/eval_phase3_10changes.py
"""Run 10 real small code changes using LangGraph + qwen2.5:7b-instruct-q4_K_M and report every failure."""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(BACKEND_DIR)
sys.path.insert(0, BACKEND_DIR)

import langgraph_pipeline as lgp
from store import init_db

MODEL = "qwen2.5:7b-instruct-q4_K_M"

TASKS = [
    {
        "id": 1,
        "file": "math_ops.py",
        "code": "def add(a: int, b: int) -> int:\n    return a - b\n",
        "test": "from math_ops import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        "prompt": "Fix add() in math_ops.py so it returns the sum of a and b.",
    },
    {
        "id": 2,
        "file": "discount.py",
        "code": "def apply_discount(price: float, pct: float) -> float:\n    return round(price * (1.0 + pct / 100.0), 2)\n",
        "test": "from discount import apply_discount\ndef test_disc():\n    assert apply_discount(100.0, 10.0) == 90.0\n",
        "prompt": "Fix apply_discount() in discount.py so it subtracts the discount percentage instead of adding it.",
    },
    {
        "id": 3,
        "file": "strings.py",
        "code": "def slugify(text: str) -> str:\n    return text.strip().lower()\n",
        "test": "from strings import slugify\ndef test_slug():\n    assert slugify('Hello World') == 'hello-world'\n",
        "prompt": "Update slugify() in strings.py so spaces are replaced with hyphens '-'.",
    },
    {
        "id": 4,
        "file": "validator.py",
        "code": "def is_even(n: int) -> bool:\n    return n % 2 == 1\n",
        "test": "from validator import is_even\ndef test_even():\n    assert is_even(4) is True\n    assert is_even(3) is False\n",
        "prompt": "Fix is_even() in validator.py to return True for even integers.",
    },
    {
        "id": 5,
        "file": "clamp.py",
        "code": "def clamp(val: int, lo: int, hi: int) -> int:\n    return max(lo, val)\n",
        "test": "from clamp import clamp\ndef test_clamp():\n    assert clamp(15, 0, 10) == 10\n    assert clamp(-5, 0, 10) == 0\n",
        "prompt": "Fix clamp() in clamp.py so values above hi are capped at hi.",
    },
    {
        "id": 6,
        "file": "tax.py",
        "code": "def calc_tax(amount: float, rate: float = 0.1) -> float:\n    if amount < 0:\n        return amount * rate\n    return round(amount * rate, 2)\n",
        "test": "from tax import calc_tax\ndef test_tax():\n    assert calc_tax(-10.0) == 0.0\n    assert calc_tax(100.0, 0.2) == 20.0\n",
        "prompt": "Update calc_tax() in tax.py so negative amounts return 0.0.",
    },
    {
        "id": 7,
        "file": "paging.py",
        "code": "def get_offset(page: int, page_size: int) -> int:\n    return page * page_size\n",
        "test": "from paging import get_offset\ndef test_offset():\n    assert get_offset(1, 20) == 0\n    assert get_offset(2, 20) == 20\n",
        "prompt": "Fix get_offset() in paging.py for 1-indexed pages (page 1 should have offset 0).",
    },
    {
        "id": 8,
        "file": "greet.py",
        "code": "def greet(name: str) -> str:\n    return f'Hello, {name}'\n",
        "test": "from greet import greet\ndef test_greet():\n    assert greet('') == 'Hello, guest!'\n    assert greet('Ada') == 'Hello, Ada!'\n",
        "prompt": "Update greet() in greet.py to default empty name to 'guest' and end with '!'.",
    },
    {
        "id": 9,
        "file": "avg.py",
        "code": "def average(nums: list) -> float:\n    return sum(nums) / len(nums)\n",
        "test": "from avg import average\ndef test_avg():\n    assert average([]) == 0.0\n    assert average([2, 4]) == 3.0\n",
        "prompt": "Fix average() in avg.py so an empty list returns 0.0 instead of raising ZeroDivisionError.",
    },
    {
        "id": 10,
        "file": "temp_conv.py",
        "code": "def c_to_f(c: float) -> float:\n    return c * 9 / 5\n",
        "test": "from temp_conv import c_to_f\ndef test_cf():\n    assert c_to_f(0.0) == 32.0\n    assert c_to_f(100.0) == 212.0\n",
        "prompt": "Fix c_to_f() in temp_conv.py to add 32.0 to convert Celsius to Fahrenheit.",
    },
]


async def run_all():
    results = []
    passed = 0
    for task in TASKS:
        ws = tempfile.mkdtemp(prefix=f"p3_10_{task['id']}_")
        db_path = os.path.join(ws, "p3.db")
        init_db(db_path)
        with open(os.path.join(ws, task["file"]), "w", encoding="utf-8") as fh:
            fh.write(task["code"])
        with open(os.path.join(ws, f"test_{task['file']}"), "w", encoding="utf-8") as fh:
            fh.write(task["test"])

        t0 = time.perf_counter()
        try:
            graph = lgp.build_change_graph()
            paused = await lgp.start_langgraph_change(
                ws,
                task["prompt"],
                model=MODEL,
                db_path=db_path,
                graph=graph,
            )
            ok = paused.get("status") == "awaiting_approval" and paused.get("tests_status") == "passed"
            if ok:
                resumed = await lgp.resume_langgraph_change(graph, paused["thread_id"], "approve")
                ok = resumed.get("status") == "saved"
            elapsed = round(time.perf_counter() - t0, 2)
            if ok:
                passed += 1
            results.append({
                "id": task["id"],
                "file": task["file"],
                "prompt": task["prompt"],
                "passed": ok,
                "status": paused.get("status"),
                "tests_status": paused.get("tests_status"),
                "attempts": paused.get("attempts"),
                "error": paused.get("error") or paused.get("last_error", ""),
                "elapsed_s": elapsed,
            })
            print(f"[Task {task['id']}/10] passed={ok} status={paused.get('status')} attempts={paused.get('attempts')} time={elapsed}s", flush=True)
        except Exception as exc:
            elapsed = round(time.perf_counter() - t0, 2)
            results.append({
                "id": task["id"],
                "file": task["file"],
                "prompt": task["prompt"],
                "passed": False,
                "status": "exception",
                "error": repr(exc),
                "elapsed_s": elapsed,
            })
            print(f"[Task {task['id']}/10] EXCEPTION: {exc!r}", flush=True)
        finally:
            shutil.rmtree(ws, ignore_errors=True)

    out = {
        "model": MODEL,
        "total": len(TASKS),
        "passed": passed,
        "failed": len(TASKS) - passed,
        "failures": [r for r in results if not r["passed"]],
        "results": results,
    }
    os.makedirs(os.path.join(ROOT_DIR, "results"), exist_ok=True)
    out_path = os.path.join(ROOT_DIR, "results", "phase3_10changes.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2)
    print(f"\nSUMMARY: {passed}/{len(TASKS)} passed. Saved to {out_path}", flush=True)


if __name__ == "__main__":
    asyncio.run(run_all())
