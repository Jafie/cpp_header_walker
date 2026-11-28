"""Include scanning, include resolution and dependency-graph construction.

This module has no GUI dependency, so it can be reused from scripts or tests.

Overview
--------
* :class:`IncludeParser` extracts ``#include`` directives from a file (cached
  by modification time, thread-safe).
* :class:`IncludeResolver` maps an include directive to a file on disk, the way
  a compiler does: quoted includes are searched next to the including file
  first, then every include directory is searched in order.
* :class:`DependencyAnalyzer` ties both together and builds
  :class:`GraphResult` objects: *dependencies* (what a file includes,
  transitively) and *dependers* (who includes a file, transitively, inside a
  :class:`ProjectIndex`).

Preprocessing (see :mod:`cpp_header_walker.preprocessor`), when enabled:

* **Dependencies** walk the translation unit like a compiler: macros defined
  by a header are visible in the headers included after it, include guards
  and ``#pragma once`` are honoured, and undefined macros evaluate to 0.
* **Dependers** analyse each project file on its own, so a condition that
  depends on a macro neither the defines nor the file itself define keeps all
  its branches (nothing is hidden because of a macro defined elsewhere).

When disabled, every ``#include`` counts, whatever the conditions around it.
"""
from __future__ import annotations

import os
import stat
import threading
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .command_parser import SOURCE_EXTENSIONS
from .preprocessor import (UNDEFINED, FileDirectives, Include, MacroTable, build_macro_table,
                           computed_include, parse_directives, parse_includes, run_directives)
from .security import MAX_SOURCE_BYTES, is_network_path, is_regular_file

# Include and parse_includes are re-exported: they used to live in this module.

HEADER_EXTENSIONS = {".h", ".hh", ".hpp", ".hxx", ".h++", ".inl", ".ipp", ".tpp", ".tcc", ".inc"}
SCAN_EXTENSIONS = SOURCE_EXTENSIONS | HEADER_EXTENSIONS
SKIPPED_DIRS = {".git", ".svn", ".hg", ".vs", ".vscode", ".idea", "node_modules", "__pycache__"}

#: Hard cap on the number of nodes of one graph, to keep the UI responsive.
DEFAULT_MAX_NODES = 2500
#: Hard cap on file visits while walking a translation unit (files without
#: include guards can be included many times).
DEFAULT_MAX_VISITS = 20000
#: Maximum include nesting, like a compiler's limit.
MAX_INCLUDE_DEPTH = 200

DEPENDENCIES = "dependencies"
DEPENDERS = "dependers"

ProgressCallback = Callable[[str], None]


class Cancelled(Exception):
    """Raised by a long operation after :meth:`DependencyAnalyzer.cancel` was called."""


def file_id(path: str) -> str:
    """Canonical identity of a file: absolute, normalized, case-folded on Windows."""
    return os.path.normcase(os.path.abspath(path))


def is_source_file(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in SOURCE_EXTENSIONS


# --------------------------------------------------------------------------- parsing

class IncludeParser:
    """Thread-safe, mtime-based cache of the preprocessor directives of files.

    Parsing is context-free (it does not depend on defines), so the cache
    stays valid when the defines or include paths change.
    """

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, int, FileDirectives]] = {}
        self._lock = threading.Lock()

    def directives(self, path: str) -> FileDirectives:
        """Directives of ``path`` (empty if it cannot be read).

        Only regular files up to :data:`~cpp_header_walker.security.MAX_SOURCE_BYTES` are
        read: a FIFO or device named ``x.h`` would block, a huge file would
        exhaust memory.
        """
        key = file_id(path)
        try:
            st = os.stat(path)
        except (OSError, ValueError):
            return FileDirectives()
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SOURCE_BYTES:
            return FileDirectives()
        with self._lock:
            cached = self._cache.get(key)
        if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
            return cached[2]
        try:
            with open(path, "rb") as fh:
                # bounded by the size checked above (read(n) preallocates n bytes, so not MAX)
                text = fh.read(st.st_size + 1).decode("utf-8", errors="replace")
        except (OSError, ValueError):
            return FileDirectives()
        fd = parse_directives(text)
        with self._lock:
            self._cache[key] = (st.st_mtime, st.st_size, fd)
        return fd

    def includes(self, path: str) -> list[Include]:
        """Every literal include of ``path``, whatever the conditions around it."""
        return self.directives(path).includes

