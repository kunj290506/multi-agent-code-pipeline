# backend/pipeline.py
"""Dependency-aware 4-agent code change pipeline: Planner, Editor, Tester, Reviewer."""

import json
import logging
import os
import re
import time
from typing import Any, Callable, Coroutine, Dict, List, Literal, Optional, Tuple, Type, TypeVar

from pydantic import BaseModel, Field, ValidationError

from llm import DEFAULT_MODEL, NUM_CTX, generate_single, strip_thinking_tags
from retrieval import hybrid_retrieve
from safety import is_sensitive_write_path, resolve_safe_path, wrap_untrusted_data
from staging import (
    IGNORED_DIRS,
    IGNORED_EXTS,
    check_test_preservation,
    compute_staged_diffs,
    create_staged_copy,
)
from store import DB_FILE
from tools import tool_delete_file, tool_edit_file, tool_run_command, tool_write_file
from validator import validate_workspace_file

logger = logging.getLogger("backend.pipeline")

T = TypeVar("T", bound=BaseModel)


# ---------------------------------------------------------------------------
# Strict Agent Output Schemas
# ---------------------------------------------------------------------------

class PlannerOutput(BaseModel):
    steps: List[str] = Field(min_length=1)
    target_files: List[str] = Field(default_factory=list)
    affected_files: List[str] = Field(default_factory=list)
    notes: str = ""


class EditOp(BaseModel):
    path: str = Field(min_length=1)
    action: Literal["write", "edit", "delete"]
    content: Optional[str] = None
    old_text: Optional[str] = None
    new_text: Optional[str] = None


class EditorOutput(BaseModel):
    edits: List[EditOp] = Field(min_length=1)
    summary: str = ""


class ReviewerOutput(BaseModel):
    approved: bool
    issues: List[str] = Field(default_factory=list)
    summary: str = ""


def parse_strict_json(raw_text: str, schema: Type[T]) -> Tuple[Optional[T], str]:
    """Extract JSON from LLM response and validate strictly against a Pydantic schema."""
    cleaned = strip_thinking_tags(raw_text or "")
    if not cleaned:
        return None, "Empty model output."

    candidates: List[str] = [cleaned]
    for m in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE):
        candidates.append(m.group(1).strip())

    # Also try substring from first '{' to last '}'
    first = cleaned.find("{")
    last = cleaned.rfind("}")
    if first != -1 and last > first:
        candidates.append(cleaned[first:last + 1])

    last_err = "No valid JSON object found."
    for cand in candidates:
        try:
            data = json.loads(cand)
            if isinstance(data, dict):
                return schema.model_validate(data), ""
        except (json.JSONDecodeError, ValidationError) as exc:
            last_err = str(exc)

    return None, last_err


PLACEHOLDER_FILENAMES = {"file.py", "path1.py", "example.py", "target.py", "your_file.py", "module.py"}


