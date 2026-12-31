# backend/retrieval.py
"""Hybrid retrieval combining keyword search, saved Ollama embeddings index, and Tree-sitter dependency graph."""

import hashlib
import logging
import math
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

from dep_graph import DependencyGraph, IGNORED_DIRS, build_dependency_graph, sync_dependency_graph_to_sqlite
from safety import MAX_READ_BYTES, is_sensitive_read_path, is_sensitive_write_path
from store import (
    DB_FILE,
    get_code_chunks,
    get_indexed_file_states,
    get_project_map,
    get_saved_embeddings,
    prune_stale_index_entries,
    upsert_code_chunks,
    upsert_embedding_chunks,
    upsert_project_file_state,
)

try:
    from qdrant_client import QdrantClient
    from qdrant_client.models import Distance, FieldCondition, Filter, MatchValue, PointStruct, VectorParams
    QDRANT_AVAILABLE = True
except ImportError:
    QDRANT_AVAILABLE = False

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


async def embed_texts(
    texts: List[str],
    model: str = EMBED_MODEL,
    batch_size: int = 64,
    http_client: Optional[httpx.AsyncClient] = None,
) -> List[List[float]]:
    """Compute embeddings via local Ollama /api/embed in bounded batches (falling back to /api/embeddings)."""
    if not texts:
        return []
    safe_texts = [t[:4000] if len(t) > 4000 else t for t in texts]
    all_vecs: List[List[float]] = []
    owns_client = http_client is None
    client = http_client if http_client is not None else httpx.AsyncClient(timeout=120.0)
    try:
        for start in range(0, len(safe_texts), batch_size):
            batch = safe_texts[start:start + batch_size]
            resp = await client.post(
                f"{OLLAMA_BASE_URL}/api/embed",
                json={"model": model, "input": batch},
            )
            if resp.status_code == 200:
                data = resp.json()
                embs = data.get("embeddings")
                if isinstance(embs, list) and len(embs) == len(batch):
                    all_vecs.extend(embs)
                    continue

            # Legacy Ollama /api/embeddings endpoint
            for t in batch:
                r2 = await client.post(
                    f"{OLLAMA_BASE_URL}/api/embeddings",
                    json={"model": model, "prompt": t},
                )
                if r2.status_code != 200:
                    return []
                vec = r2.json().get("embedding", [])
                if not vec:
                    return []
                all_vecs.append(vec)
        return all_vecs
    except Exception as exc:
        logger.warning(f"Ollama embedding call failed ({model}): {exc!r}")
        return []
    finally:
        if owns_client:
            await client.aclose()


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


BINARY_EXTS = {
    ".db", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".exe", ".dll", ".so", ".dylib",
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".bmp", ".webp", ".svg",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".7z", ".rar", ".whl",
    ".woff", ".woff2", ".ttf", ".eot", ".mp3", ".mp4", ".mov", ".avi",
    ".bin", ".dat", ".class", ".jar", ".o", ".a", ".lib", ".wasm",
}


def _is_ignored_dir_name(name: str) -> bool:
    return name in IGNORED_DIRS or name.endswith(".egg-info")


def _is_binary_file(abs_path: str) -> bool:
    ext = os.path.splitext(abs_path)[1].lower()
    if ext in BINARY_EXTS:
        return True
    try:
        with open(abs_path, "rb") as fh:
            head = fh.read(1024)
        return b"\x00" in head
    except Exception:
        return True


def _qdrant_path_for_db(db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "qdrant_local")


def _qdrant_collection_name(ws_real: str) -> str:
    return f"ws_{hashlib.sha1(ws_real.encode('utf-8')).hexdigest()[:16]}"


