# Context-Aware Small Code Changes Using a Local Ollama Model: An Extension of a Multi-Agent Code Pipeline

A local multi-agent code pipeline studio with Tree-sitter project mapping, Qdrant local vector search, live diffs, and human-in-the-loop approvals.

## Prerequisites
- Python 3.10+
- Node.js 18+
- Ollama (`http://localhost:11434`) with `qwen2.5:7b-instruct-q4_K_M` and `nomic-embed-text`
- Optional: Docker Desktop (for sandboxed command execution)

## Environment Setup
Copy the template and adjust if needed:
```bash
cp .env.example .env
```
Default config runs entirely on `localhost` with zero cloud calls.

## Start All Services
Start the entire stack (Ollama check, backend, frontend, and browser launch):
```bash
# Windows
start.bat

# Linux / macOS / Cross-platform
python start.py
```
To stop everything cleanly:
```bash
stop.bat  # or python stop.py
```

## Service Links
| Service | URL |
|---|---|
| Frontend UI | http://localhost:5173 |
| Backend API Docs | http://localhost:8000/docs |
| Backend Health | http://localhost:8000/health |

## Adding a Tool
1. In `backend/tools.py`, add schema to `TOOL_DEFINITIONS`.
2. Implement your tool function `tool_your_name(...)`.
3. Dispatch it in `backend/agent.py` inside `run_agent_loop()`.

## Notes & Design Decisions
- Runs 100% locally using Ollama, SQLite, and Qdrant local mode.
- Clean lightweight code viewer used instead of heavy Monaco bundle.
- Sandboxed commands block chaining (`&&`, `;`) and run isolated from the host network.