def parse_editor_blocks(raw_text: str) -> Tuple[Optional[EditorOutput], str]:
    """
    Parse editor output formatted as:
      FILE: <relative/path>
      ACTION: WRITE | EDIT | DELETE
    followed by either a fenced code block (WRITE) or SEARCH/REPLACE blocks (EDIT).
    """
    cleaned = strip_thinking_tags(raw_text or "")
    if not cleaned:
        return None, "Empty editor output."

    lines = cleaned.splitlines()
    file_header_re = re.compile(r"^\s*FILE:\s*(.+?)\s*$", re.IGNORECASE)
    action_header_re = re.compile(r"^\s*ACTION:\s*(WRITE|EDIT|DELETE)\s*$", re.IGNORECASE)

    sections: List[Tuple[str, List[str]]] = []
    current_path: Optional[str] = None
    current_lines: List[str] = []

    for line in lines:
        m_file = file_header_re.match(line)
        if m_file:
            if current_path is not None:
                sections.append((current_path, current_lines))
            raw_p = m_file.group(1).strip().strip("`\"'<>")
            current_path = raw_p.replace("\\", "/").lstrip("/")
            current_lines = []
        elif current_path is not None:
            current_lines.append(line)

    if current_path is not None:
        sections.append((current_path, current_lines))

    if not sections:
        return None, "No 'FILE: <relative/path>' sections found in editor output."

    edits: List[EditOp] = []
    sr_re = re.compile(
        r"<<<<<<<\s*SEARCH\r?\n([\s\S]*?)\r?\n=======\r?\n([\s\S]*?)\r?\n>>>>>>>\s*REPLACE"
    )

    for rel_path, sec_lines in sections:
        if not rel_path:
            return None, "Empty path after FILE: header."

        action: Optional[str] = None
        body_start = 0
        for idx, ln in enumerate(sec_lines):
            m_act = action_header_re.match(ln)
            if m_act:
                action = m_act.group(1).upper()
                body_start = idx + 1
                break

        if not action:
            return None, f"Missing 'ACTION: WRITE | EDIT | DELETE' for file '{rel_path}'."

        body = "\n".join(sec_lines[body_start:])

        if action == "DELETE":
            edits.append(EditOp(path=rel_path, action="delete"))
            continue

        if action == "WRITE":
            fence_open = re.search(r"(?m)^[ \t]*(`{3,})[^\n]*\n", body)
            if not fence_open:
                return None, f"ACTION: WRITE for '{rel_path}' requires a fenced code block (```...```)."
            fence_ticks = fence_open.group(1)
            after_open = body[fence_open.end():]
            fence_close = re.search(rf"(?m)^[ \t]*{re.escape(fence_ticks)}[ \t]*$", after_open)
            if not fence_close:
                return None, f"Unclosed fenced code block for '{rel_path}'."
            code_content = after_open[:fence_close.start()]
            if not code_content.endswith("\n"):
                code_content += "\n"
            edits.append(EditOp(path=rel_path, action="write", content=code_content))
            continue

        if action == "EDIT":
            matches = list(sr_re.finditer(body))
            if not matches:
                return None, (
                    f"ACTION: EDIT for '{rel_path}' requires one or more "
                    "'<<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE' blocks."
                )
            for m in matches:
                old_t = m.group(1)
                new_t = m.group(2)
                if not old_t.strip():
                    return None, f"Empty SEARCH block in EDIT for '{rel_path}'."
                edits.append(EditOp(path=rel_path, action="edit", old_text=old_t, new_text=new_t))

    try:
        return EditorOutput(edits=edits, summary="Parsed structured file blocks."), ""
    except ValidationError as exc:
        return None, str(exc)


def reject_placeholder_paths(
    edits: List[EditOp],
    existing_files: List[str],
    target_files: List[str],
    user_prompt: str,
) -> Optional[str]:
    """Reject unrequested placeholder filenames like 'file.py' copied from prompt examples."""
    allowed = {p.lower() for p in existing_files} | {p.lower() for p in target_files}
    prompt_low = user_prompt.lower()
    for op in edits:
        base = os.path.basename(op.path).lower()
        if base in PLACEHOLDER_FILENAMES and op.path.lower() not in allowed and base not in prompt_low:
            return (
                f"Rejected placeholder filename '{op.path}'. "
                "Use a real descriptive file path appropriate for the project."
            )
    return None


async def _call_editor_agent(
    model: str,
    system_prompt: str,
    user_prompt: str,
    num_ctx: int = 6144,
) -> Tuple[Optional[EditorOutput], str, str]:
    """Call the Editor agent (fenced blocks / SEARCH-REPLACE) with 1 format-repair retry."""
    raw = await generate_single(
        model=model,
        prompt=user_prompt,
        system=system_prompt,
        num_ctx=num_ctx,
        json_mode=False,
        timeout_seconds=900.0,
        num_predict=2560,
        think=False,
    )
    parsed, err = parse_editor_blocks(raw)
    if parsed is not None:
        return parsed, raw, ""

    repair_prompt = (
        f"Your previous output failed format validation:\n{err}\n\n"
        f"Previous output:\n{raw[:1500]}\n\n"
        "Return ONLY valid FILE: / ACTION: blocks with fenced code or SEARCH/REPLACE blocks."
    )
    raw2 = await generate_single(
        model=model,
        prompt=repair_prompt,
        system=system_prompt,
        num_ctx=num_ctx,
        json_mode=False,
        timeout_seconds=900.0,
        num_predict=2560,
        think=False,
    )
    parsed2, err2 = parse_editor_blocks(raw2)
    return parsed2, raw2, err2