def _upsert_qdrant_file_points(
    db_path: str,
    ws_real: str,
    rel_p: str,
    items: List[Dict[str, Any]],
    mtime: float,
    client: Optional[Any] = None,
    is_new_file: bool = False,
) -> bool:
    if not QDRANT_AVAILABLE or not items:
        return False
    vec_size = len(items[0].get("embedding", []))
    if vec_size <= 0:
        return False
    qdrant_dir = _qdrant_path_for_db(db_path)
    os.makedirs(qdrant_dir, exist_ok=True)
    col_name = _qdrant_collection_name(ws_real)
    owns_client = client is None
    qc = client if client is not None else QdrantClient(path=qdrant_dir)
    try:
        if not qc.collection_exists(col_name):
            qc.create_collection(
                collection_name=col_name,
                vectors_config=VectorParams(size=vec_size, distance=Distance.COSINE),
            )
        elif not is_new_file:
            qc.delete(
                collection_name=col_name,
                points_selector=Filter(
                    must=[FieldCondition(key="file_path", match=MatchValue(value=rel_p))]
                ),
            )
        points = [
            PointStruct(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{ws_real}:{rel_p}:{item['chunk_index']}")),
                vector=item["embedding"],
                payload={
                    "workspace_path": ws_real,
                    "file_path": rel_p,
                    "chunk_index": int(item["chunk_index"]),
                    "content": item["content"],
                    "mtime": mtime,
                },
            )
            for item in items
        ]
        qc.upsert(collection_name=col_name, points=points)
        return True
    except Exception as exc:
        logger.warning(f"Qdrant upsert failed for {rel_p}: {exc}")
        return False
    finally:
        if owns_client:
            qc.close()


def _delete_qdrant_files(db_path: str, ws_real: str, deleted_files: List[str], client: Optional[Any] = None) -> None:
    if not QDRANT_AVAILABLE or not deleted_files:
        return
    qdrant_dir = _qdrant_path_for_db(db_path)
    if not os.path.isdir(qdrant_dir):
        return
    col_name = _qdrant_collection_name(ws_real)
    owns_client = client is None
    qc = client if client is not None else QdrantClient(path=qdrant_dir)
    try:
        if not qc.collection_exists(col_name):
            return
        for rel_p in deleted_files:
            qc.delete(
                collection_name=col_name,
                points_selector=Filter(
                    must=[FieldCondition(key="file_path", match=MatchValue(value=rel_p))]
                ),
            )
    except Exception as exc:
        logger.warning(f"Qdrant delete failed: {exc}")
    finally:
        if owns_client:
            qc.close()


def _query_qdrant(db_path: str, ws_real: str, q_vec: List[float], limit: int = 30) -> List[Dict[str, Any]]:
    if not QDRANT_AVAILABLE or not q_vec:
        return []
    qdrant_dir = _qdrant_path_for_db(db_path)
    if not os.path.isdir(qdrant_dir):
        return []
    col_name = _qdrant_collection_name(ws_real)
    client = QdrantClient(path=qdrant_dir)
    try:
        if not client.collection_exists(col_name):
            return []
        res = client.query_points(collection_name=col_name, query=q_vec, limit=limit, with_payload=True)
        hits: List[Dict[str, Any]] = []
        for pt in getattr(res, "points", []) or []:
            payload = pt.payload or {}
            fp = payload.get("file_path")
            if fp:
                hits.append({
                    "file_path": fp,
                    "score": max(0.0, float(pt.score or 0.0)),
                    "content": payload.get("content", ""),
                })
        return hits
    except Exception as exc:
        logger.warning(f"Qdrant query failed: {exc}")
        return []
    finally:
        client.close()


