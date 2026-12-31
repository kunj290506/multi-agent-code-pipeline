# backend/langgraph_pipeline.py
"""LangGraph change flow: search -> plan -> edit -> check -> retry once -> show diff -> wait for approval -> save -> update map."""

import json
import logging
import os
from typing import Any, Dict, List, Literal, Optional, TypedDict
import uuid

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from llm import DEFAULT_MODEL, NUM_CTX, generate_single
from pipeline import EditorOutput, PlannerOutput, parse_editor_blocks, parse_strict_json
from prompts import SYSTEM_PROMPT
from retrieval import hybrid_retrieve, index_project_for_retrieval, select_functions_within_budget
from safety import is_sensitive_write_path, resolve_safe_path, wrap_untrusted_data
from staging import (
    check_test_preservation,
    commit_staged_changes,
    compute_staged_diffs,
    create_staged_copy,
    discard_staged_changes,
)
from store import DB_FILE
from tools import tool_edit_file, tool_run_command, tool_write_file
from validator import validate_workspace_file

logger = logging.getLogger("backend.langgraph_pipeline")


class ChangeFlowState(TypedDict, total=False):
    workspace_root: str
    user_prompt: str
    model: str
    db_path: str
    num_ctx: int
    # Search
    related_files: List[Dict[str, Any]]
    affected_files: List[str]
    selected_files: List[Dict[str, Any]]
    selected_functions: List[Dict[str, Any]]
    budget_info: Dict[str, Any]
    # Plan
    plan: Dict[str, Any]
    # Edit / Check / Retry
    staged_dir: str
    attempts: int
    max_attempts: int
    changed_files: List[str]
    last_error: str
    check_passed: bool
    tests_status: str  # "passed" | "failed" | "no_tests"
    check_report: str
    # Diff & Approval
    diffs: List[Dict[str, Any]]
    approval_decision: str  # "approve" | "reject"
    # Final
    status: str  # "awaiting_approval" | "saved" | "rejected" | "failed"
    committed_files: List[str]
    map_update_stats: Dict[str, Any]
    error: str


def _has_python_tests(root_dir: str) -> bool:
    for r, dirs, files in os.walk(root_dir):
        dirs[:] = [d for d in dirs if d not in {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}]
        for f in files:
            low = f.lower()
            if low.endswith(".py") and (low.startswith("test_") or low.endswith("_test.py")):
                return True
    return False


async def node_search(state: ChangeFlowState) -> Dict[str, Any]:
    ws = state["workspace_root"]
    query = state["user_prompt"]
    db_path = state.get("db_path", DB_FILE)
    num_ctx = state.get("num_ctx", NUM_CTX)

    ret = await hybrid_retrieve(
        ws,
        query,
        db_path=db_path,
        top_k=6,
        use_graph=True,
        use_embeddings=True,
    )
    packed = select_functions_within_budget(
        workspace_root=ws,
        query=query,
        related_files=ret.get("related_files", []),
        num_ctx=num_ctx,
        db_path=db_path,
    )
    return {
        "related_files": ret.get("related_files", []),
        "affected_files": ret.get("affected_files", []),
        "selected_files": packed["selected_files"],
        "selected_functions": packed["selected_functions"],
        "budget_info": packed["budget_info"],
    }


async def node_plan(state: ChangeFlowState) -> Dict[str, Any]:
    model = state.get("model") or DEFAULT_MODEL
    ctx_parts = []
    for fn in state.get("selected_functions", []):
        src = f"{fn['path']} :: {fn['qualname']} (L{fn['start_line']}-L{fn['end_line']})"
        ctx_parts.append(wrap_untrusted_data(fn.get("code", ""), data_type="retrieved_function", source=src))

    prompt = (
        f"User request: {state['user_prompt']}\n\n"
        f"Retrieved functions:\n" + ("\n\n".join(ctx_parts) or "(no files retrieved)") + "\n\n"
        "Return ONLY valid JSON matching:\n"
        '{"steps": ["step 1"], "target_files": ["path.py"], "affected_files": ["caller.py"], "notes": "brief"}'
    )
    raw = await generate_single(
        model,
        prompt,
        system=f"{SYSTEM_PROMPT}\nYou are the Planner. Output strict JSON only.",
        json_mode=True,
    )
    if not raw:
        return {"status": "failed", "error": "Planner call returned empty response."}

    parsed, err = parse_strict_json(raw, PlannerOutput)
    if not parsed:
        return {"status": "failed", "error": f"Planner output invalid: {err}"}

    merged_affected = list(dict.fromkeys((state.get("affected_files") or []) + parsed.affected_files))
    return {
        "plan": parsed.model_dump(),
        "affected_files": merged_affected,
    }


