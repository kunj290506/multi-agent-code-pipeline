# backend/main.py
"""FastAPI server providing REST endpoints and SSE streaming for the agentic coding assistant."""

import asyncio
import html as html_escape
import json
import logging
import mimetypes
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

# Ensure backend directory is in sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
load_dotenv()

from agent import request_stop, resolve_pending_approval, run_agent_loop
from llm import DEFAULT_MODEL, FALLBACK_MODEL, NUM_CTX, check_ollama_health, generate_single
from retrieval import hybrid_retrieve, select_functions_within_budget
from safety import is_sensitive_read_path, is_sensitive_write_path, resolve_safe_path, validate_command
from store import (
    create_session,
    delete_last_backup,
    delete_session,
    get_audit_logs,
    get_last_backup,
    get_messages,
    get_session,
    init_db,
    list_sessions,
    save_file_backup,
    update_session,
)
from tools import kill_proc_tree, tool_run_command
from validator import validate_workspace_file

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("backend.main")

import hmac
import secrets

STARTUP_SESSION_TOKEN = secrets.token_urlsafe(32)
CORS_ORIGIN = os.environ.get("CORS_ORIGIN", "http://localhost:5173").strip()
DEFAULT_WORKSPACE = os.path.realpath(os.path.abspath(os.environ.get("WORKSPACE_DIR", "./workspace")))
BACKEND_PORT = int(os.environ.get("BACKEND_PORT", "8000"))


