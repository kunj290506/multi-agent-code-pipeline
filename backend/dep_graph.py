# backend/dep_graph.py
"""Tree-sitter based Python dependency graph: files, classes, functions, imports, and calls."""

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import tree_sitter_python as tspython
from tree_sitter import Language, Node, Parser

PY_LANGUAGE = Language(tspython.language())
IGNORED_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env",
    "dist", "build", "out", "target", ".next", ".nuxt", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".tox", ".eggs", "qdrant_local",
}


@dataclass
class SymbolInfo:
    name: str
    qualname: str
    kind: str  # "class" or "function"
    file_path: str
    start_line: int
    end_line: int


@dataclass
class FileNode:
    path: str
    classes: List[SymbolInfo] = field(default_factory=list)
    functions: List[SymbolInfo] = field(default_factory=list)
    imports: List[str] = field(default_factory=list)          # raw module/symbol names
    resolved_imports: Set[str] = field(default_factory=set) # workspace-relative .py paths
    calls: List[Tuple[str, str]] = field(default_factory=list)  # (caller_qualname, callee_name)


@dataclass
class DependencyGraph:
    workspace_root: str
    files: Dict[str, FileNode] = field(default_factory=dict)
    file_edges: Dict[str, Set[str]] = field(default_factory=dict)          # file -> dependencies
    reverse_file_edges: Dict[str, Set[str]] = field(default_factory=dict)  # file -> dependents
    symbol_to_files: Dict[str, Set[str]] = field(default_factory=dict)     # symbol -> files defining it
    call_edges: List[Dict[str, str]] = field(default_factory=list)

    def neighbors(self, file_path: str, hops: int = 1) -> Set[str]:
        """Return files reachable within `hops` along outgoing or incoming dependency edges."""
        norm = file_path.replace("\\", "/")
        visited: Set[str] = {norm}
        frontier: Set[str] = {norm}
        for _ in range(max(0, hops)):
            next_frontier: Set[str] = set()
            for f in frontier:
                next_frontier |= self.file_edges.get(f, set())
                next_frontier |= self.reverse_file_edges.get(f, set())
            next_frontier -= visited
            visited |= next_frontier
            frontier = next_frontier
            if not frontier:
                break
        visited.discard(norm)
        return visited

    def affected_files(self, changed_files: List[str], max_hops: int = 2) -> List[str]:
        """Predict files possibly affected by changes to `changed_files` via reverse edges."""
        seeds = {f.replace("\\", "/") for f in changed_files}
        visited: Set[str] = set(seeds)
        frontier: Set[str] = set(seeds)
        affected: List[str] = []
        for _ in range(max(1, max_hops)):
            next_frontier: Set[str] = set()
            for f in frontier:
                for dep in sorted(self.reverse_file_edges.get(f, set())):
                    if dep not in visited:
                        visited.add(dep)
                        next_frontier.add(dep)
                        affected.append(dep)
            frontier = next_frontier
            if not frontier:
                break
        return affected

    def to_dict(self) -> Dict[str, Any]:
        return {
            "files": {
                path: {
                    "classes": [s.qualname for s in fn.classes],
                    "functions": [s.qualname for s in fn.functions],
                    "imports": fn.imports,
                    "resolved_imports": sorted(fn.resolved_imports),
                    "calls": [{"caller": c, "callee": t} for c, t in fn.calls],
                }
                for path, fn in sorted(self.files.items())
            },
            "file_edges": {k: sorted(v) for k, v in sorted(self.file_edges.items()) if v},
            "reverse_file_edges": {k: sorted(v) for k, v in sorted(self.reverse_file_edges.items()) if v},
            "call_edges": self.call_edges,
        }


