# Gap Report - Phase 1 Audit

## 1. Test and Build Baseline

- **Backend unit tests** (`python -m unittest discover -s backend -p "test_*.py" -v`):
  - **30 passed, 1 failed** (31 total in 5.588s).
  - Failing test: `test_acceptance_failing_test_and_fix` in `backend/test_acceptance.py:78` (`AssertionError: False is not true`), because `pytest` is not installed in the Python 3.12 environment (`No module named pytest`). Note that line 70 (`self.assertFalse(run_ok1)`) only passed because `python -m pytest` exited non-zero due to the missing module.
- **Frontend production build** (`npm.cmd run build` in `frontend/`):
  - **Passed** (`tsc -b && vite build` built 17 modules in 2.18s into `frontend/dist/`).

---

## 2. Verification of Known Bugs (Phase 2 Targets)

1. **Unauthenticated `GET /auth/token` endpoint** — **CONFIRMED**
   - `backend/main.py:81` lists `"/auth/token"` in `PUBLIC_PATHS`.
   - `backend/main.py:237-240` (`get_session_token`) returns `STARTUP_SESSION_TOKEN` to any caller without credentials.
   - `frontend/src/api.ts:11-34` (`getSessionToken`) fetches `/auth/token` automatically on 401/startup, bypassing login.

2. **Arbitrary `workspace_path` accepted by file, workspace, session, and preview endpoints** — **CONFIRMED**
   - `backend/main.py` accepts user-supplied `workspace_path` in `POST /workspace/clear` (L230-234), `POST /sessions` (L282-292), `PATCH /sessions/{session_id}` (L313-324), `GET /files/tree` (L390-424), `GET /files` (L427-442), `PUT /files` (L445-470), `POST /files/undo` (L473-495), `POST /internal/run` (L502-524), `POST /workspace/run` (L746-777), and `GET /preview/info` (L780-784).
   - `resolve_safe_path(ws, ...)` only checks containment relative to the caller-supplied `ws`, allowing read/write/clear/execution outside `DEFAULT_WORKSPACE`.

3. **Login and New Session delete all workspace files without confirmation** — **CONFIRMED**
   - `backend/main.py:220` (`api_login`) calls `clear_workspace_directory(DEFAULT_WORKSPACE)` unconditionally on every login.
   - `frontend/src/App.tsx:330` (`handleLoginSubmit`) and `frontend/src/App.tsx:291` (`handleNewSession`) both call `clearWorkspace()` without prompting the user for confirmation.

4. **Hardcoded passwords and personal details in code and `start.py`** — **CONFIRMED**
   - `backend/main.py:199-204` hardcodes `VALID_ACCOUNTS` with usernames and plaintext passwords.
   - `frontend/src/App.tsx:851-853` displays hardcoded account credentials in the login hint.
   - `start.py:219` prints a personal email address and plaintext password to stdout.
   - `docker-compose.yml:15-16` and `start-docker-n8n.bat:31-32` also contain hardcoded default credentials.

5. **Generated preview pages run on the app's own origin without CSP sandbox** — **CONFIRMED**
   - `backend/main.py:89-90` exempts `/preview` and `/preview/*` from auth, and `backend/main.py:787-875` serves generated HTML directly on `:8000` with no `Content-Security-Policy` sandbox header.
   - `frontend/src/App.tsx:1208-1214` embeds `<iframe src={activeIframeUrl} ...>` without a `sandbox` attribute. Generated scripts share the app origin and can access `window.parent`, storage, and backend endpoints.

6. **CORS allows any private network address and frontend starts with `--host`** — **CONFIRMED**
   - `backend/main.py:61-79` configures `ALLOW_ORIGIN_REGEX` to allow `10.*`, `192.168.*`, and `172.16-31.*` with `allow_credentials=True`.
   - `start.py:182` starts Vite with `--host`, exposing the frontend on all LAN interfaces.
   - Additionally, `backend/n8n_server.py:35` sets `allow_origins=["*"]` with `allow_credentials=True`.

7. **Model-written code runs directly on the host OS instead of Docker with no network** — **CONFIRMED**
   - `backend/tools.py:431-436` (`tool_run_command`) and `backend/main.py:510-515` (`api_internal_run`) execute `asyncio.create_subprocess_exec(*args, cwd=...)` directly on the host.
   - `backend/safety.py:23` permits `python`, `node`, `pip`, etc., allowing `python -c ...` or `node -e ...` with full host OS and network access.