def _is_blocked_system_or_root_path(resolved_path: str) -> Optional[str]:
    """Return an error message if resolved_path is a drive root, home folder, or OS system directory."""
    norm = os.path.normcase(os.path.realpath(resolved_path))
    if os.path.dirname(norm) == norm:
        return "Opening a drive or filesystem root is not allowed."

    home_dir = os.path.normcase(os.path.realpath(os.path.expanduser("~")))
    if norm == home_dir:
        return "Opening the user home folder is not allowed."

    blocked_prefixes = []
    if os.name == "nt":
        for env_var in ("WINDIR", "SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            val = os.environ.get(env_var)
            if val:
                blocked_prefixes.append(os.path.normcase(os.path.realpath(val)))
    else:
        blocked_prefixes.extend(["/etc", "/usr", "/bin", "/sbin", "/var", "/System", "/Library"])

    for prefix in blocked_prefixes:
        if norm == prefix or norm.startswith(prefix + os.sep):
            return f"Opening system directory '{resolved_path}' is not allowed."

    return None


def resolve_configured_workspace(requested_path: Optional[str]) -> str:
    """Resolve an opened local project folder while blocking drive roots, home folders, and system paths."""
    if not requested_path or not requested_path.strip():
        return DEFAULT_WORKSPACE
    resolved = os.path.realpath(os.path.abspath(requested_path.strip()))
    blocked_err = _is_blocked_system_or_root_path(resolved)
    if blocked_err:
        raise HTTPException(status_code=403, detail=blocked_err)
    if not os.path.isdir(resolved):
        raise HTTPException(status_code=400, detail=f"Project folder does not exist: '{resolved}'.")
    return resolved

app = FastAPI(title="Multi-Agent Code Pipeline Backend", version="1.0.0")

ALLOW_ORIGIN_REGEX = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
allowed_origins = [CORS_ORIGIN] if CORS_ORIGIN else []

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=ALLOW_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

PUBLIC_PATHS = {"/health", "/models", "/auth/login", "/docs", "/openapi.json", "/favicon.ico"}


@app.middleware("http")
async def verify_session_token(request: Request, call_next):
    if (
        request.method == "OPTIONS"
        or request.url.path in PUBLIC_PATHS
        or request.url.path == "/preview"
        or (request.url.path.startswith("/preview/") and request.url.path != "/preview/info")
    ):
        return await call_next(request)

    auth_header = request.headers.get("Authorization", "").strip()
    token = ""
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.headers.get("X-Session-Token", "").strip()

    if not token or token != STARTUP_SESSION_TOKEN:
        return JSONResponse(
            status_code=401,
            content={"detail": "Unauthorized: invalid or missing session token."},
        )

    return await call_next(request)


@app.on_event("startup")
async def on_startup():
    logger.info("Initializing database...")
    init_db()
    os.makedirs(DEFAULT_WORKSPACE, exist_ok=True)
    logger.info(f"Default workspace ready at: {DEFAULT_WORKSPACE}")
    # Check Ollama
    ollama_ok, models = await check_ollama_health()
    logger.info(f"Ollama status: {'Connected' if ollama_ok else 'Offline'} (Models: {models})")


# ---------------------------------------------------------------------------
# Request/Response Schemas
# ---------------------------------------------------------------------------

class CreateSessionRequest(BaseModel):
    name: Optional[str] = "New Session"
    workspace_path: Optional[str] = None
    model: Optional[str] = DEFAULT_MODEL
    auto_approve_writes: Optional[bool] = False


class UpdateSessionRequest(BaseModel):
    name: Optional[str] = None
    workspace_path: Optional[str] = None
    model: Optional[str] = None
    auto_approve_writes: Optional[bool] = None


class SendMessageRequest(BaseModel):
    content: str


class ApprovalRequest(BaseModel):
    action: str  # "approve" or "reject"
    auto_approve_all: Optional[bool] = False


class SaveFileRequest(BaseModel):
    path: str
    content: str
    workspace_path: Optional[str] = None


class UndoFileRequest(BaseModel):
    path: str
    workspace_path: Optional[str] = None


class RetrievalSearchRequest(BaseModel):
    query: str
    workspace_path: Optional[str] = None
    top_k: int = 8
    use_graph: bool = True
    use_embeddings: bool = True
    num_ctx: int = NUM_CTX


class InternalRunRequest(BaseModel):
    command: str
    workspace_path: Optional[str] = None


class InternalLlmRequest(BaseModel):
    prompt: str
    model: Optional[str] = DEFAULT_MODEL


# ---------------------------------------------------------------------------
# Health & Status & Auth Token
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    username: str
    password: str


def _load_env_accounts() -> Dict[str, str]:
    """Load username -> password mapping from environment variables (no hardcoded passwords)."""
    accounts: Dict[str, str] = {}
    users_spec = os.environ.get("AUTH_USERS", "").strip()
    if users_spec:
        for pair in users_spec.split(","):
            if ":" in pair:
                u, p = pair.split(":", 1)
                u_clean = u.strip().lower()
                p_clean = p.strip()
                if u_clean and p_clean:
                    accounts[u_clean] = p_clean
    single_user = os.environ.get("AUTH_USERNAME", "").strip().lower()
    single_pass = os.environ.get("AUTH_PASSWORD", "").strip()
    if single_user and single_pass:
        accounts[single_user] = single_pass
    return accounts


@app.post("/auth/login")
async def api_login(req: LoginRequest):
    accounts = _load_env_accounts()
    if not accounts:
        raise HTTPException(status_code=503, detail="Authentication is not configured in .env (AUTH_USERNAME / AUTH_PASSWORD).")
    uname = req.username.strip().lower()
    pwd = str(req.password).strip()
    expected_pwd = accounts.get(uname)
    if not expected_pwd or not hmac.compare_digest(pwd, expected_pwd):
        raise HTTPException(status_code=401, detail="Invalid username or password.")

    logger.info("User authenticated.")

    return {
        "status": "success",
        "username": uname,
        "token": STARTUP_SESSION_TOKEN,
    }


@app.get("/health")
async def get_health():
    ollama_ok, models = await check_ollama_health()
    db_ok = os.path.exists(os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "assistant.db")))
    ws_ok = os.path.isdir(DEFAULT_WORKSPACE)

    return {
        "status": "healthy" if (ollama_ok and ws_ok) else "degraded",
        "services": {
            "ollama": {"status": "ok" if ollama_ok else "offline", "models": models},
            "database": {"status": "ok" if db_ok else "error"},
            "workspace": {"status": "ok" if ws_ok else "error", "path": DEFAULT_WORKSPACE},
        },
    }


@app.get("/models")
async def get_models():
    ollama_ok, models = await check_ollama_health()
    default_match = next(
        (m for m in models if m == DEFAULT_MODEL or m.startswith(f"{DEFAULT_MODEL}:")),
        None,
    )
    fallback_match = next(
        (m for m in models if m == FALLBACK_MODEL or m.startswith(f"{FALLBACK_MODEL}:")),
        None,
    )
    if default_match:
        default_model = default_match
    elif fallback_match:
        default_model = fallback_match
    else:
        default_model = models[0] if models else DEFAULT_MODEL
    return {
        "models": models,
        "default_model": default_model,
        "fallback_model": FALLBACK_MODEL,
        "ollama_online": ollama_ok,
    }