async def node_edit(state: ChangeFlowState) -> Dict[str, Any]:
    if state.get("status") == "failed":
        return {}

    ws = state["workspace_root"]
    model = state.get("model") or DEFAULT_MODEL
    staged_dir = state.get("staged_dir") or create_staged_copy(ws)
    attempts = state.get("attempts", 0) + 1
    last_error = state.get("last_error", "")

    plan = state.get("plan", {})
    ctx_parts = []
    for fn in state.get("selected_functions", []):
        src = f"{fn['path']} :: {fn['qualname']} (L{fn['start_line']}-L{fn['end_line']})"
        ctx_parts.append(wrap_untrusted_data(fn.get("code", ""), data_type="retrieved_function", source=src))

    retry_hint = f"\n\nPrevious check failed with:\n{last_error}\nFix this in your targeted edit." if last_error else ""
    prompt = (
        f"User request: {state['user_prompt']}\n"
        f"Plan: {json.dumps(plan)}\n\n"
        f"Retrieved code:\n" + "\n\n".join(ctx_parts) + retry_hint + "\n\n"
        "Output ONLY targeted SEARCH/REPLACE blocks for existing files:\n"
        "FILE: <relative/path.py>\n"
        "ACTION: EDIT\n"
        "<<<<<<< SEARCH\n"
        "<exact existing lines>\n"
        "=======\n"
        "<replacement lines>\n"
        ">>>>>>> REPLACE\n"
    )
    raw = await generate_single(
        model,
        prompt,
        system=f"{SYSTEM_PROMPT}\nYou are the Editor. Use ACTION: EDIT with exact SEARCH/REPLACE blocks for existing files. Never rewrite whole existing files.",
    )
    if not raw:
        return {"staged_dir": staged_dir, "attempts": attempts, "check_passed": False, "last_error": "Editor call returned empty response."}

    parsed, err = parse_editor_blocks(raw)
    if not parsed:
        return {"staged_dir": staged_dir, "attempts": attempts, "check_passed": False, "last_error": f"Editor parse error: {err}"}

    changed: List[str] = []
    for op in parsed.edits:
        if is_sensitive_write_path(op.path):
            return {"staged_dir": staged_dir, "attempts": attempts, "check_passed": False, "last_error": f"Blocked sensitive path: {op.path}"}
        is_safe, abs_p, safe_err = resolve_safe_path(staged_dir, op.path)
        if not is_safe:
            return {"staged_dir": staged_dir, "attempts": attempts, "check_passed": False, "last_error": safe_err}

        exists_already = os.path.isfile(abs_p)
        before_text = ""
        if exists_already:
            with open(abs_p, "r", encoding="utf-8", errors="replace") as fh:
                before_text = fh.read()

        if op.action == "write":
            if exists_already:
                return {
                    "staged_dir": staged_dir,
                    "attempts": attempts,
                    "check_passed": False,
                    "last_error": f"Full-file rewrite blocked for existing file '{op.path}'. Use ACTION: EDIT with SEARCH/REPLACE.",
                }
            ok_w, msg_w, _ = tool_write_file(staged_dir, op.path, op.content or "")
            if not ok_w:
                return {"staged_dir": staged_dir, "attempts": attempts, "check_passed": False, "last_error": msg_w}
        elif op.action == "edit":
            ok_e, msg_e, _ = tool_edit_file(staged_dir, op.path, op.old_text or "", op.new_text or "")
            if not ok_e:
                return {"staged_dir": staged_dir, "attempts": attempts, "check_passed": False, "last_error": msg_e}
        elif op.action == "delete":
            return {"staged_dir": staged_dir, "attempts": attempts, "check_passed": False, "last_error": f"Deleting '{op.path}' is not allowed in small-change mode."}

        after_text = ""
        if os.path.isfile(abs_p):
            with open(abs_p, "r", encoding="utf-8", errors="replace") as fh:
                after_text = fh.read()
        ok_pres, pres_err = check_test_preservation(op.path, before_text, after_text, is_delete=False)
        if not ok_pres:
            return {"staged_dir": staged_dir, "attempts": attempts, "check_passed": False, "last_error": pres_err}

        if op.path not in changed:
            changed.append(op.path)

    return {
        "staged_dir": staged_dir,
        "attempts": attempts,
        "changed_files": changed,
        "last_error": "",
    }