8. **On Linux/macOS, stopping a command can kill the backend due to shared process group** — **CONFIRMED**
   - `backend/tools.py:431-436` spawns child processes without `start_new_session=True`, so on POSIX systems the child shares the backend's process group.
   - `backend/tools.py:504` (`kill_proc_tree`) calls `os.killpg(os.getpgid(pid), signal.SIGKILL)`, which terminates the entire process group including the FastAPI server.

---

## 3. Additional Bugs and Issues Found

1. **`auto_approve_writes` defaults to `True` everywhere**, contradicting `.env` (`AUTO_APPROVE_WRITES=false`) and the requirement to save only after user approval (`backend/main.py:135`, `backend/store.py:87`, `frontend/src/App.tsx:79`).
2. **Unauthenticated `/preview/info` endpoint** (`backend/main.py:90`, `backend/main.py:780-784`) exposes workspace file lists and validation metadata without a session token.
3. **Permissive CORS in `backend/n8n_server.py:35`** (`allow_origins=["*"]` with `allow_credentials=True`).
4. **Backup table lacks session/workspace scoping** (`backend/store.py:59-65`): `backups` is keyed only by relative `file_path`, risking collisions across sessions.
5. **Hardcoded `qwen2.5-coder:3b` fallback/initial state** in `frontend/src/App.tsx:75-77` and `start.py:113`.
6. **Non-ASCII UI symbols / emojis in `frontend/src/App.tsx`** (e.g., lines 889, 934, 990, 1117, 1182, 1273, 1319, 1373), conflicting with the no-emojis rule.

---

## 4. Synopsis Requirements Status

| Requirement (from `Synopsis_Code_Change_System_D24AIML082.pdf`) | Status | Current State in Repository |
|---|---|---|
| Local processing only (privacy, zero cloud calls) | **done** | Uses local Ollama (`http://localhost:11434`), local SQLite, local FastAPI/Vite, and optional local Docker n8n. |
| Parse Python project into dependency graph (Tree-sitter: files, classes, functions, imports, calls) | **missing** | No Tree-sitter parser, AST/symbol graph, or import/call edge extraction exists. |
| Hybrid retrieval (keyword search + saved vector/embeddings index + graph traversal) | **partial** | `backend/context.py` and `backend/store.py` define basic 50-line chunk keyword indexing in SQLite (`code_index`), but it is not wired into `build_context`; no vector embeddings index and no graph traversal exist. |
| Multi-agent workflow: Planner, Editor, Tester, Reviewer with limited retries (max 3) and strict output validation | **partial** | `backend/agent.py` is a single agent loop with heuristic `extract_plan`, `repair_attempts < 2` for `validator.py`, and tool-arg schema checks. No separate Planner, Editor, Tester, and Reviewer agents or strict per-agent output validation exist. |
| Show plan, related files, and possibly affected files | **partial** | UI shows heuristic plan steps during execution, but does not compute or display retrieved related files or impact-analysis affected files. |
| Edit a staged copy; run syntax, `pytest`, and `mypy` checks in a Docker sandbox (`--network none`) | **missing** | Edits write directly to the live workspace; `mypy` is not integrated; commands run on the host OS instead of a network-isolated Docker container. |
| Display change as a diff with live agent progress | **partial** | Live SSE progress and a `Diffs` tab exist, but diffs show all old lines followed by all new lines rather than a unified diff, and edits are already written to disk before review when `auto_approve_writes` is enabled. |
| Save only after user approval, with rollback | **partial** | Approval gate exists only when `auto_approve_writes` is toggled off; `backups` table supports single-file undo rather than atomic staged-copy approval and multi-file rollback. |
| Safety: sandboxed execution and file access limited to workspace | **partial** | `resolve_safe_path` blocks `../` traversal, but `workspace_path` is unrestricted, commands run on host, and `/preview` lacks a CSP sandbox. |
| Benchmark suite (~50 real Git history tasks, retrieval P/R, task success, broken builds, unrelated edits, retries, time, Aider comparison, ablations) | **missing** | Only legacy ad-hoc JSON files (`benchmark_results.json`, `final_10_benchmarks.json`) exist; no Git-history task extractor, retrieval precision/recall evaluator, Aider runner, or ablation harness exists. |