@app.get("/audit")
async def list_audit_logs(session_id: Optional[str] = None, limit: int = 100):
    return {"audit_logs": get_audit_logs(session_id, limit)}


@app.post("/retrieval/search")
async def api_retrieval_search(req: RetrievalSearchRequest):
    """Run hybrid retrieval (keyword + Qdrant + dependency neighbours) and fit functions within NUM_CTX."""
    ws = resolve_configured_workspace(req.workspace_path)
    ret = await hybrid_retrieve(
        workspace_root=ws,
        query=req.query,
        top_k=req.top_k,
        use_graph=req.use_graph,
        use_embeddings=req.use_embeddings,
    )
    packed = select_functions_within_budget(
        workspace_root=ws,
        query=req.query,
        related_files=ret.get("related_files", []),
        num_ctx=req.num_ctx,
    )
    return {
        "related_files": ret.get("related_files", []),
        "affected_files": ret.get("affected_files", []),
        "selected_files": packed["selected_files"],
        "selected_functions": [
            {k: v for k, v in fn.items() if k != "code"}
            for fn in packed["selected_functions"]
        ],
        "budget_info": packed["budget_info"],
        "embed_used": ret.get("embed_used", False),
        "elapsed_seconds": ret.get("elapsed_seconds", 0.0),
    }


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

@app.post("/sessions")
async def api_create_session(req: CreateSessionRequest):
    ws = resolve_configured_workspace(req.workspace_path)
    os.makedirs(ws, exist_ok=True)
    session = create_session(
        name=req.name or "New Session",
        workspace_path=ws,
        model=req.model or DEFAULT_MODEL,
        auto_approve_writes=bool(req.auto_approve_writes),
    )
    return session


@app.get("/sessions")
async def api_list_sessions():
    sessions = list_sessions()
    if not sessions:
        # Create a default session if none exists
        s = create_session(name="Initial Workspace Session", workspace_path=DEFAULT_WORKSPACE)
        sessions = [s]
    return {"sessions": sessions}


@app.get("/sessions/{session_id}")
async def api_get_session(session_id: str):
    s = get_session(session_id)
    if not s:
        raise HTTPException(status_code=404, detail="Session not found.")
    return s


@app.patch("/sessions/{session_id}")
async def api_update_session(session_id: str, req: UpdateSessionRequest):
    ws = resolve_configured_workspace(req.workspace_path) if req.workspace_path is not None else None
    s = update_session(
        session_id=session_id,
        name=req.name,
        workspace_path=ws,
        model=req.model,
        auto_approve_writes=req.auto_approve_writes,
    )
    if not s:
        raise HTTPException(status_code=404, detail="Session not found.")
    return s


@app.delete("/sessions/{session_id}")
async def api_delete_session(session_id: str):
    success = delete_session(session_id)
    if not success:
        raise HTTPException(status_code=404, detail="Session not found.")
    return {"success": True}


@app.get("/sessions/{session_id}/messages")
async def api_get_messages(session_id: str):
    s = get_session(session_id)
    if not s:
        raise HTTPException(status_code=404, detail="Session not found.")
    return {"messages": get_messages(session_id)}


@app.post("/sessions/{session_id}/messages")
async def api_send_message(session_id: str, req: SendMessageRequest):
    s = get_session(session_id)
    if not s:
        raise HTTPException(status_code=404, detail="Session not found.")

    async def sse_event_stream():
        async for item in run_agent_loop(session_id=session_id, user_prompt=req.content):
            event_name = item.get("event", "message")
            data_json = json.dumps(item.get("data", {}))
            yield f"event: {event_name}\ndata: {data_json}\n\n"

    return StreamingResponse(
        sse_event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/sessions/{session_id}/stop")
async def api_stop_session(session_id: str):
    stopped = request_stop(session_id)
    return {"stopped": stopped}


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------

@app.post("/approvals/{approval_id}")
async def api_resolve_approval(approval_id: str, req: ApprovalRequest):
    resolved = resolve_pending_approval(
        approval_id=approval_id,
        action=req.action,
        auto_approve_all=bool(req.auto_approve_all),
    )
    return {"resolved": resolved, "action": req.action}


# ---------------------------------------------------------------------------
# File Operations & Undo
# ---------------------------------------------------------------------------

@app.get("/files/tree")
async def api_get_files_tree(workspace_path: Optional[str] = None):
    ws = resolve_configured_workspace(workspace_path)
    if not os.path.isdir(ws):
        return {"tree": []}

    ignored = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}

    def build_tree(current_dir: str, rel_prefix: str = "") -> List[Dict[str, Any]]:
        items = []
        try:
            for entry in sorted(os.scandir(current_dir), key=lambda e: (not e.is_dir(), e.name.lower())):
                if entry.name in ignored:
                    continue
                rel_path = os.path.join(rel_prefix, entry.name).replace("\\", "/")
                if entry.is_dir():
                    items.append({
                        "name": entry.name,
                        "path": rel_path,
                        "type": "directory",
                        "children": build_tree(entry.path, rel_path),
                    })
                else:
                    items.append({
                        "name": entry.name,
                        "path": rel_path,
                        "type": "file",
                        "size": entry.stat().st_size,
                    })
        except Exception:
            pass
        return items

    tree = build_tree(ws)
    return {"workspace": ws, "tree": tree}