async def node_check(state: ChangeFlowState) -> Dict[str, Any]:
    if state.get("status") == "failed":
        return {"check_passed": False}
    if state.get("last_error"):
        return {"check_passed": False, "tests_status": "failed", "check_report": state["last_error"]}

    staged_dir = state.get("staged_dir", "")
    changed = state.get("changed_files", [])
    if not staged_dir or not os.path.isdir(staged_dir):
        return {"check_passed": False, "tests_status": "failed", "last_error": "Missing staged copy.", "check_report": "Missing staged copy."}

    # 1. Syntax / static checks on all changed files
    for rel_p in changed:
        abs_p = os.path.join(staged_dir, rel_p)
        if os.path.isfile(abs_p):
            val = validate_workspace_file(abs_p, staged_dir)
            if not val["valid"]:
                err_msg = "; ".join(val["errors"])
                return {
                    "check_passed": False,
                    "tests_status": "failed",
                    "last_error": f"Syntax/validation error in {rel_p}: {err_msg}",
                    "check_report": f"Syntax error in {rel_p}: {err_msg}",
                }

    # 2. Run pytest on temporary staged copy if tests exist; otherwise explicitly say no tests exist
    if not _has_python_tests(staged_dir):
        return {
            "check_passed": True,
            "tests_status": "no_tests",
            "last_error": "",
            "check_report": "No tests found in project; syntax checks passed, tests not run.",
        }

    ok_t, out_t, extra_t = await tool_run_command(staged_dir, "pytest -q", timeout_seconds=60)
    raw_out = extra_t.get("output", out_t)
    if not ok_t:
        return {
            "check_passed": False,
            "tests_status": "failed",
            "last_error": f"pytest failed:\n{raw_out}",
            "check_report": f"pytest failed:\n{raw_out}",
        }

    return {
        "check_passed": True,
        "tests_status": "passed",
        "last_error": "",
        "check_report": f"Syntax checks and pytest passed:\n{raw_out}",
    }


def route_after_check(state: ChangeFlowState) -> Literal["show_diff", "edit", "fail_discard"]:
    if state.get("status") == "failed":
        return "fail_discard"
    if state.get("check_passed"):
        return "show_diff"
    if state.get("attempts", 0) < state.get("max_attempts", 2):
        return "edit"
    return "fail_discard"


async def node_fail_discard(state: ChangeFlowState) -> Dict[str, Any]:
    staged_dir = state.get("staged_dir", "")
    if staged_dir:
        discard_staged_changes(staged_dir)
    return {
        "status": "failed",
        "staged_dir": "",
        "error": state.get("error") or state.get("last_error") or "Checks failed after retry.",
    }


async def node_show_diff(state: ChangeFlowState) -> Dict[str, Any]:
    diffs = compute_staged_diffs(state["workspace_root"], state["staged_dir"])
    return {
        "diffs": diffs,
        "status": "awaiting_approval",
    }


