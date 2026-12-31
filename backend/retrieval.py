# backend/retrieval.py
"""Hybrid retrieval combining keyword search, saved Ollama embeddings index, and Tree-sitter dependency graph."""

import logging
import math
import os
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

from dep_graph import DependencyGraph, IGNORED_DIRS, build_dependency_graph
from safety import MAX_READ_BYTES
from store import (
    DB_FILE,
    get_code_chunks,
    get_saved_embeddings,
    prune_stale_index_entries,
    upsert_code_chunks,
    upsert_embedding_chunks,
)

logger = logging.getLogger("backend.retrieval")

OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
EMBED_MODEL = os.environ.get("EMBED_MODEL", "nomic-embed-text")
INDEXABLE_EXTS = {".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".json", ".md", ".yaml", ".yml", ".sql"}


def _cosine_similarity(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return max(0.0, dot / (na * nb))


async def embed_texts(texts: List[str], model: str = EMBED_MODEL) -> List[List[float]]:
    """Compute embeddings via local Ollama /api/embed (falling back to /api/embeddings)."""
    if not texts:
        return []
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                f"{OLLAMA_BASE_URL}/api/embed",
                json={"model": model, "input": texts},
            )
            if resp.status_code == 200:
                data = resp.json()
                embs = data.get("embeddings")
                if isinstance(embs, list) and len(embs) == len(texts):
                    return embs

            # Legacy Ollama /api/embeddings endpoint
            results: List[List[float]] = []
            for t in texts:
                r2 = await client.post(
                    f"{OLLAMA_BASE_URL}/api/embeddings",
                    json={"model": model, "prompt": t},
                )
                if r2.status_code != 200:
                    return []
                vec = r2.json().get("embedding", [])
                if not vec:
                    return []
                results.append(vec)
            return results
    except Exception as exc:
        logger.warning(f"Ollama embedding call failed ({model}): {exc}")
        return []


def _chunk_text(content: str, window: int = 50, step: int = 40) -> List[str]:
    lines = content.splitlines()
    if not lines:
        return [""]
    chunks: List[str] = []
    for i in range(0, len(lines), step):
        chunks.append("\n".join(lines[i:i + window]))
        if i + window >= len(lines):
            break
    return chunks


async def index_project_for_retrieval(
    workspace_root: str,
    db_path: str = DB_FILE,
    use_embeddings: bool = True,
    embed_model: str = EMBED_MODEL,
) -> Dict[str, Any]:
    """
    Index workspace files into SQLite keyword chunks and saved embeddings index,
    skipping re-embedding for files whose mtime has not changed.
    """
    ws_real = os.path.realpath(workspace_root)
    if not os.path.isdir(ws_real):
        return {"indexed_files": 0, "embedded_files": 0, "skipped_cached": 0}

    existing_embs = get_saved_embeddings(ws_real, db_path=db_path)
    cached_mtime_by_file: Dict[str, float] = {}
    for row in existing_embs:
        if row.get("embedding"):
            cached_mtime_by_file[row["file_path"]] = row["mtime"]

    indexed_files = 0
    embedded_files = 0
    skipped_cached = 0
    active_files: List[str] = []

    for root, dirs, files in os.walk(ws_real):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
        for fname in sorted(files):
            ext = os.path.splitext(fname)[1].lower()
            if ext not in INDEXABLE_EXTS:
                continue
            abs_p = os.path.join(root, fname)
            rel_p = os.path.relpath(abs_p, ws_real).replace("\\", "/")
            try:
                size = os.path.getsize(abs_p)
                if size > MAX_READ_BYTES:
                    continue
                mtime = os.path.getmtime(abs_p)
                with open(abs_p, "r", encoding="utf-8", errors="ignore") as fh:
                    content = fh.read()
            except Exception:
                continue

            if not content.strip():
                continue

            active_files.append(rel_p)
            chunks = _chunk_text(content)
            upsert_code_chunks(rel_p, chunks, mtime, db_path=db_path, workspace_path=ws_real)
            indexed_files += 1

            if use_embeddings:
                prev_mtime = cached_mtime_by_file.get(rel_p)
                if prev_mtime is not None and abs(prev_mtime - mtime) < 1e-6:
                    skipped_cached += 1
                    continue
                vecs = await embed_texts([f"File: {rel_p}\n{c}" for c in chunks], model=embed_model)
                if vecs and len(vecs) == len(chunks):
                    items = [
                        {"chunk_index": idx, "content": ch, "embedding": vec}
                        for idx, (ch, vec) in enumerate(zip(chunks, vecs))
                    ]
                    upsert_embedding_chunks(ws_real, rel_p, items, mtime, db_path=db_path)
                    embedded_files += 1

    pruned = prune_stale_index_entries(ws_real, active_files, db_path=db_path)

    return {
        "indexed_files": indexed_files,
        "embedded_files": embedded_files,
        "skipped_cached": skipped_cached,
        "pruned_entries": pruned,
    }


def _extract_query_terms(query: str) -> List[str]:
    raw_tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", query)
    stop = {"the", "and", "for", "with", "that", "this", "from", "into", "when", "file", "code", "fix", "add", "update", "change"}
    terms = [t.lower() for t in raw_tokens if len(t) >= 2 and t.lower() not in stop]
    return list(dict.fromkeys(terms))


def _keyword_score(query_terms: List[str], file_path: str, chunk: str) -> float:
    if not query_terms:
        return 0.0
    low_chunk = chunk.lower()
    low_path = file_path.lower()
    hits = 0.0
    for term in query_terms:
        if term in low_path:
            hits += 1.5
        if re.search(rf"\b{re.escape(term)}\b", low_chunk):
            hits += 1.2
        elif term in low_chunk:
            hits += 0.6
    return min(1.0, hits / max(1.0, len(query_terms) * 1.5))


async def hybrid_retrieve(
    workspace_root: str,
    query: str,
    db_path: str = DB_FILE,
    top_k: int = 5,
    use_graph: bool = True,
    use_embeddings: bool = True,
    embed_model: str = EMBED_MODEL,
) -> Dict[str, Any]:
    """
    Run hybrid retrieval combining:
      1. Keyword search over indexed chunks
      2. Saved embeddings index cosine similarity (Ollama)
      3. Tree-sitter dependency graph traversal + affected-file impact analysis
    """
    t0 = time.perf_counter()
    ws_real = os.path.realpath(workspace_root)
    index_stats = await index_project_for_retrieval(
        ws_real,
        db_path=db_path,
        use_embeddings=use_embeddings,
        embed_model=embed_model,
    )

    graph: Optional[DependencyGraph] = build_dependency_graph(ws_real) if use_graph else None
    query_terms = _extract_query_terms(query)

    # 1. Keyword scoring
    chunks = get_code_chunks(workspace_path=ws_real, db_path=db_path)
    kw_by_file: Dict[str, float] = {}
    best_snippet: Dict[str, str] = {}
    for ch in chunks:
        fp = ch["file_path"]
        sc = _keyword_score(query_terms, fp, ch["content"])
        if sc > kw_by_file.get(fp, -1.0):
            kw_by_file[fp] = sc
            best_snippet[fp] = ch["content"][:500]

    # 2. Saved embeddings similarity
    emb_by_file: Dict[str, float] = {}
    embed_used = False
    if use_embeddings:
        saved_embs = get_saved_embeddings(ws_real, db_path=db_path)
        if saved_embs:
            q_vecs = await embed_texts([query], model=embed_model)
            if q_vecs and q_vecs[0]:
                embed_used = True
                q_vec = q_vecs[0]
                for row in saved_embs:
                    fp = row["file_path"]
                    sim = _cosine_similarity(q_vec, row.get("embedding", []))
                    if sim > emb_by_file.get(fp, 0.0):
                        emb_by_file[fp] = sim
                        if fp not in best_snippet:
                            best_snippet[fp] = row["content"][:500]

    # Combine base lexical + embedding scores
    all_files = set(kw_by_file.keys()) | set(emb_by_file.keys())
    if graph:
        all_files |= set(graph.files.keys())

    base_scores: Dict[str, float] = {}
    for fp in all_files:
        kw = kw_by_file.get(fp, 0.0)
        em = emb_by_file.get(fp, 0.0)
        base_scores[fp] = (0.45 * kw + 0.55 * em) if embed_used else kw

    # 3. Graph traversal from top seeds + symbol matches
    graph_scores: Dict[str, float] = {}
    reasons_by_file: Dict[str, List[str]] = {fp: [] for fp in all_files}
    for fp in all_files:
        if kw_by_file.get(fp, 0.0) > 0:
            reasons_by_file[fp].append(f"keyword={kw_by_file[fp]:.2f}")
        if emb_by_file.get(fp, 0.0) > 0:
            reasons_by_file[fp].append(f"embed={emb_by_file[fp]:.2f}")

    seed_files = [
        fp for fp, sc in sorted(base_scores.items(), key=lambda x: x[1], reverse=True)
        if sc > 0
    ][:3]

    if graph:
        # Symbol-name match in graph
        for term in query_terms:
            for sym_name, sym_files in graph.symbol_to_files.items():
                if term == sym_name.lower() or term in sym_name.lower():
                    for sf in sym_files:
                        graph_scores[sf] = max(graph_scores.get(sf, 0.0), 0.5)
                        if f"symbol:{sym_name}" not in reasons_by_file.setdefault(sf, []):
                            reasons_by_file[sf].append(f"symbol:{sym_name}")

        # 1-hop and 2-hop neighbors of top seeds
        for seed in seed_files:
            for nb in graph.neighbors(seed, hops=1):
                graph_scores[nb] = max(graph_scores.get(nb, 0.0), 0.65)
                reasons_by_file.setdefault(nb, []).append(f"graph_1hop_from:{seed}")
            for nb2 in graph.neighbors(seed, hops=2) - graph.neighbors(seed, hops=1):
                graph_scores[nb2] = max(graph_scores.get(nb2, 0.0), 0.30)
                reasons_by_file.setdefault(nb2, []).append(f"graph_2hop_from:{seed}")

    final_results: List[Dict[str, Any]] = []
    for fp in all_files:
        kw = kw_by_file.get(fp, 0.0)
        em = emb_by_file.get(fp, 0.0)
        gr = graph_scores.get(fp, 0.0)
        total = base_scores.get(fp, 0.0) + (0.35 * gr if graph else 0.0)
        if total <= 0:
            continue
        final_results.append({
            "path": fp,
            "score": round(total, 4),
            "keyword_score": round(kw, 4),
            "embed_score": round(em, 4),
            "graph_score": round(gr, 4),
            "reasons": reasons_by_file.get(fp, []),
            "snippet": best_snippet.get(fp, ""),
        })

    final_results.sort(key=lambda r: r["score"], reverse=True)
    related_files = final_results[:top_k]
    affected_files = graph.affected_files(seed_files[:1], max_hops=2) if graph and seed_files else []

    return {
        "related_files": related_files,
        "affected_files": affected_files,
        "seed_files": seed_files,
        "embed_used": embed_used,
        "graph": graph.to_dict() if graph else None,
        "index_stats": index_stats,
        "elapsed_seconds": round(time.perf_counter() - t0, 3),
    }