@app.get("/files")
async def api_get_file(path: str, workspace_path: Optional[str] = None):
    ws = resolve_configured_workspace(workspace_path)
    is_safe, full_p, err = resolve_safe_path(ws, path)
    if not is_safe:
        raise HTTPException(status_code=400, detail=err)

    if not os.path.exists(full_p) or not os.path.isfile(full_p):
        raise HTTPException(status_code=404, detail=f"File '{path}' not found.")

    try:
        with open(full_p, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        return {"path": path, "content": content}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read file: {exc}")


@app.put("/files")
async def api_save_file(req: SaveFileRequest):
    ws = resolve_configured_workspace(req.workspace_path)
    is_safe, full_p, err = resolve_safe_path(ws, req.path)
    if not is_safe:
        raise HTTPException(status_code=400, detail=err)

    if is_sensitive_write_path(req.path):
        raise HTTPException(status_code=403, detail=f"File '{req.path}' is restricted.")

    orig_content = ""
    if os.path.exists(full_p):
        try:
            with open(full_p, "r", encoding="utf-8", errors="replace") as f:
                orig_content = f.read()
        except Exception:
            pass

    try:
        os.makedirs(os.path.dirname(full_p), exist_ok=True)
        with open(full_p, "w", encoding="utf-8") as f:
            f.write(req.content)
        save_file_backup(req.path, orig_content, req.content, workspace_path=ws)
        return {"success": True, "path": req.path}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save file: {exc}")


@app.post("/files/undo")
async def api_undo_file(req: UndoFileRequest):
    ws = resolve_configured_workspace(req.workspace_path)
    is_safe, full_p, err = resolve_safe_path(ws, req.path)
    if not is_safe:
        raise HTTPException(status_code=400, detail=err)

    backup = get_last_backup(req.path, workspace_path=ws)
    if not backup:
        raise HTTPException(status_code=404, detail=f"No backup history found for '{req.path}'.")

    orig_content = backup["original_content"]
    try:
        if orig_content:
            with open(full_p, "w", encoding="utf-8") as f:
                f.write(orig_content)
        else:
            if os.path.exists(full_p):
                os.remove(full_p)
        delete_last_backup(backup["id"])
        return {"success": True, "path": req.path, "restored_content": orig_content}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to undo edit: {exc}")


# ---------------------------------------------------------------------------
# Project Live Preview & Interactive Runner
# ---------------------------------------------------------------------------

NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}

PREVIEW_SANDBOX_HEADERS = {
    **NO_CACHE_HEADERS,
    "Content-Security-Policy": "sandbox allow-scripts allow-forms allow-modals",
    "X-Content-Type-Options": "nosniff",
}