async def _call_structured_agent(
    model: str,
    system_prompt: str,
    user_prompt: str,
    schema: Type[T],
    num_ctx: int = 4096,
    num_predict: int = 1024,
    think: Optional[bool] = False,
) -> Tuple[Optional[T], str, str]:
    """Call an agent with strict schema validation and 1 automatic format-repair retry."""
    raw = await generate_single(
        model=model,
        prompt=user_prompt,
        system=system_prompt,
        num_ctx=num_ctx,
        json_mode=False,
        timeout_seconds=900.0,
        num_predict=num_predict,
        think=think,
    )
    parsed, err = parse_strict_json(raw, schema)
    if parsed is not None:
        return parsed, raw, ""

    # 1 schema-repair attempt
    repair_prompt = (
        f"Your previous output failed JSON schema validation:\n{err}\n\n"
        f"Previous output:\n{raw[:1500]}\n\n"
        "Return ONLY a valid JSON object matching the required schema."
    )
    raw2 = await generate_single(
        model=model,
        prompt=repair_prompt,
        system=system_prompt,
        num_ctx=num_ctx,
        json_mode=False,
        timeout_seconds=900.0,
        num_predict=num_predict,
        think=think,
    )
    parsed2, err2 = parse_strict_json(raw2, schema)
    return parsed2, raw2, err2