async def node_wait_for_approval(state: ChangeFlowState) -> Dict[str, Any]:
    decision = interrupt({
        "diffs": state.get("diffs", []),
        "affected_files": state.get("affected_files", []),
        "tests_status": state.get("tests_status", "no_tests"),
        "check_report": state.get("check_report", ""),
    })
    action = str((decision or {}).get("action", "reject")).lower()
    return {"approval_decision": "approve" if action == "approve" else "reject"}


def route_after_approval(state: ChangeFlowState) -> Literal["save", "reject_discard"]:
    return "save" if state.get("approval_decision") == "approve" else "reject_discard"


async def node_save_and_update_map(state: ChangeFlowState) -> Dict[str, Any]:
    ws = state["workspace_root"]
    staged_dir = state["staged_dir"]
    db_path = state.get("db_path", DB_FILE)
    diffs = state.get("diffs", [])

    committed = commit_staged_changes(staged_dir, ws, diffs, db_path=db_path)
    discard_staged_changes(staged_dir)
    map_stats = await index_project_for_retrieval(ws, db_path=db_path, use_embeddings=True)
    return {
        "status": "saved",
        "staged_dir": "",
        "committed_files": committed,
        "map_update_stats": map_stats,
    }


async def node_reject_discard(state: ChangeFlowState) -> Dict[str, Any]:
    staged_dir = state.get("staged_dir", "")
    if staged_dir:
        discard_staged_changes(staged_dir)
    return {
        "status": "rejected",
        "staged_dir": "",
        "committed_files": [],
    }


def build_change_graph(checkpointer: Optional[Any] = None):
    builder = StateGraph(ChangeFlowState)
    builder.add_node("search", node_search)
    builder.add_node("plan", node_plan)
    builder.add_node("edit", node_edit)
    builder.add_node("check", node_check)
    builder.add_node("fail_discard", node_fail_discard)
    builder.add_node("show_diff", node_show_diff)
    builder.add_node("wait_for_approval", node_wait_for_approval)
    builder.add_node("save", node_save_and_update_map)
    builder.add_node("reject_discard", node_reject_discard)

    builder.add_edge(START, "search")
    builder.add_edge("search", "plan")
    builder.add_edge("plan", "edit")
    builder.add_edge("edit", "check")
    builder.add_conditional_edges("check", route_after_check, {
        "show_diff": "show_diff",
        "edit": "edit",
        "fail_discard": "fail_discard",
    })
    builder.add_edge("fail_discard", END)
    builder.add_edge("show_diff", "wait_for_approval")
    builder.add_conditional_edges("wait_for_approval", route_after_approval, {
        "save": "save",
        "reject_discard": "reject_discard",
    })
    builder.add_edge("save", END)
    builder.add_edge("reject_discard", END)

    return builder.compile(checkpointer=checkpointer or MemorySaver())


async def start_langgraph_change(
    workspace_root: str,
    user_prompt: str,
    model: str = DEFAULT_MODEL,
    db_path: str = DB_FILE,
    num_ctx: int = NUM_CTX,
    graph: Optional[Any] = None,
    thread_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Run search -> plan -> edit -> check (retry once) -> show_diff and pause at wait_for_approval."""
    compiled = graph or build_change_graph()
    tid = thread_id or str(uuid.uuid4())
    config = {"configurable": {"thread_id": tid}}
    initial: ChangeFlowState = {
        "workspace_root": os.path.realpath(workspace_root),
        "user_prompt": user_prompt,
        "model": model,
        "db_path": db_path,
        "num_ctx": num_ctx,
        "attempts": 0,
        "max_attempts": 2,
    }
    result = await compiled.ainvoke(initial, config=config)
    result["thread_id"] = tid
    return result


async def resume_langgraph_change(
    compiled_graph: Any,
    thread_id: str,
    action: Literal["approve", "reject"],
) -> Dict[str, Any]:
    """Resume a paused LangGraph change flow with approve or reject."""
    config = {"configurable": {"thread_id": thread_id}}
    return await compiled_graph.ainvoke(Command(resume={"action": action}), config=config)