PREVIEW_RUNTIME_BRIDGE = """<script data-multiagent-bridge="true">
(function() {
  if (window.__maBridgeInstalled) return;
  window.__maBridgeInstalled = true;
  function send(type, payload) {
    try {
      if (window.parent && window.parent !== window) {
        window.parent.postMessage(Object.assign({ source: 'multiagent-preview', type: type, ts: Date.now() }, payload), '*');
      }
    } catch (e) {}
  }
  function stringifyArg(a) {
    if (a instanceof Error) return a.stack || a.message || String(a);
    if (typeof a === 'object' && a !== null) {
      try { return JSON.stringify(a); } catch (e) { return String(a); }
    }
    return String(a);
  }
  ['log', 'warn', 'error'].forEach(function(level) {
    var orig = console[level];
    console[level] = function() {
      var args = Array.prototype.slice.call(arguments);
      send(level, { message: args.map(stringifyArg).join(' ') });
      if (orig) return orig.apply(console, arguments);
    };
  });
  window.addEventListener('error', function(ev) {
    var msg = ev.message || 'Runtime script error';
    if (ev.lineno) msg += ' (line ' + ev.lineno + (ev.colno ? ':' + ev.colno : '') + ')';
    send('error', { message: msg });
  });
  window.addEventListener('unhandledrejection', function(ev) {
    var reason = ev.reason ? stringifyArg(ev.reason) : 'Unhandled promise rejection';
    send('error', { message: 'Unhandled Promise Rejection: ' + reason });
  });
  window.addEventListener('DOMContentLoaded', function() {
    send('ready', { title: document.title || '' });
  });
})();
</script>"""


def detect_workspace_preview(workspace_path: str = DEFAULT_WORKSPACE) -> Dict[str, Any]:
    """Inspect workspace files and determine the best preview/run mode for any project type."""
    ignored = {".git", "node_modules", "__pycache__", ".venv", "venv"}
    files: List[str] = []
    if os.path.isdir(workspace_path):
        for root, dirs, filenames in os.walk(workspace_path):
            dirs[:] = [d for d in dirs if d not in ignored]
            for fn in filenames:
                rel = os.path.relpath(os.path.join(root, fn), workspace_path).replace("\\", "/")
                files.append(rel)
    files.sort()

    if not files:
        return {
            "type": "empty",
            "entry": None,
            "preview_url": "/preview/",
            "command": None,
            "html_files": [],
            "files": [],
            "validation": {"valid": True, "errors": [], "warnings": []},
        }

    html_files = [f for f in files if f.lower().endswith((".html", ".htm"))]
    if html_files:
        # Priority: root index.html -> root *.html -> dist/public/src index.html -> any index.html -> first *.html
        def html_rank(p: str) -> tuple:
            low = p.lower()
            depth = low.count("/")
            if low == "index.html":
                return (0, 0, low)
            if depth == 0:
                return (1, 0, low)
            if low in ("dist/index.html", "build/index.html", "public/index.html", "src/index.html"):
                return (2, depth, low)
            if os.path.basename(low) == "index.html":
                return (3, depth, low)
            return (4, depth, low)

        html_files_sorted = sorted(html_files, key=html_rank)
        entry = html_files_sorted[0]
        val = validate_workspace_file(workspace_path, entry, check_missing_assets=True, strict_assets=True)
        return {
            "type": "web",
            "entry": entry,
            "preview_url": f"/preview/{entry}",
            "command": None,
            "html_files": html_files_sorted,
            "files": files,
            "validation": val,
        }

    py_files = [f for f in files if f.lower().endswith(".py")]
    if py_files:
        def py_rank(p: str) -> tuple:
            base = os.path.basename(p).lower()
            is_test = base.startswith("test_") or base.endswith("_test.py")
            priority = {"main.py": 0, "app.py": 1, "hello.py": 2, "run.py": 3, "index.py": 4}.get(base, 5)
            return (1 if is_test else 0, p.count("/"), priority, p.lower())

        entry = sorted(py_files, key=py_rank)[0]
        val = validate_workspace_file(workspace_path, entry)
        return {
            "type": "python",
            "entry": entry,
            "preview_url": "/preview/",
            "command": f"python {entry}",
            "html_files": [],
            "files": files,
            "validation": val,
        }

    js_files = [f for f in files if f.lower().endswith((".js", ".mjs"))]
    if js_files:
        def js_rank(p: str) -> tuple:
            base = os.path.basename(p).lower()
            priority = {"index.js": 0, "main.js": 1, "app.js": 2, "server.js": 3}.get(base, 4)
            return (p.count("/"), priority, p.lower())

        entry = sorted(js_files, key=js_rank)[0]
        val = validate_workspace_file(workspace_path, entry)
        return {
            "type": "node",
            "entry": entry,
            "preview_url": "/preview/",
            "command": f"node {entry}",
            "html_files": [],
            "files": files,
            "validation": val,
        }

    return {
        "type": "files",
        "entry": files[0],
        "preview_url": f"/preview/{files[0]}",
        "command": None,
        "html_files": [],
        "files": files,
        "validation": {"valid": True, "errors": [], "warnings": []},
    }