# --------------------------------------------------------------------------- resolution

class IncludeResolver:
    """Resolve include directives to files, like a compiler would.

    * ``#include "x.h"``: directory of the including file, then the include paths.
    * ``#include <x.h>``: the include paths only.

    Lookups are memoized, which matters on large projects where the same
    headers are included thousands of times.
    """

    def __init__(self, include_paths: Iterable[str] = ()) -> None:
        self.include_paths = [os.path.abspath(p) for p in include_paths if p]
        self._search_cache: dict[str, str | None] = {}
        self._local_cache: dict[tuple[str, str], str | None] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _existing(path: str) -> str | None:
        return os.path.normpath(path) if is_regular_file(path) else None

    def resolve(self, include: Include, includer: str) -> str | None:
        """Path of the file designated by ``include`` in ``includer``, or ``None``.

        An include naming a network path (``#include "\\\\host\\share\\x.h"``) is never
        resolved: checking it would contact that host (see :mod:`cpp_header_walker.security`).
        Network include *directories* configured by the user are searched normally.
        """
        if is_network_path(include.name):
            return None
        if os.path.isabs(include.name):
            return self._existing(include.name)
        if not include.angled:
            key = (os.path.dirname(file_id(includer)), include.name)
            with self._lock:
                found = self._local_cache.get(key, False)
            if found is False:
                found = self._existing(os.path.join(os.path.dirname(includer), include.name))
                with self._lock:
                    self._local_cache[key] = found
            if found:
                return found
        with self._lock:
            found = self._search_cache.get(include.name, False)
        if found is False:
            found = None
            for directory in self.include_paths:
                found = self._existing(os.path.join(directory, include.name))
                if found:
                    break
            with self._lock:
                self._search_cache[include.name] = found
        return found


# --------------------------------------------------------------------------- graph model

@dataclass
class Node:
    """A file (or an unresolved include) in a dependency graph."""

    id: str
    label: str
    path: str | None = None          #: ``None`` for unresolved includes
    in_project: bool | None = None   #: ``None`` when no project is indexed

    @property
    def resolved(self) -> bool:
        return self.path is not None


@dataclass
class GraphResult:
    """A graph rooted at one file, explored breadth-first up to a depth.

    ``edges`` always mean *includer → included*, whatever ``mode`` is.
    ``depth`` is the BFS distance from the root in the explored direction.
    ``truncated`` holds nodes that have more neighbours than shown (depth or
    node limit reached).
    """

    root: str
    mode: str
    nodes: dict[str, Node] = field(default_factory=dict)
    edges: list[tuple[str, str]] = field(default_factory=list)
    depth: dict[str, int] = field(default_factory=dict)
    truncated: set[str] = field(default_factory=set)
    node_limit_reached: bool = False
    #: Includes found active while preprocessing the translation unit, per
    #: file (dependencies mode with preprocessing only).
    active_includes: dict[str, list[tuple[Include, str | None]]] = field(default_factory=dict)
    #: The translation-unit walk hit the visit or nesting limit (graph incomplete).
    preprocess_truncated: bool = False

    def tree_edges(self) -> list[tuple[str, str]]:
        """Edges oriented away from the root (parent → child) for layout."""
        if self.mode == DEPENDENCIES:
            return list(self.edges)
        return [(dst, src) for src, dst in self.edges]

    def path_from_root(self, nid: str) -> list[str]:
        """A shortest path of nodes from the root to ``nid`` (BFS tree), root first."""
        parent: dict[str, str] = {}
        for p, c in self.tree_edges():
            if c not in parent and self.depth.get(c) == self.depth.get(p, -2) + 1:
                parent[c] = p
        chain = [nid]
        while chain[-1] != self.root and chain[-1] in parent:
            chain.append(parent[chain[-1]])
        return list(reversed(chain)) if chain[-1] == self.root else [nid]

    def include_chain(self, nid: str) -> list[str]:
        """Why ``nid`` is in the graph: the include chain, includer first.

        Dependencies: root › … › nid. Dependers: nid › … › root.
        """
        chain = self.path_from_root(nid)
        return chain if self.mode == DEPENDENCIES else list(reversed(chain))


