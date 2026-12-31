# backend/staging.py
"""Staged workspace copy management, unified diffs, test-preservation guard, approval commit, and rollback."""

import difflib
import os
import re
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Set, Tuple

from safety import is_sensitive_write_path, resolve_safe_path
from store import DB_FILE, delete_last_backup, get_last_backup, save_file_backup

IGNORED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".pytest_cache", ".mypy_cache"}
IGNORED_EXTS = {".db", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".exe", ".dll", ".so", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip"}


def create_staged_copy(workspace_root: str) -> str:
    """Create an isolated temporary copy of workspace_root for safe multi-agent edits and Docker testing."""
    ws_real = os.path.realpath(workspace_root)
    os.makedirs(ws_real, exist_ok=True)
    staged_dir = tempfile.mkdtemp(prefix="staged_ws_")

    for root, dirs, files in os.walk(ws_real):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
        rel_root = os.path.relpath(root, ws_real)
        dst_root = staged_dir if rel_root == "." else os.path.join(staged_dir, rel_root)
        os.makedirs(dst_root, exist_ok=True)
        for fname in files:
            src_f = os.path.join(root, fname)
            dst_f = os.path.join(dst_root, fname)
            try:
                shutil.copy2(src_f, dst_f)
            except Exception:
                pass

    return os.path.realpath(staged_dir)


def discard_staged_changes(staged_dir: str) -> None:
    """Remove temporary staged workspace directory."""
    if staged_dir and os.path.isdir(staged_dir):
        shutil.rmtree(staged_dir, ignore_errors=True)


def is_test_file_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    base = os.path.basename(norm)
    return (
        base.startswith("test_")
        or base.endswith("_test.py")
        or "/tests/" in f"/{norm}"
    )


def check_test_preservation(
    rel_path: str,
    before_content: str,
    after_content: str,
    is_delete: bool = False,
) -> Tuple[bool, str]:
    """Ensure the editor does not delete or weaken existing tests."""
    if not is_test_file_path(rel_path) or not before_content.strip():
        return True, ""

    if is_delete:
        return False, f"Blocked: cannot delete existing test file '{rel_path}'."

    before_tests = len(re.findall(r"^\s*def\s+test_", before_content, re.MULTILINE))
    after_tests = len(re.findall(r"^\s*def\s+test_", after_content, re.MULTILINE))
    if after_tests < before_tests:
        return False, (
            f"Blocked: edit to '{rel_path}' removed existing tests "
            f"({before_tests} -> {after_tests} test functions)."
        )

    before_asserts = len(re.findall(r"\bassert\b", before_content))
    after_asserts = len(re.findall(r"\bassert\b", after_content))
    if after_asserts < before_asserts:
        return False, (
            f"Blocked: edit to '{rel_path}' weakened existing assertions "
            f"({before_asserts} -> {after_asserts} asserts)."
        )

    return True, ""


def _snapshot_files(root_dir: str) -> Dict[str, str]:
    snapshot: Dict[str, str] = {}
    if not os.path.isdir(root_dir):
        return snapshot
    for root, dirs, files in os.walk(root_dir):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
        for fname in files:
            if os.path.splitext(fname)[1].lower() in IGNORED_EXTS:
                continue
            abs_p = os.path.join(root, fname)
            rel_p = os.path.relpath(abs_p, root_dir).replace("\\", "/")
            try:
                with open(abs_p, "r", encoding="utf-8", errors="replace") as fh:
                    snapshot[rel_p] = fh.read()
            except Exception:
                pass
    return snapshot


def compute_staged_diffs(real_workspace: str, staged_dir: str) -> List[Dict[str, Any]]:
    """Compute unified diffs for all files added, modified, or deleted in staged_dir vs real_workspace."""
    before_map = _snapshot_files(real_workspace)
    after_map = _snapshot_files(staged_dir)
    all_paths = sorted(set(before_map.keys()) | set(after_map.keys()))

    diffs: List[Dict[str, Any]] = []
    for rel_p in all_paths:
        before = before_map.get(rel_p, "")
        after = after_map.get(rel_p, "")
        if before == after:
            continue
        status = "added" if rel_p not in before_map else ("deleted" if rel_p not in after_map else "modified")
        unified = "".join(
            difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                fromfile=f"a/{rel_p}",
                tofile=f"b/{rel_p}",
            )
        )
        diffs.append({
            "path": rel_p,
            "status": status,
            "before": before,
            "after": after,
            "unified_diff": unified,
        })
    return diffs


def commit_staged_changes(
    staged_dir: str,
    real_workspace: str,
    diffs: Optional[List[Dict[str, Any]]] = None,
    db_path: str = DB_FILE,
) -> List[str]:
    """Apply staged changes to real_workspace and record workspace-scoped backups for rollback."""
    if diffs is None:
        diffs = compute_staged_diffs(real_workspace, staged_dir)

    ws_real = os.path.realpath(real_workspace)
    committed: List[str] = []
    for item in diffs:
        rel_p = item["path"]
        if is_sensitive_write_path(rel_p):
            continue
        is_safe, dst_p, _ = resolve_safe_path(ws_real, rel_p)
        if not is_safe:
            continue

        before = item.get("before", "")
        after = item.get("after", "")
        status = item.get("status", "modified")

        if status == "deleted":
            if os.path.exists(dst_p):
                os.remove(dst_p)
        else:
            os.makedirs(os.path.dirname(dst_p), exist_ok=True)
            with open(dst_p, "w", encoding="utf-8") as fh:
                fh.write(after)

        save_file_backup(rel_p, before, after, db_path=db_path, workspace_path=ws_real)
        committed.append(rel_p)

    return committed


def rollback_files(
    real_workspace: str,
    paths: List[str],
    db_path: str = DB_FILE,
) -> List[str]:
    """Roll back all specified paths in real_workspace to their previous saved backup."""
    ws_real = os.path.realpath(real_workspace)
    restored: List[str] = []
    for rel_p in paths:
        is_safe, full_p, _ = resolve_safe_path(ws_real, rel_p)
        if not is_safe:
            continue
        backup = get_last_backup(rel_p, db_path=db_path, workspace_path=ws_real)
        if not backup:
            continue
        orig = backup["original_content"]
        if orig:
            os.makedirs(os.path.dirname(full_p), exist_ok=True)
            with open(full_p, "w", encoding="utf-8") as fh:
                fh.write(orig)
        else:
            if os.path.exists(full_p):
                os.remove(full_p)
        delete_last_backup(backup["id"], db_path=db_path)
        restored.append(rel_p)
    return restored