def _prepare_preview_html(raw_html: str, rel_entry: str, workspace_path: str) -> str:
    """
    Prepare HTML for reliable live preview serving:
    1. Rewrite root-relative local asset URLs (href="/style.css" -> href="/preview/style.css")
       when the referenced file exists in the workspace.
    2. Inject <base href="/preview/<subdir>/"> if missing so relative links work from any route.
    3. Inject lightweight non-destructive console/error postMessage bridge for the Studio Preview tab.
    """
    entry_dir = os.path.dirname(rel_entry.replace("\\", "/")).strip("/")
    base_href = f"/preview/{entry_dir}/" if entry_dir else "/preview/"

    # Rewrite root-relative asset references (e.g. href="/style.css", src="/app.js") if file exists in workspace
    def rewrite_root_attr(match: re.Match) -> str:
        attr_name = match.group(1)
        quote = match.group(2)
        target = match.group(3)
        # Skip already-prefixed /preview/, protocol-relative //, or empty
        if target.startswith("/preview/") or target.startswith("//") or target == "/":
            return match.group(0)
        rel_candidate = target.lstrip("/").split("?")[0].split("#")[0]
        if rel_candidate:
            is_safe, full_p, _ = resolve_safe_path(workspace_path, rel_candidate)
            if is_safe and os.path.isfile(full_p):
                return f"{attr_name}={quote}/preview/{target.lstrip('/')}{quote}"
        return match.group(0)

    processed = re.sub(
        r"""\b(href|src)\s*=\s*(["'])(/[^"']+)\2""",
        rewrite_root_attr,
        raw_html,
        flags=re.IGNORECASE,
    )

    has_base = bool(re.search(r"<base\b", processed, re.IGNORECASE))
    injection = ("" if has_base else f'<base href="{base_href}">\n') + PREVIEW_RUNTIME_BRIDGE

    head_open = re.search(r"<head[^>]*>", processed, re.IGNORECASE)
    if head_open:
        insert_pos = head_open.end()
        return processed[:insert_pos] + "\n" + injection + "\n" + processed[insert_pos:]

    html_open = re.search(r"<html[^>]*>", processed, re.IGNORECASE)
    if html_open:
        insert_pos = html_open.end()
        return processed[:insert_pos] + "\n<head>\n" + injection + "\n</head>\n" + processed[insert_pos:]

    return injection + "\n" + processed


class WorkspaceRunRequest(BaseModel):
    command: Optional[str] = None
    entry: Optional[str] = None
    workspace_path: Optional[str] = None


@app.post("/workspace/run")
async def api_workspace_run(req: WorkspaceRunRequest):
    """Run a detected or specified Python/Node script inside the workspace sandbox for live demo output."""
    ws = resolve_configured_workspace(req.workspace_path)
    cmd = (req.command or "").strip()
    if not cmd:
        if req.entry:
            entry_clean = req.entry.replace("\\", "/").lstrip("/")
            ext = os.path.splitext(entry_clean)[1].lower()
            if ext == ".py":
                cmd = f"python {entry_clean}"
            elif ext in (".js", ".mjs"):
                cmd = f"node {entry_clean}"
            else:
                raise HTTPException(status_code=400, detail=f"Unsupported runnable file type: {entry_clean}")
        else:
            info = detect_workspace_preview(ws)
            cmd = info.get("command") or ""
            if not cmd:
                raise HTTPException(status_code=400, detail="No runnable Python or Node script found in workspace.")

    success, wrapped_out, extra = await tool_run_command(
        workspace_root=ws,
        command=cmd,
        timeout_seconds=20,
    )
    return {
        "success": success,
        "command": cmd,
        "returncode": extra.get("returncode", 0 if success else 1),
        "output": extra.get("output", wrapped_out),
    }


@app.get("/preview/info")
async def preview_project_info(workspace_path: Optional[str] = None):
    """Return detected project type, entry point, preview URL, and validation status."""
    ws = resolve_configured_workspace(workspace_path)
    return detect_workspace_preview(ws)