def find_cycle_edges(edges: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    """Edges that belong to an include cycle.

    An edge is in a cycle when both ends are in the same strongly connected
    component (iterative Tarjan algorithm, linear in the graph size).
    """
    edges = list(edges)
    graph: dict[str, list[str]] = {}
    for a, b in edges:
        graph.setdefault(a, []).append(b)
        graph.setdefault(b, [])
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    component: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    counter = components = 0
    for start in graph:
        if start in index:
            continue
        index[start] = low[start] = counter
        counter += 1
        stack.append(start)
        on_stack.add(start)
        work = [(start, iter(graph[start]))]
        while work:
            node, children = work[-1]
            descended = False
            for child in children:
                if child not in index:
                    index[child] = low[child] = counter
                    counter += 1
                    stack.append(child)
                    on_stack.add(child)
                    work.append((child, iter(graph[child])))
                    descended = True
                    break
                if child in on_stack:
                    low[node] = min(low[node], index[child])
            if descended:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component[member] = components
                    if member == node:
                        break
                components += 1
    sizes = Counter(component.values())
    return {(a, b) for a, b in edges
            if component[a] == component[b] and (a == b or sizes[component[a]] > 1)}


def unresolved_id(include: Include) -> str:
    return "unresolved:" + include.spelling()


# --------------------------------------------------------------------------- project index

@dataclass
class ProjectIndex:
    """Forward and reverse include maps of every C/C++ file under a folder."""

    root: str
    files: dict[str, str] = field(default_factory=dict)           #: id -> path (project files)
    paths: dict[str, str] = field(default_factory=dict)           #: id -> path (all known files)
    forward: dict[str, list[str]] = field(default_factory=dict)   #: includer -> included ids
    reverse: dict[str, set[str]] = field(default_factory=dict)    #: included -> includer ids
    unresolved: int = 0                                           #: includes left unresolved

    def dependers_of(self, fid: str) -> set[str]:
        return self.reverse.get(fid, set())

    def contains(self, fid: str) -> bool:
        return fid in self.files


def iter_project_files(root: str) -> Iterable[str]:
    """Yield every C/C++ source or header below ``root`` (VCS/IDE folders skipped)."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIPPED_DIRS)
        for name in sorted(filenames):
            if os.path.splitext(name)[1].lower() in SCAN_EXTENSIONS:
                yield os.path.join(dirpath, name)


class _SuffixMatcher:
    """Fallback resolution: match ``foo/bar.h`` against project files ending with it.

    Project files are often compiled with include paths that differ from the
    ones configured in the UI; this heuristic keeps the dependers view useful.
    When several files match, the one sharing the longest directory prefix with
    the including file wins.
    """

    def __init__(self, files: dict[str, str]) -> None:
        self._by_name: dict[str, list[tuple[str, str]]] = {}
        for fid, path in files.items():
            slashed = fid.replace("\\", "/").lower()
            self._by_name.setdefault(os.path.basename(slashed), []).append((fid, slashed))

    def match(self, include: Include, includer_id: str) -> str | None:
        name = os.path.normpath(include.name).replace("\\", "/").lower().lstrip("./")
        candidates = [fid for fid, slashed in self._by_name.get(os.path.basename(name), ())
                      if slashed.endswith("/" + name)]
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        return max(candidates, key=lambda fid: len(os.path.commonprefix([fid, includer_id])))


# --------------------------------------------------------------------------- analyzer

class DependencyAnalyzer:
    """Build dependency and depender graphs.

    The analyzer is the single entry point used by the GUI. It keeps the
    include-parsing cache across calls, so successive explorations of the same
    code base are fast.
    """

    def __init__(self, include_paths: Iterable[str] = (), defines: Iterable[str] = (), preprocess: bool = True,
                 max_nodes: int = DEFAULT_MAX_NODES, max_visits: int = DEFAULT_MAX_VISITS) -> None:
        """
        :param include_paths: directories searched for includes, in order.
        :param defines: macros, as for the compiler's ``-D``: ``NAME``,
            ``NAME=VALUE`` or ``NAME(args)=VALUE``.
        :param preprocess: evaluate ``#if``/``#ifdef``... with the defines; when
            ``False`` every include counts.
        """
        self.parser = IncludeParser()
        self.resolver = IncludeResolver(include_paths)
        self.max_nodes = max_nodes
        self.max_visits = max_visits
        self.project: ProjectIndex | None = None
        self.defines: list[str] = []
        self.macros: MacroTable = {}
        self.preprocess = preprocess
        self._cancel = threading.Event()
        self.set_defines(defines)

    # -- cancellation ----------------------------------------------------------
    def cancel(self) -> None:
        """Ask the running operation (in another thread) to stop with :class:`Cancelled`."""
        self._cancel.set()

    def reset_cancel(self) -> None:
        """Clear a previous cancellation request; call before starting an operation."""
        self._cancel.clear()

    def check_cancel(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()

    # -- configuration -------------------------------------------------------
    def set_include_paths(self, include_paths: Iterable[str]) -> bool:
        """Replace the include paths. Returns ``True`` if they changed.

        A change invalidates the project index, whose edges depend on them.
        """
        new = [os.path.abspath(p) for p in include_paths if p]
        if new == self.resolver.include_paths:
            return False
        self.resolver = IncludeResolver(new)
        self.project = None
        return True

    def set_defines(self, defines: Iterable[str], preprocess: bool | None = None) -> bool:
        """Replace the defines (and optionally the preprocessing switch).

        Returns ``True`` if anything changed; a change invalidates the project
        index, whose edges depend on it.

        :raises ValueError: if a define is malformed (nothing is changed then).
        """
        new = [d.strip() for d in defines if d.strip()]
        preprocess = self.preprocess if preprocess is None else preprocess
        macros = build_macro_table(new)
        if new == self.defines and preprocess == self.preprocess:
            return False
        self.defines, self.macros, self.preprocess = new, macros, preprocess
        self.project = None
        return True

    # -- primitives ----------------------------------------------------------
    def direct_includes(self, path: str) -> list[tuple[Include, str | None]]:
        """Includes of ``path`` with their resolved paths (or ``None``), file analysed on its own.

        With preprocessing, the conditions are evaluated with the defines and
        the file's own ``#define``s, conservatively (see :mod:`cpp_header_walker.preprocessor`).
        """
        if not self.preprocess:
            return [(inc, self.resolver.resolve(inc, path)) for inc in self.parser.includes(path)]
        macros = dict(self.macros)
        found = []
        for d, _ in run_directives(self.parser.directives(path), macros, strict=False,
                                   has_include=self._has_include(path)):
            if d.kind != "include":
                continue
            inc = computed_include(d, macros)
            if inc:
                found.append((inc, self.resolver.resolve(inc, path)))
        return found

    def _has_include(self, includer: str) -> Callable[[Include], bool]:
        return lambda inc: self.resolver.resolve(inc, includer) is not None

    def inactive_includes(self, path: str, active: Iterable[tuple[Include, str | None]]) -> list[Include]:
        """Literal includes of ``path`` that are not in ``active`` (excluded by conditions)."""
        lines = {inc.line for inc, _ in active}
        return [inc for inc in self.parser.includes(path) if inc.line not in lines]

    def _make_node(self, fid: str, path: str | None, label: str) -> Node:
        in_project = self.project.contains(fid) if self.project else None
        return Node(fid, label, path, in_project)

    # -- dependencies ----------------------------------------------------------
    def dependencies(self, root_path: str, max_depth: int = 0, show_unresolved: bool = True) -> GraphResult:
        """Files included by ``root_path``, transitively.

        :param max_depth: maximum BFS depth (``0`` = unlimited).
        :param show_unresolved: keep includes that could not be resolved
            (typically system / standard headers) as leaf nodes.
        """
        root_id = file_id(root_path)
        result = GraphResult(root_id, DEPENDENCIES)
        result.nodes[root_id] = self._make_node(root_id, os.path.normpath(root_path), os.path.basename(root_path))
        result.depth[root_id] = 0
        if self.preprocess:
            walker = _TranslationUnitWalker(self)
            result.active_includes = walker.walk(root_path)
            result.preprocess_truncated = walker.truncated

            def includes_of(fid: str, path: str) -> list[tuple[Include, str | None]]:
                return result.active_includes.get(fid, [])
        else:
            def includes_of(fid: str, path: str) -> list[tuple[Include, str | None]]:
                return self.direct_includes(path)
        seen_edges: set[tuple[str, str]] = set()
        queue = deque([root_id])
        while queue:
            self.check_cancel()
            cur = queue.popleft()
            node = result.nodes[cur]
            if not node.resolved:
                continue
            children = [(inc, p) for inc, p in includes_of(cur, node.path) if p or show_unresolved]
            if not children:
                continue
            d = result.depth[cur]
            if (max_depth and d >= max_depth) or result.node_limit_reached:
                result.truncated.add(cur)
                continue
            for inc, path in children:
                if path is None:
                    cid, label = unresolved_id(inc), inc.spelling()
                else:
                    cid, label = file_id(path), os.path.basename(path)
                if cid not in result.nodes:
                    if len(result.nodes) >= self.max_nodes:
                        result.node_limit_reached = True
                        result.truncated.add(cur)
                        break
                    result.nodes[cid] = self._make_node(cid, path, label)
                    result.depth[cid] = d + 1
                    queue.append(cid)
                if (cur, cid) not in seen_edges:
                    seen_edges.add((cur, cid))
                    result.edges.append((cur, cid))
        return result

    # -- project / dependers -------------------------------------------------
    def build_project_index(self, root: str, fuzzy: bool = True,
                            progress: ProgressCallback | None = None) -> ProjectIndex:
        """Scan every C/C++ file under ``root`` and build the reverse include map.

        :param fuzzy: resolve includes the include paths cannot find by
            matching their path suffix against project files.
        :param progress: optional callback receiving human-readable messages.
        :raises Cancelled: if :meth:`cancel` is called meanwhile (the previous
            index, if any, is kept).
        """
        root = os.path.abspath(root)
        index = ProjectIndex(root)
        for path in iter_project_files(root):
            fid = file_id(path)
            index.files[fid] = path
            index.paths[fid] = path
        matcher = _SuffixMatcher(index.files) if fuzzy else None
        total = len(index.files)
        for i, (fid, path) in enumerate(index.files.items(), 1):
            self.check_cancel()
            if progress and (i % 200 == 0 or i == total):
                progress(f"Indexing project: {i}/{total} files")
            targets: list[str] = []
            for inc, resolved in self.direct_includes(path):
                tid = file_id(resolved) if resolved else (matcher.match(inc, fid) if matcher else None)
                if tid is None:
                    index.unresolved += 1
                    continue
                if resolved:
                    index.paths.setdefault(tid, resolved)
                if tid not in targets:
                    targets.append(tid)
                    index.reverse.setdefault(tid, set()).add(fid)
            index.forward[fid] = targets
        self.project = index
        return index

    def dependers(self, root_path: str, max_depth: int = 0) -> GraphResult:
        """Project files including ``root_path``, transitively.

        Requires :meth:`build_project_index` to have been called.
        """
        if self.project is None:
            raise RuntimeError("No project indexed: call build_project_index() first")
        index = self.project
        root_id = file_id(root_path)
        result = GraphResult(root_id, DEPENDERS)
        result.nodes[root_id] = self._make_node(root_id, os.path.normpath(root_path), os.path.basename(root_path))
        result.depth[root_id] = 0
        queue = deque([root_id])
        while queue:
            self.check_cancel()
            cur = queue.popleft()
            parents = sorted(index.dependers_of(cur), key=lambda f: os.path.basename(f))
            if not parents:
                continue
            d = result.depth[cur]
            if (max_depth and d >= max_depth) or result.node_limit_reached:
                result.truncated.add(cur)
                continue
            for pid in parents:
                if pid not in result.nodes:
                    if len(result.nodes) >= self.max_nodes:
                        result.node_limit_reached = True
                        result.truncated.add(cur)
                        break
                    path = index.paths[pid]
                    result.nodes[pid] = self._make_node(pid, path, os.path.basename(path))
                    result.depth[pid] = d + 1
                    queue.append(pid)
                result.edges.append((pid, cur))
        return result


# --------------------------------------------------------------------------- translation unit

class _TranslationUnitWalker:
    """Preprocess a translation unit depth-first, the way a compiler does.

    The macro table flows through the includes in order, ``#pragma once`` and
    include guards are honoured, and undefined macros evaluate to 0. The
    result maps every processed file to its active includes; a file included
    several times in different contexts gets the union of its active includes.
    """

    def __init__(self, analyzer: DependencyAnalyzer) -> None:
        self.analyzer = analyzer
        self.macros: MacroTable = dict(analyzer.macros)
        self.once: set[str] = set()
        self.stack: set[str] = set()
        self.visits = 0
        self.truncated = False
        self.includes: dict[str, dict[int, tuple[Include, str | None]]] = {}

    def walk(self, root_path: str) -> dict[str, list[tuple[Include, str | None]]]:
        self._visit(root_path, file_id(root_path))
        return {fid: list(found.values()) for fid, found in self.includes.items()}

    def _visit(self, path: str, fid: str) -> None:
        if fid in self.once or fid in self.stack:
            return  # #pragma once, or recursive include without guard
        if len(self.stack) >= MAX_INCLUDE_DEPTH:
            self.truncated = True  # a compiler would stop with "#include nested too deeply"
            return
        fd = self.analyzer.parser.directives(path)
        if fd.guard and self.macros.get(fd.guard, UNDEFINED) is not UNDEFINED:
            return  # include guard already defined: the whole file is skipped
        if self.visits >= self.analyzer.max_visits:
            self.truncated = True
            return
        self.visits += 1
        self.analyzer.check_cancel()
        found = self.includes.setdefault(fid, {})
        resolver = self.analyzer.resolver
        self.stack.add(fid)
        try:
            for d, _ in run_directives(fd, self.macros, strict=True, has_include=self.analyzer._has_include(path)):
                if d.kind == "pragma_once":
                    self.once.add(fid)
                    continue
                inc = computed_include(d, self.macros)
                if inc is None:
                    continue
                target = resolver.resolve(inc, path)
                found.setdefault(d.line, (inc, target))
                if target:
                    self._visit(target, file_id(target))
        finally:
            self.stack.discard(fid)


# --------------------------------------------------------------------------- export

def to_dot(result: GraphResult) -> str:
    """Graphviz DOT representation of a graph (edges: includer -> included)."""
    ids = {nid: f"n{i}" for i, nid in enumerate(result.nodes)}

    def esc(s: str) -> str:
        s = s.replace("\\", "\\\\").replace('"', '\\"')
        return "".join(c if c >= " " else f"\\x{ord(c):02x}" for c in s)  # no raw control characters

    lines = ["digraph includes {", "  rankdir=LR;", '  node [shape=box, fontname="Segoe UI", fontsize=10];']
    for nid, node in result.nodes.items():
        attrs = [f'label="{esc(node.label)}"']
        if node.path:
            attrs.append(f'tooltip="{esc(node.path)}"')
        if nid == result.root:
            attrs.append("style=filled, fillcolor=\"#2b6cb0\", fontcolor=white")
        elif not node.resolved:
            attrs.append("style=dashed, color=\"#d69e2e\"")
        lines.append(f"  {ids[nid]} [{', '.join(attrs)}];")
    for src, dst in result.edges:
        lines.append(f"  {ids[src]} -> {ids[dst]};")
    lines.append("}")
    return "\n".join(lines) + "\n"