def _node_text(node: Optional[Node], src_bytes: bytes) -> str:
    if node is None:
        return ""
    return src_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _resolve_module_to_file(
    module_name: str,
    current_rel: str,
    known_files: Set[str],
    level: int = 0,
) -> Optional[str]:
    """Resolve a Python module/package name to a workspace-relative .py file path if present."""
    clean = module_name.strip(".")
    if level > 0:
        cur_parts = Path(current_rel).parent.parts
        up = max(0, level - 1)
        base_parts = cur_parts[:-up] if up > 0 and up <= len(cur_parts) else cur_parts
        rel_parts = list(base_parts) + ([p for p in clean.split(".") if p] if clean else [])
        cand_base = "/".join(rel_parts)
    else:
        cand_base = clean.replace(".", "/")

    if not cand_base:
        return None

    for candidate in (f"{cand_base}.py", f"{cand_base}/__init__.py"):
        if candidate in known_files:
            return candidate
    return None


def _parse_python_file(rel_path: str, src_bytes: bytes, known_files: Set[str]) -> FileNode:
    parser = Parser(PY_LANGUAGE)
    tree = parser.parse(src_bytes)
    fn = FileNode(path=rel_path)

    def walk(node: Node, class_stack: List[str], func_stack: List[str]) -> None:
        ntype = node.type

        if ntype == "class_definition":
            name_node = node.child_by_field_name("name")
            cname = _node_text(name_node, src_bytes)
            if cname:
                qual = ".".join(class_stack + [cname])
                fn.classes.append(
                    SymbolInfo(
                        name=cname,
                        qualname=qual,
                        kind="class",
                        file_path=rel_path,
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                    )
                )
                for child in node.children:
                    walk(child, class_stack + [cname], func_stack)
                return

        elif ntype == "function_definition":
            name_node = node.child_by_field_name("name")
            fname = _node_text(name_node, src_bytes)
            if fname:
                prefix = class_stack + func_stack
                qual = ".".join(prefix + [fname])
                fn.functions.append(
                    SymbolInfo(
                        name=fname,
                        qualname=qual,
                        kind="function",
                        file_path=rel_path,
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                    )
                )
                for child in node.children:
                    walk(child, class_stack, func_stack + [fname])
                return

        elif ntype == "import_statement":
            raw = _node_text(node, src_bytes)
            for part in raw.replace("import", "", 1).split(","):
                mod = part.strip().split(" as ")[0].strip()
                if mod:
                    fn.imports.append(mod)
                    resolved = _resolve_module_to_file(mod, rel_path, known_files)
                    if resolved and resolved != rel_path:
                        fn.resolved_imports.add(resolved)

        elif ntype == "import_from_statement":
            mod_node = node.child_by_field_name("module_name")
            raw_mod = _node_text(mod_node, src_bytes)
            raw_stmt = _node_text(node, src_bytes)
            level = 0
            after_from = raw_stmt.split("from", 1)[-1].lstrip()
            while level < len(after_from) and after_from[level] == ".":
                level += 1
            if raw_mod:
                fn.imports.append(raw_mod)
                resolved = _resolve_module_to_file(raw_mod, rel_path, known_files, level=level)
                if resolved and resolved != rel_path:
                    fn.resolved_imports.add(resolved)
            # Also try resolving imported submodules (e.g. from pkg import submod)
            if " import " in raw_stmt:
                imported_part = raw_stmt.split(" import ", 1)[1]
                for item in imported_part.strip("() \n").split(","):
                    sym = item.strip().split(" as ")[0].strip()
                    if sym and sym != "*":
                        sub_mod = f"{raw_mod}.{sym}" if raw_mod else sym
                        resolved_sub = _resolve_module_to_file(sub_mod, rel_path, known_files, level=level)
                        if resolved_sub and resolved_sub != rel_path:
                            fn.resolved_imports.add(resolved_sub)

        elif ntype == "call":
            func_node = node.child_by_field_name("function")
            callee = _node_text(func_node, src_bytes).strip()
            if callee:
                caller_qual = ".".join(class_stack + func_stack) if (class_stack or func_stack) else "<module>"
                fn.calls.append((caller_qual, callee))

        for child in node.children:
            walk(child, class_stack, func_stack)

    walk(tree.root_node, [], [])
    return fn