@app.get("/preview")
@app.get("/preview/")
async def preview_project_index():
    info = detect_workspace_preview(DEFAULT_WORKSPACE)
    if info["type"] == "web" and info["entry"]:
        entry_rel = info["entry"]
        is_safe, full_p, _ = resolve_safe_path(DEFAULT_WORKSPACE, entry_rel)
        if is_safe and os.path.isfile(full_p):
            with open(full_p, "r", encoding="utf-8", errors="replace") as f:
                raw_html = f.read()
            rendered = _prepare_preview_html(raw_html, entry_rel, DEFAULT_WORKSPACE)
            return HTMLResponse(content=rendered, headers=PREVIEW_SANDBOX_HEADERS)

    files = info.get("files", [])
    items_html = "".join(
        f'<li><a href="/preview/{html_escape.escape(f)}">{html_escape.escape(f)}</a></li>'
        for f in files
    )
    subtitle = (
        f'Detected runnable {info["type"].capitalize()} entry: <code>{html_escape.escape(info["entry"])}</code>. '
        "Use the Studio Preview tab to execute it live, or inspect any workspace file below:"
        if info["type"] in ("python", "node") and info.get("entry")
        else "Workspace files:"
    )
    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>MultiAgent Code — Workspace Preview</title>
    <style>
        body {{ font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif; background: #FAFAF8; color: #1F2328; padding: 2rem; margin: 0; }}
        .card {{ max-width: 640px; margin: 2rem auto; background: #FFFFFF; border: 1px solid #E5E3DD; border-radius: 8px; padding: 24px; box-shadow: 0 1px 3px rgba(0,0,0,0.06); }}
        h1 {{ font-size: 18px; color: #1F2328; margin: 0 0 8px 0; }}
        p {{ color: #667085; font-size: 14px; margin: 0 0 16px 0; line-height: 1.5; }}
        code {{ background: #F3F2EE; padding: 2px 6px; border-radius: 4px; font-family: ui-monospace, Consolas, monospace; color: #0E7C86; }}
        ul {{ list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 8px; }}
        li {{ padding: 10px 12px; background: #FAFAF8; border-radius: 6px; border: 1px solid #E5E3DD; }}
        a {{ color: #0E7C86; text-decoration: none; font-weight: 500; font-family: ui-monospace, Consolas, monospace; font-size: 13px; }}
        a:hover {{ text-decoration: underline; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>MultiAgent Code — Live Preview</h1>
        <p>{subtitle}</p>
        <ul>{items_html if items_html else "<li>No files created yet in workspace. Ask the assistant to build a project.</li>"}</ul>
    </div>
</body>
</html>"""
    return HTMLResponse(content=html_content, headers=PREVIEW_SANDBOX_HEADERS)


@app.get("/preview/{file_path:path}")
async def preview_project_asset(file_path: str):
    """Serve any workspace file under /preview/ with no-cache headers, safe sandboxing, and HTML bridge."""
    clean_rel = file_path.replace("\\", "/").lstrip("/")
    is_safe, full_p, err = resolve_safe_path(DEFAULT_WORKSPACE, clean_rel)
    if not is_safe:
        raise HTTPException(status_code=403, detail=err)

    # Support directory URLs like /preview/subdir/ -> /preview/subdir/index.html
    if os.path.isdir(full_p):
        dir_index = os.path.join(full_p, "index.html")
        if os.path.isfile(dir_index):
            full_p = dir_index
            clean_rel = f"{clean_rel.rstrip('/')}/index.html" if clean_rel else "index.html"
        else:
            raise HTTPException(status_code=404, detail="Directory index not found.")

    if not os.path.isfile(full_p):
        raise HTTPException(status_code=404, detail=f"Preview asset '{clean_rel}' not found.")

    ext = os.path.splitext(full_p)[1].lower()
    if ext in (".html", ".htm"):
        with open(full_p, "r", encoding="utf-8", errors="replace") as f:
            raw_html = f.read()
        rendered = _prepare_preview_html(raw_html, clean_rel, DEFAULT_WORKSPACE)
        return HTMLResponse(content=rendered, headers=PREVIEW_SANDBOX_HEADERS)

    mime_type, _ = mimetypes.guess_type(full_p)
    if ext == ".js" or ext == ".mjs":
        mime_type = "application/javascript; charset=utf-8"
    elif ext == ".css":
        mime_type = "text/css; charset=utf-8"
    elif ext == ".svg":
        mime_type = "image/svg+xml"

    return FileResponse(full_p, media_type=mime_type, headers=PREVIEW_SANDBOX_HEADERS)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=BACKEND_PORT)