async def index_project_for_retrieval(
    workspace_root: str,
    db_path: str = DB_FILE,
    use_embeddings: bool = True,
    embed_model: str = EMBED_MODEL,
) -> Dict[str, Any]:
    """
    Incrementally index workspace files into:
      1. SQLite Tree-sitter project map (symbols, imports, calls, line ranges)
      2. SQLite keyword chunk index & file state cache
      3. Qdrant local mode vector store (Ollama nomic-embed-text)
    Only added, changed, or deleted files are re-indexed. Secrets, binaries, virtualenvs, and build output are skipped.
    """
    t0 = time.perf_counter()
    ws_real = os.path.realpath(workspace_root)
    if not os.path.isdir(ws_real):
        return {
            "indexed_files": 0, "added_files": 0, "changed_files": 0, "deleted_files": 0,
            "unchanged_files": 0, "skipped_files": 0, "failed_files": 0,
            "embedded_files": 0, "skipped_cached": 0, "pruned_entries": 0,
            "qdrant_used": False, "elapsed_seconds": 0.0,
        }

    prev_states = get_indexed_file_states(ws_real, db_path=db_path)
    existing_embs = get_saved_embeddings(ws_real, db_path=db_path) if use_embeddings else []
    cached_emb_mtime: Dict[str, float] = {
        row["file_path"]: row["mtime"] for row in existing_embs if row.get("embedding")
    }

    indexed_files = 0
    added_files = 0
    changed_files = 0
    unchanged_files = 0
    skipped_files = 0
    failed_files = 0
    embedded_files = 0
    skipped_cached = 0
    qdrant_used = False
    active_files: List[str] = []
    changed_py_files: Set[str] = set()

    qdrant_client = None
    http_client = None
    if use_embeddings:
        http_client = httpx.AsyncClient(timeout=120.0)
        if QDRANT_AVAILABLE:
            qdrant_dir = _qdrant_path_for_db(db_path)
            os.makedirs(qdrant_dir, exist_ok=True)
            qdrant_client = QdrantClient(path=qdrant_dir)

    pending_embed_batch: List[Tuple[str, List[str], float, bool]] = []
    pending_chunk_count = 0

    async def _flush_embed_batch() -> None:
        nonlocal embedded_files, qdrant_used, pending_chunk_count
        if not pending_embed_batch:
            return
        flat_inputs: List[str] = []
        for b_rel, b_chunks, _, _ in pending_embed_batch:
            flat_inputs.extend(f"File: {b_rel}\n{c}" for c in b_chunks)
        vecs = await embed_texts(flat_inputs, model=embed_model, batch_size=64, http_client=http_client)
        if vecs and len(vecs) == len(flat_inputs):
            offset = 0
            q_points: List[Any] = []
            col_name = _qdrant_collection_name(ws_real)
            for b_rel, b_chunks, b_mtime, b_is_new in pending_embed_batch:
                n_ch = len(b_chunks)
                file_vecs = vecs[offset:offset + n_ch]
                offset += n_ch
                items = [
                    {"chunk_index": idx, "content": ch, "embedding": vec}
                    for idx, (ch, vec) in enumerate(zip(b_chunks, file_vecs))
                ]
                upsert_embedding_chunks(ws_real, b_rel, items, b_mtime, db_path=db_path)
                if qdrant_client is not None and items:
                    if not b_is_new and qdrant_client.collection_exists(col_name):
                        qdrant_client.delete(
                            collection_name=col_name,
                            points_selector=Filter(
                                must=[FieldCondition(key="file_path", match=MatchValue(value=b_rel))]
                            ),
                        )
                    for item in items:
                        q_points.append(
                            PointStruct(
                                id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{ws_real}:{b_rel}:{item['chunk_index']}")),
                                vector=item["embedding"],
                                payload={
                                    "workspace_path": ws_real,
                                    "file_path": b_rel,
                                    "chunk_index": int(item["chunk_index"]),
                                    "content": item["content"],
                                    "mtime": b_mtime,
                                },
                            )
                        )
                embedded_files += 1
            if qdrant_client is not None and q_points:
                vec_size = len(q_points[0].vector)
                if not qdrant_client.collection_exists(col_name):
                    qdrant_client.create_collection(
                        collection_name=col_name,
                        vectors_config=VectorParams(size=vec_size, distance=Distance.COSINE),
                    )
                qdrant_client.upsert(collection_name=col_name, points=q_points)
                qdrant_used = True
        pending_embed_batch.clear()
        pending_chunk_count = 0

    try:
        for root, dirs, files in os.walk(ws_real):
            dirs[:] = [d for d in sorted(dirs) if not _is_ignored_dir_name(d)]
            for fname in sorted(files):
                abs_p = os.path.join(root, fname)
                rel_p = os.path.relpath(abs_p, ws_real).replace("\\", "/")

                if is_sensitive_read_path(rel_p) or is_sensitive_write_path(rel_p):
                    skipped_files += 1
                    continue

                ext = os.path.splitext(fname)[1].lower()
                if ext not in INDEXABLE_EXTS:
                    skipped_files += 1
                    continue

                if _is_binary_file(abs_p):
                    skipped_files += 1
                    continue

                try:
                    size = os.path.getsize(abs_p)
                    if size > MAX_READ_BYTES:
                        skipped_files += 1
                        continue
                    mtime = os.path.getmtime(abs_p)
                except Exception:
                    failed_files += 1
                    continue

                active_files.append(rel_p)
                prev = prev_states.get(rel_p)
                is_unchanged = (
                    prev is not None
                    and abs(prev["mtime"] - mtime) < 1e-6
                    and prev["size"] == size
                )

                need_embed = False
                if use_embeddings:
                    prev_e_mtime = cached_emb_mtime.get(rel_p)
                    if prev_e_mtime is None or abs(prev_e_mtime - mtime) >= 1e-6:
                        need_embed = True

                if is_unchanged and not need_embed:
                    unchanged_files += 1
                    skipped_cached += 1
                    continue

                try:
                    with open(abs_p, "r", encoding="utf-8", errors="ignore") as fh:
                        content = fh.read()
                except Exception:
                    failed_files += 1
                    continue

                if not content.strip():
                    skipped_files += 1
                    active_files.pop()
                    continue

                chunks = _chunk_text(content)
                if not is_unchanged:
                    upsert_code_chunks(rel_p, chunks, mtime, db_path=db_path, workspace_path=ws_real)
                    upsert_project_file_state(ws_real, rel_p, mtime, size, db_path=db_path)
                    indexed_files += 1
                    if prev is None:
                        added_files += 1
                    else:
                        changed_files += 1
                    if ext == ".py":
                        changed_py_files.add(rel_p)
                else:
                    unchanged_files += 1

                if use_embeddings:
                    if not need_embed:
                        skipped_cached += 1
                    else:
                        pending_embed_batch.append((rel_p, chunks, mtime, prev is None))
                        pending_chunk_count += len(chunks)
                        if pending_chunk_count >= 64:
                            await _flush_embed_batch()

        await _flush_embed_batch()
        deleted_files = sorted(set(prev_states.keys()) - set(active_files))
        pruned = prune_stale_index_entries(ws_real, active_files, db_path=db_path)
        if deleted_files:
            _delete_qdrant_files(db_path, ws_real, deleted_files, client=qdrant_client)
    finally:
        if qdrant_client is not None:
            qdrant_client.close()
        if http_client is not None:
            await http_client.aclose()

    if changed_py_files or any(f.endswith(".py") for f in deleted_files):
        sync_dependency_graph_to_sqlite(
            ws_real,
            db_path=db_path,
            changed_py_files=changed_py_files if changed_py_files else set(),
        )

    return {
        "indexed_files": indexed_files,
        "added_files": added_files,
        "changed_files": changed_files,
        "deleted_files": len(deleted_files),
        "unchanged_files": unchanged_files,
        "skipped_files": skipped_files,
        "failed_files": failed_files,
        "embedded_files": embedded_files,
        "skipped_cached": skipped_cached,
        "pruned_entries": pruned,
        "qdrant_used": qdrant_used,
        "elapsed_seconds": round(time.perf_counter() - t0, 3),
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

    # 2. Vector similarity (Qdrant local mode first, SQLite embeddings fallback)
    emb_by_file: Dict[str, float] = {}
    embed_used = False
    if use_embeddings:
        q_vecs = await embed_texts([query], model=embed_model)
        if q_vecs and q_vecs[0]:
            q_vec = q_vecs[0]
            qdrant_hits = _query_qdrant(db_path, ws_real, q_vec, limit=max(top_k * 6, 30))
            if qdrant_hits:
                embed_used = True
                for hit in qdrant_hits:
                    fp = hit["file_path"]
                    sim = hit["score"]
                    if sim > emb_by_file.get(fp, 0.0):
                        emb_by_file[fp] = sim
                        if fp not in best_snippet and hit.get("content"):
                            best_snippet[fp] = hit["content"][:500]
            else:
                saved_embs = get_saved_embeddings(ws_real, db_path=db_path)
                if saved_embs:
                    embed_used = True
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


def select_functions_within_budget(
    workspace_root: str,
    query: str,
    related_files: List[Dict[str, Any]],
    num_ctx: int = 8192,
    instructions_tokens: int = 1500,
    reply_headroom: int = 2048,
    db_path: str = DB_FILE,
) -> Dict[str, Any]:
    """
    Select relevant functions/classes (with exact line ranges) from retrieved files
    and pack them strictly within the NUM_CTX token budget, leaving room for instructions and reply.
    """
    ws_real = os.path.realpath(workspace_root)
    reserved = max(0, instructions_tokens) + max(0, reply_headroom)
    context_budget = max(256, num_ctx - reserved)
    query_terms = _extract_query_terms(query)

    pmap = get_project_map(ws_real, db_path=db_path)
    symbols_by_file: Dict[str, List[Dict[str, Any]]] = {}
    for sym in pmap.get("symbols", []):
        symbols_by_file.setdefault(sym["file_path"], []).append(sym)

    selected_functions: List[Dict[str, Any]] = []
    selected_files_map: Dict[str, Dict[str, Any]] = {}
    used_tokens = 0

    for rf in related_files:
        if used_tokens >= context_budget:
            break
        rel_p = rf.get("path", "")
        if not rel_p:
            continue
        abs_p = os.path.realpath(os.path.join(ws_real, rel_p))
        try:
            if os.path.commonpath([ws_real, abs_p]) != ws_real or not os.path.isfile(abs_p):
                continue
            if os.path.getsize(abs_p) > MAX_READ_BYTES:
                continue
            with open(abs_p, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except Exception:
            continue

        file_reasons = rf.get("reasons", [])
        file_syms = symbols_by_file.get(rel_p, [])

        if file_syms:
            # Prefer specific functions/methods over outer class blocks when scoring
            scored_syms: List[Tuple[float, Dict[str, Any]]] = []
            for sym in file_syms:
                s_start = max(1, int(sym["start_line"]))
                s_end = min(len(lines), int(sym["end_line"]))
                if s_end < s_start:
                    continue
                body_text = "".join(lines[s_start - 1:s_end])
                low_q = sym["qualname"].lower()
                low_b = body_text.lower()
                sc = 0.2 if sym["kind"] == "function" else 0.05
                for term in query_terms:
                    if term in low_q:
                        sc += 2.0
                    if term in low_b:
                        sc += 0.5
                scored_syms.append((sc, sym))

            scored_syms.sort(key=lambda item: (item[0], -(item[1]["end_line"] - item[1]["start_line"])), reverse=True)
            covered_ranges: List[Tuple[int, int]] = []

            for sym_score, sym in scored_syms:
                if used_tokens >= context_budget:
                    break
                s_start = max(1, int(sym["start_line"]))
                s_end = min(len(lines), int(sym["end_line"]))
                # Skip outer class if its functions are already covered or if it overlaps heavily
                if any(cs <= s_start and s_end <= ce for cs, ce in covered_ranges):
                    continue
                # Cap individual block to 120 lines to avoid one giant class eating the whole budget
                capped_end = min(s_end, s_start + 119)
                snippet_lines = [f"{ln_no:4d} | {lines[ln_no - 1]}" for ln_no in range(s_start, capped_end + 1)]
                code_text = "".join(snippet_lines)
                if capped_end < s_end:
                    code_text += f"\n... ({s_end - capped_end} lines omitted)\n"
                tok = max(1, len(code_text) // 4)
                if used_tokens + tok > context_budget:
                    continue
                covered_ranges.append((s_start, capped_end))
                used_tokens += tok
                selected_functions.append({
                    "path": rel_p,
                    "qualname": sym["qualname"],
                    "kind": sym["kind"],
                    "start_line": s_start,
                    "end_line": capped_end,
                    "tokens": tok,
                    "reasons": file_reasons,
                    "code": code_text,
                })
                sf_entry = selected_files_map.setdefault(rel_p, {
                    "path": rel_p,
                    "score": rf.get("score", 0.0),
                    "reasons": file_reasons,
                    "functions": [],
                })
                sf_entry["functions"].append({
                    "qualname": sym["qualname"],
                    "kind": sym["kind"],
                    "start_line": s_start,
                    "end_line": capped_end,
                    "tokens": tok,
                })
        else:
            snippet = (rf.get("snippet") or "".join(lines[:60])).strip()
            if not snippet:
                continue
            tok = max(1, len(snippet) // 4)
            if used_tokens + tok > context_budget:
                remaining_chars = (context_budget - used_tokens) * 4
                if remaining_chars < 120:
                    continue
                snippet = snippet[:remaining_chars]
                tok = max(1, len(snippet) // 4)
            used_tokens += tok
            selected_functions.append({
                "path": rel_p,
                "qualname": "<module>",
                "kind": "snippet",
                "start_line": 1,
                "end_line": min(len(lines), 60),
                "tokens": tok,
                "reasons": file_reasons,
                "code": snippet,
            })
            selected_files_map.setdefault(rel_p, {
                "path": rel_p,
                "score": rf.get("score", 0.0),
                "reasons": file_reasons,
                "functions": [{"qualname": "<module>", "kind": "snippet", "start_line": 1, "end_line": min(len(lines), 60), "tokens": tok}],
            })

    return {
        "selected_functions": selected_functions,
        "selected_files": list(selected_files_map.values()),
        "budget_info": {
            "num_ctx": num_ctx,
            "reserved_tokens": reserved,
            "context_budget_tokens": context_budget,
            "used_tokens": used_tokens,
        },
    }