def build_dependency_graph(workspace_root: str) -> DependencyGraph:
    """Scan all Python files in workspace_root and build a Tree-sitter dependency graph."""
    ws_real = os.path.realpath(workspace_root)
    graph = DependencyGraph(workspace_root=ws_real)
    if not os.path.isdir(ws_real):
        return graph

    py_files: List[Tuple[str, str]] = []
    for root, dirs, files in os.walk(ws_real):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
        for f in files:
            if f.endswith(".py"):
                abs_p = os.path.join(root, f)
                rel_p = os.path.relpath(abs_p, ws_real).replace("\\", "/")
                py_files.append((rel_p, abs_p))

    known_files = {rel for rel, _ in py_files}
    for rel_p, abs_p in sorted(py_files):
        try:
            with open(abs_p, "rb") as fh:
                src_bytes = fh.read()
        except Exception:
            continue
        fnode = _parse_python_file(rel_p, src_bytes, known_files)
        graph.files[rel_p] = fnode
        graph.file_edges.setdefault(rel_p, set())
        graph.reverse_file_edges.setdefault(rel_p, set())

        for sym in fnode.classes + fnode.functions:
            graph.symbol_to_files.setdefault(sym.name, set()).add(rel_p)
            graph.symbol_to_files.setdefault(sym.qualname, set()).add(rel_p)

    # Wire import edges + cross-file call edges
    for rel_p, fnode in graph.files.items():
        for imp_file in fnode.resolved_imports:
            graph.file_edges.setdefault(rel_p, set()).add(imp_file)
            graph.reverse_file_edges.setdefault(imp_file, set()).add(rel_p)

        for caller_qual, callee in fnode.calls:
            short_name = callee.split(".")[-1]
            targets = graph.symbol_to_files.get(callee) or graph.symbol_to_files.get(short_name) or set()
            for tgt_file in sorted(targets):
                if tgt_file != rel_p:
                    # Only link cross-file calls if imported or unambiguous
                    if tgt_file in fnode.resolved_imports or len(targets) == 1:
                        graph.file_edges.setdefault(rel_p, set()).add(tgt_file)
                        graph.reverse_file_edges.setdefault(tgt_file, set()).add(rel_p)
                        graph.call_edges.append({
                            "caller_file": rel_p,
                            "caller": caller_qual,
                            "callee": callee,
                            "target_file": tgt_file,
                        })

    return graph


def sync_dependency_graph_to_sqlite(
    workspace_root: str,
    db_path: str,
    changed_py_files: Optional[Set[str]] = None,
) -> DependencyGraph:
    """
    Build or incrementally update the Tree-sitter Python map in SQLite.
    When `changed_py_files` is provided, only those Python files have their SQLite map rows rewritten.
    """
    from store import upsert_project_map_entries

    graph = build_dependency_graph(workspace_root)
    call_edges_by_file: Dict[str, List[Dict[str, str]]] = {}
    for edge in graph.call_edges:
        call_edges_by_file.setdefault(edge["caller_file"], []).append({
            "caller_qualname": edge["caller"],
            "callee_name": edge["callee"],
            "target_file": edge["target_file"],
        })

    for rel_p, fnode in graph.files.items():
        if changed_py_files is not None and rel_p not in changed_py_files:
            continue
        symbols = [
            {
                "name": s.name,
                "qualname": s.qualname,
                "kind": s.kind,
                "start_line": s.start_line,
                "end_line": s.end_line,
            }
            for s in (fnode.classes + fnode.functions)
        ]
        imports = [
            {"raw_import": imp, "resolved_file": ""}
            for imp in fnode.imports
        ] + [
            {"raw_import": res, "resolved_file": res}
            for res in sorted(fnode.resolved_imports)
        ]
        calls = call_edges_by_file.get(rel_p) or [
            {"caller_qualname": caller, "callee_name": callee, "target_file": ""}
            for caller, callee in fnode.calls
        ]
        upsert_project_map_entries(
            workspace_path=workspace_root,
            file_path=rel_p,
            symbols=symbols,
            imports=imports,
            calls=calls,
            db_path=db_path,
        )

    return graph