def _read_staged_context(staged_dir: str, rel_paths: List[str], max_files: int = 8) -> str:
    parts: List[str] = []
    seen = set()
    for rel_p in rel_paths:
        norm = rel_p.replace("\\", "/")
        if norm in seen:
            continue
        seen.add(norm)
        is_safe, full_p, _ = resolve_safe_path(staged_dir, norm)
        if not is_safe or not os.path.isfile(full_p):
            continue
        try:
            with open(full_p, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            parts.append(wrap_untrusted_data(text[:12000], data_type="file_content", source=norm))
        except Exception:
            pass
        if len(parts) >= max_files:
            break
    return "\n\n".join(parts)


def _list_staged_files(staged_dir: str) -> List[str]:
    files_out: List[str] = []
    for root, dirs, files in os.walk(staged_dir):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
        for fname in sorted(files):
            if os.path.splitext(fname)[1].lower() in IGNORED_EXTS:
                continue
            abs_p = os.path.join(root, fname)
            files_out.append(os.path.relpath(abs_p, staged_dir).replace("\\", "/"))
    return sorted(files_out)


# ---------------------------------------------------------------------------
# Tester Agent (Docker sandbox on staged copy + static validator)
# ---------------------------------------------------------------------------

async def run_tester_agent(staged_dir: str, session_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Verify staged_dir in isolation:
      - Python files: syntax (py_compile), mypy, and pytest inside Docker (--network none)
      - HTML/JS/CSS files: static validator + explicit notice that JS/HTML runtime tests were not run
    """
    staged_files = _list_staged_files(staged_dir)
    py_files = [f for f in staged_files if f.endswith(".py")]
    web_files = [f for f in staged_files if f.lower().endswith((".html", ".htm", ".js", ".mjs", ".css"))]
    test_py_files = [
        f for f in py_files
        if os.path.basename(f).startswith("test_") or os.path.basename(f).endswith("_test.py")
    ]

    checks: List[Dict[str, Any]] = []
    errors: List[str] = []
    notes: List[str] = []
    js_tests_not_run = False

    # Static validation on all changed/present files
    for rel_f in staged_files:
        if rel_f.lower().endswith((".html", ".htm", ".py")):
            v = validate_workspace_file(staged_dir, rel_f, check_missing_assets=True, strict_assets=True)
            if not v.get("valid", True):
                for e in v.get("errors", []):
                    errors.append(f"{rel_f}: {e}")

    if py_files:
        # 1. Syntax check via py_compile in Docker (--network none)
        py_args = " ".join(py_files[:25])
        ok_syn, out_syn, extra_syn = await tool_run_command(
            staged_dir,
            f"python -m py_compile {py_args}",
            timeout_seconds=30,
            session_id=session_id,
        )
        checks.append({"name": "py_compile", "success": ok_syn, "output": extra_syn.get("output", out_syn)})
        if not ok_syn:
            errors.append(f"Syntax check failed:\n{extra_syn.get('output', out_syn)}")

        # 2. Type check via mypy in Docker (--network none)
        ok_mypy, out_mypy, extra_mypy = await tool_run_command(
            staged_dir,
            "python -m mypy . --ignore-missing-imports --no-error-summary --no-incremental",
            timeout_seconds=45,
            session_id=session_id,
        )
        checks.append({"name": "mypy", "success": ok_mypy, "output": extra_mypy.get("output", out_mypy)})
        if not ok_mypy:
            errors.append(f"mypy failed:\n{extra_mypy.get('output', out_mypy)}")

        # 3. Unit tests via pytest in Docker (--network none)
        if test_py_files:
            ok_pt, out_pt, extra_pt = await tool_run_command(
                staged_dir,
                "python -m pytest -q",
                timeout_seconds=60,
                session_id=session_id,
            )
            checks.append({"name": "pytest", "success": ok_pt, "output": extra_pt.get("output", out_pt)})
            if not ok_pt:
                errors.append(f"pytest failed:\n{extra_pt.get('output', out_pt)}")
        else:
            notes.append("No pytest test files found in staged workspace.")

    if web_files:
        js_tests_not_run = True
        notes.append("JavaScript/HTML runtime tests were not run (Docker sandbox has Python only).")

    return {
        "passed": len(errors) == 0,
        "errors": errors,
        "checks": checks,
        "notes": notes,
        "js_tests_not_run": js_tests_not_run,
    }


# ---------------------------------------------------------------------------
# Multi-Agent Pipeline Orchestrator
# ---------------------------------------------------------------------------

async def run_pipeline(
    workspace_root: str,
    user_prompt: str,
    model: str = DEFAULT_MODEL,
    db_path: str = DB_FILE,
    use_graph: bool = True,
    use_reviewer: bool = True,
    max_attempts: int = 3,
    session_id: Optional[str] = None,
    on_event: Optional[Callable[[str, Dict[str, Any]], Coroutine[Any, Any, None]]] = None,
) -> Dict[str, Any]:
    """
    Execute Planner -> (Editor -> Tester -> Reviewer) x max_attempts on a staged copy.
    Never modifies workspace_root directly; caller commits or discards staged_dir.
    """
    t0 = time.perf_counter()
    max_attempts = max(1, min(3, int(max_attempts)))
    ws_real = os.path.realpath(workspace_root)

    async def emit(ev_type: str, data: Dict[str, Any]) -> None:
        if on_event:
            await on_event(ev_type, data)

    # 1. Dependency graph & hybrid retrieval (skip embedding model load when workspace is empty)
    existing_files = _list_staged_files(ws_real)
    await emit("stage", {"stage": "retrieval", "status": "running"})
    if existing_files:
        retrieval = await hybrid_retrieve(
            ws_real,
            user_prompt,
            db_path=db_path,
            top_k=6,
            use_graph=use_graph,
            use_embeddings=True,
        )
        related_files = retrieval["related_files"]
        affected_files = retrieval["affected_files"]
        embed_used = retrieval["embed_used"]
    else:
        related_files = []
        affected_files = []
        embed_used = False
    await emit("retrieval", {
        "related_files": related_files,
        "affected_files": affected_files,
        "embed_used": embed_used,
    })

    # 2. Create isolated staged copy
    staged_dir = create_staged_copy(ws_real)
    existing_files = _list_staged_files(staged_dir)

    # 3. Planner Agent
    await emit("stage", {"stage": "planner", "status": "running"})
    planner_sys = (
        "You are the Planner agent in a local software engineering pipeline. "
        "Analyze the user request, workspace files, retrieved related files, and dependency-graph affected files. "
        "Choose descriptive, real filenames appropriate for the project. "
        "Return ONLY valid JSON matching:\n"
        '{"steps": ["<step 1>", "<step 2>"], "target_files": ["<relative/path>"], '
        '"affected_files": ["<dependent/path>"], "notes": "<brief notes>"}'
    )
    rel_list_str = "\n".join(f"- {r['path']} (score={r['score']}, reasons={r['reasons']})" for r in related_files) or "(none)"
    aff_list_str = "\n".join(f"- {p}" for p in affected_files) or "(none)"
    files_str = "\n".join(f"- {p}" for p in existing_files) or "(empty workspace)"
    code_ctx = _read_staged_context(staged_dir, [r["path"] for r in related_files] + affected_files)

    planner_prompt = (
        f"User Request:\n{user_prompt}\n\n"
        f"Existing Workspace Files:\n{files_str}\n\n"
        f"Retrieved Related Files:\n{rel_list_str}\n\n"
        f"Possibly Affected Files (from Dependency Graph):\n{aff_list_str}\n\n"
        f"Relevant File Contents:\n{code_ctx or '(none)'}"
    )
    plan_obj, plan_raw, plan_err = await _call_structured_agent(model, planner_sys, planner_prompt, PlannerOutput)
    if plan_obj is None:
        return {
            "status": "failed",
            "error": f"Planner output failed strict schema validation: {plan_err}",
            "staged_dir": staged_dir,
            "plan": None,
            "related_files": related_files,
            "affected_files": affected_files,
            "diffs": [],
            "attempts": 0,
            "elapsed_seconds": round(time.perf_counter() - t0, 2),
        }

    # Merge graph-detected affected files with planner's affected files
    merged_affected = list(dict.fromkeys(affected_files + plan_obj.affected_files))
    plan_dict = {
        "steps": plan_obj.steps,
        "target_files": plan_obj.target_files,
        "affected_files": merged_affected,
        "notes": plan_obj.notes,
    }
    await emit("plan", plan_dict)

    # 4. Editor -> Tester -> Reviewer loop (up to max_attempts)
    feedback = ""
    last_tester: Dict[str, Any] = {"passed": False, "errors": [], "checks": [], "notes": [], "js_tests_not_run": False}
    last_reviewer: Optional[Dict[str, Any]] = None
    diffs: List[Dict[str, Any]] = []
    attempts_used = 0
    succeeded = False

    editor_sys = (
        "You are the Editor agent. Implement the plan using clean, complete, working code.\n"
        "CRITICAL RULES:\n"
        "1. NEVER delete or weaken existing tests (keep all existing test functions and assertions).\n"
        "2. Do NOT wrap code in JSON. Output one section per file using this exact format:\n"
        "FILE: <relative/path/to/target>\n"
        "ACTION: WRITE\n"
        "```<language>\n"
        "<full file content>\n"
        "```\n"
        "3. For small targeted changes to large existing files, you may use:\n"
        "FILE: <relative/path/to/existing>\n"
        "ACTION: EDIT\n"
        "<<<<<<< SEARCH\n"
        "<exact existing lines>\n"
        "=======\n"
        "<replacement lines>\n"
        ">>>>>>> REPLACE\n"
        "4. To delete a non-test file, use FILE: <path> followed by ACTION: DELETE."
    )
    reviewer_sys = (
        "You are the Reviewer agent. Inspect the user request, unified diffs, and test results. "
        "Verify the change solves the request cleanly, does not break existing callers/tests, and makes no unrelated edits. "
        "Return ONLY valid JSON matching:\n"
        '{"approved": true, "issues": [], "summary": "..."}'
    )

    for attempt in range(1, max_attempts + 1):
        attempts_used = attempt
        await emit("stage", {"stage": "editor", "status": "running", "attempt": attempt, "max_attempts": max_attempts})

        staged_now = _list_staged_files(staged_dir)
        ctx_paths = list(dict.fromkeys(plan_obj.target_files + merged_affected + [r["path"] for r in related_files] + staged_now))
        staged_ctx = _read_staged_context(staged_dir, ctx_paths)

        editor_prompt = (
            f"User Request:\n{user_prompt}\n\n"
            f"Plan:\n{json.dumps(plan_dict, indent=2)}\n\n"
            f"Current Staged Files:\n{staged_ctx or '(empty workspace)'}\n\n"
            + (f"Previous Attempt Feedback (FIX ALL ISSUES):\n{feedback}\n" if feedback else "")
        )
        edit_obj, _, edit_err = await _call_editor_agent(model, editor_sys, editor_prompt)
        if edit_obj is None:
            feedback = f"Editor output failed strict format validation: {edit_err}"
            continue

        placeholder_err = reject_placeholder_paths(
            edit_obj.edits,
            existing_files=staged_now,
            target_files=plan_obj.target_files,
            user_prompt=user_prompt,
        )
        if placeholder_err:
            feedback = placeholder_err
            continue

        # Apply edits ONLY to staged_dir, enforcing test preservation
        apply_errors: List[str] = []
        for op in edit_obj.edits:
            rel_p = op.path.replace("\\", "/").lstrip("/")
            if is_sensitive_write_path(rel_p):
                apply_errors.append(f"Blocked sensitive path: {rel_p}")
                continue
            is_safe, full_p, safe_err = resolve_safe_path(staged_dir, rel_p)
            if not is_safe:
                apply_errors.append(safe_err)
                continue

            before_text = ""
            if os.path.isfile(full_p):
                with open(full_p, "r", encoding="utf-8", errors="replace") as fh:
                    before_text = fh.read()

            if op.action == "delete":
                ok_guard, guard_err = check_test_preservation(rel_p, before_text, "", is_delete=True)
                if not ok_guard:
                    apply_errors.append(guard_err)
                    continue
                ok, msg, _ = tool_delete_file(staged_dir, rel_p)
                if not ok:
                    apply_errors.append(msg)
            elif op.action == "write":
                new_text = op.content or ""
                ok_guard, guard_err = check_test_preservation(rel_p, before_text, new_text, is_delete=False)
                if not ok_guard:
                    apply_errors.append(guard_err)
                    continue
                ok, msg, _ = tool_write_file(staged_dir, rel_p, new_text)
                if not ok:
                    apply_errors.append(msg)
            elif op.action == "edit":
                old_t = op.old_text or ""
                new_t = op.new_text or ""
                candidate_after = before_text.replace(old_t, new_t, 1) if old_t and old_t in before_text else before_text
                ok_guard, guard_err = check_test_preservation(rel_p, before_text, candidate_after, is_delete=False)
                if not ok_guard:
                    apply_errors.append(guard_err)
                    continue
                ok, msg, _ = tool_edit_file(staged_dir, rel_p, old_t, new_t)
                if not ok:
                    apply_errors.append(msg)

        diffs = compute_staged_diffs(ws_real, staged_dir)
        await emit("diff", {"diffs": diffs, "attempt": attempt})

        if apply_errors:
            feedback = "Edit application errors:\n" + "\n".join(f"- {e}" for e in apply_errors)
            continue

        if not diffs:
            feedback = "No file changes were produced in the staged workspace."
            continue

        # Run Tester Agent in Docker (--network none, mounted ONLY to staged_dir)
        await emit("stage", {"stage": "tester", "status": "running", "attempt": attempt})
        last_tester = await run_tester_agent(staged_dir, session_id=session_id)
        await emit("tester", last_tester)

        if not last_tester["passed"]:
            feedback = "Tester checks failed:\n" + "\n".join(last_tester["errors"])
            continue

        # Run Reviewer Agent if enabled
        if use_reviewer:
            await emit("stage", {"stage": "reviewer", "status": "running", "attempt": attempt})
            diff_text = "\n\n".join(d["unified_diff"] for d in diffs if d.get("unified_diff"))[:10000]
            rev_prompt = (
                f"User Request:\n{user_prompt}\n\n"
                f"Unified Diffs:\n{diff_text}\n\n"
                f"Tester Summary:\n{json.dumps(last_tester, indent=2)[:4000]}"
            )
            rev_obj, _, rev_err = await _call_structured_agent(model, reviewer_sys, rev_prompt, ReviewerOutput)
            if rev_obj is None:
                last_reviewer = {"approved": False, "issues": [f"Reviewer schema error: {rev_err}"], "summary": ""}
                feedback = f"Reviewer output failed strict schema validation: {rev_err}"
                continue
            last_reviewer = rev_obj.model_dump()
            await emit("reviewer", last_reviewer)
            if not rev_obj.approved:
                feedback = "Reviewer rejected changes:\n" + "\n".join(f"- {i}" for i in rev_obj.issues)
                continue

        succeeded = True
        break

    return {
        "status": "awaiting_approval" if succeeded else "failed",
        "staged_dir": staged_dir,
        "plan": plan_dict,
        "related_files": related_files,
        "affected_files": merged_affected,
        "diffs": diffs,
        "tester": last_tester,
        "reviewer": last_reviewer,
        "attempts": attempts_used,
        "last_feedback": feedback,
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
    }
