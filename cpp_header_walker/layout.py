"""Layered (left-to-right) layout of a :class:`~cpp_header_walker.scanner.GraphResult`.

Includers are always on the left of the files they include: in dependencies
mode the root is the leftmost column, in dependers mode it is the rightmost
one, so arrows always point to the right.

Each BFS depth becomes a column. Inside a column, nodes are ordered with the
barycenter heuristic (a few down/up sweeps) to limit edge crossings. The
algorithm is linear in the number of edges per sweep, so it scales to the
thousands of nodes a real include graph can have.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .scanner import DEPENDERS, GraphResult

NODE_HEIGHT = 24
NODE_PADDING_X = 10
COLUMN_GAP = 90
ROW_GAP = 8
SWEEPS = 3


@dataclass
class Box:
    """Node rectangle in world coordinates (``x``, ``y`` = top-left corner)."""

    x: float
    y: float
    w: float
    h: float

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2


def _order_by_barycenter(column: list[str], neighbours: dict[str, list[str]],
                         position: dict[str, int], labels: dict[str, str]) -> list[str]:
    def key(nid: str):
        ref = [position[n] for n in neighbours.get(nid, ()) if n in position]
        bary = sum(ref) / len(ref) if ref else position.get(nid, 0)
        return (bary, labels[nid].lower())
    return sorted(column, key=key)


def display_label(result: GraphResult, nid: str) -> str:
    """Label drawn for a node."""
    return result.nodes[nid].label


def compute_columns(result: GraphResult) -> list[list[str]]:
    """Group nodes by depth and order each column to reduce crossings."""
    max_depth = max(result.depth.values(), default=0)
    columns: list[list[str]] = [[] for _ in range(max_depth + 1)]
    for nid, d in result.depth.items():
        columns[d].append(nid)
    labels = {nid: n.label for nid, n in result.nodes.items()}

    parents: dict[str, list[str]] = {}
    children: dict[str, list[str]] = {}
    for p, c in result.tree_edges():
        if result.depth.get(p, -1) + 1 == result.depth.get(c, -2):  # only adjacent layers
            parents.setdefault(c, []).append(p)
            children.setdefault(p, []).append(c)

    for col in columns:
        col.sort(key=lambda n: labels[n].lower())
    position = {n: i for col in columns for i, n in enumerate(col)}

    def sweep(indices: range, neighbours: dict[str, list[str]]) -> None:
        for k in indices:
            columns[k] = _order_by_barycenter(columns[k], neighbours, position, labels)
            position.update({n: i for i, n in enumerate(columns[k])})

    for _ in range(SWEEPS):
        sweep(range(1, len(columns)), parents)
        sweep(range(len(columns) - 2, 0, -1), children)
    sweep(range(1, len(columns)), parents)
    return columns


def layout(result: GraphResult, text_width: Callable[[str], float], unit: float = 1.0) -> dict[str, Box]:
    """Compute a :class:`Box` for every node.

    :param text_width: measures a label in pixels at scale 1 (lets the GUI use
        real font metrics while tests use a stub).
    :param unit: size multiplier for heights and gaps (screen DPI / 96).
    """
    columns = compute_columns(result)
    node_h, row_gap = NODE_HEIGHT * unit, ROW_GAP * unit
    boxes: dict[str, Box] = {}
    x = 0.0
    for col in columns:
        widths = {n: text_width(display_label(result, n)) + 2 * NODE_PADDING_X * unit for n in col}
        col_w = max(widths.values(), default=0)
        height = len(col) * (node_h + row_gap) - row_gap
        y = -height / 2
        for n in col:
            boxes[n] = Box(x, y, widths[n], node_h)
            y += node_h + row_gap
        x += col_w + COLUMN_GAP * unit
    if result.mode == DEPENDERS:  # mirror: includers on the left, root on the right
        for box in boxes.values():
            box.x = -box.x - box.w
    return boxes
