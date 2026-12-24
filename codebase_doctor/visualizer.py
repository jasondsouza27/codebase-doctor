"""
Interactive dependency graphs as self-contained HTML (inline SVG and JavaScript,
no external requests).

Nodes are laid out in columns: whatever a file depends on is to its left, whatever
depends on it is to its right. Positions are computed here, so the same input
always gives the same picture; the page only handles pan, zoom, search and hover.

Names come from the analysed repository, which may be untrusted. They travel as
escaped JSON and are only ever inserted with textContent.
"""

import html
import json
from collections import Counter, defaultdict
from pathlib import Path
from string import Template
from typing import Any, Dict, Iterable, List, Sequence, Tuple, Union

import networkx as nx

from codebase_doctor.graph import CodeGraph
from codebase_doctor.models import ChangesetImpactReport, ImpactNode, ImpactReport, is_test_path
from codebase_doctor.repo_manager import RepoManager
from codebase_doctor.reporter import one_line

Node = Dict[str, Any]
Edge = Tuple[str, str]  # (dependent, dependency)

MAX_NODES = 60
BOX_W, BOX_H = 180, 42
ROW_GAP, COL_GAP, WRAP_GAP = 14, 90, 24
MAX_ROWS = 10  # a longer column wraps into several


class GraphVisualizer:
    """Renders impact and architecture graphs."""

    GROUPS = {  # group -> (colour, legend text)
        "changed": ("#ef4444", "Changed file"),
        "depth_1": ("#f97316", "Depends on it directly"),
        "depth_2_plus": ("#eab308", "Depends on it indirectly"),
        "context": ("#94a3b8", "Used by a changed file, not affected"),
    }
    LANGUAGE_COLORS = {
        "Python": "#38bdf8", "JavaScript": "#facc15", "TypeScript": "#818cf8", "C": "#fb923c",
        "C++": "#fb7185", "C/C++ Header": "#f9a8d4", "Arduino/C++": "#34d399", "Java": "#a3e635",
        "Go": "#22d3ee", "Rust": "#ef4444", "SQL": "#c084fc",
    }
    OTHER_LANGUAGE = "#94a3b8"

    @classmethod
    def generate_impact_graph_html(
        cls,
        graph: CodeGraph,
        report: Union[ImpactReport, ChangesetImpactReport],
        height: int = 580,
        max_nodes: int = MAX_NODES,
    ) -> str:
        """Changed files, the files that depend on them, and what they use."""
        is_changeset = isinstance(report, ChangesetImpactReport)
        changed = [f for f in (report.changed_files if is_changeset else [report.target_file]) if f]
        per_file = report.per_file_reports if is_changeset else {report.target_file: report}
        files = graph.file_level_graph
        nodes: Dict[str, Node] = {}

        def add(file: str, group: str, level: int, symbols: List[str]) -> None:
            nodes[file] = _node(graph, file, cls.GROUPS[group][0], level, group, symbols)
            nodes[file]["risks"] = [
                f"{r.severity.value}: {r.title}" + (f" (line {r.line_number})" if r.line_number else "")
                for r in report.detailed_risks if r.file_path == file
            ]

        for f in changed:
            rep = per_file.get(f)
            add(f, "changed", 1, rep.target_symbols if rep and not rep.whole_file else [])

        components: Dict[str, List[ImpactNode]] = defaultdict(list)
        for c in report.affected_components:
            components[c.file_path].append(c)
        distance = _distances(files, changed)
        for f in {**dict.fromkeys(report.affected_files), **components}:
            if f not in nodes:
                depth = min((c.depth for c in components[f]), default=distance.get(f, 1))
                add(f, "depth_1" if depth == 1 else "depth_2_plus", 1 + depth, [c.symbol_name for c in components[f]])

        for f in filter(files.has_node, changed):
            for used in files.successors(f):
                if used not in nodes and not _is_noise(used):
                    add(used, "context", 0, [])

        # Nearest to the change first, so a cap hides context and then the furthest dependents.
        ranked = sorted(nodes.values(), key=lambda n: (n["group"] == "context", n["level"], n["id"]))
        shown = {n["id"]: n for n in ranked[:max_nodes]}
        # Context is what the changed files use; other links to it would only add clutter.
        edges = [
            (a, b) for a, b in sorted(files.subgraph(shown).edges)
            if shown[b]["group"] != "context" or shown[a]["group"] == "changed"
        ]

        headings = {0: "Used by the change", 1: "Changed"}
        headings.update({n["level"]: f"Depth {n['level'] - 1}" for n in shown.values() if n["level"] > 1})
        present = {n["group"] for n in shown.values()}
        return _render(
            "Change impact", shown, edges, height, headings,
            legend=[entry for group, entry in cls.GROUPS.items() if group in present],
            note=_cap_note(len(shown), len(nodes), "files closest to the change"),
            empty="Nothing to show: no changed files.",
        )

    @classmethod
    def generate_architecture_graph_html(
        cls, graph: CodeGraph, height: int = 650, max_nodes: int = MAX_NODES
    ) -> str:
        """File dependencies across the repository, limited to the highest-ranked files."""
        score: Dict[str, float] = defaultdict(float)
        for name, value in graph.compute_pagerank().items():
            if name in graph.symbols_by_name:
                score[graph.symbols_by_name[name].file_path] += value
        files = [f for f in graph.file_level_graph if not _is_noise(f)]
        top = sorted(files, key=lambda f: (-score[f], f))[:max_nodes]

        shown_graph = graph.file_level_graph.subgraph(top)
        levels = _dependency_levels(shown_graph)
        nodes: Dict[str, Node] = {}
        languages: Dict[str, str] = {}
        for f in top:
            language = RepoManager.detect_language(f)
            color = cls.LANGUAGE_COLORS.get(language, cls.OTHER_LANGUAGE)
            languages[language if language in cls.LANGUAGE_COLORS else "Other"] = color
            nodes[f] = _node(graph, f, color, levels[f])
            nodes[f]["details"].append(["PageRank", f"{score[f]:.4f} (sum over its symbols)"])
        return _render(
            "File dependencies", nodes, sorted(shown_graph.edges), height,
            headings={-1: "Not connected", 0: "Depend on nothing shown"},
            legend=[(color, language) for language, color in sorted(languages.items())],
            note=_cap_note(len(top), len(files), "files with the highest PageRank"),
            empty="Nothing to show: no source files.",
        )


# ---------------------------------------------------------------- nodes and edges

def _node(graph: CodeGraph, file: str, color: str, level: int, group: str = "", symbols: Sequence[str] = ()) -> Node:
    """One file. `symbols` are the changed or affected symbols in it."""
    folder = Path(file).parent.as_posix()
    sub = ", ".join(symbols) if 0 < len(symbols) < 3 else f"{len(symbols)} symbols" if symbols else (
        RepoManager.detect_language(file) if folder == "." else folder + "/"
    )
    details = [["File", file], ["Language", RepoManager.detect_language(file)]]
    if symbols:
        more = f" and {len(symbols) - 8} more" if len(symbols) > 8 else ""
        details.append(["Changed" if group == "changed" else "Affected", ", ".join(symbols[:8]) + more])
    in_file = graph.symbols_by_file.get(file, [])
    if in_file:
        details.append(["Lines", str(max(s.line_end for s in in_file))])
        details.append(["Highest cyclomatic complexity", str(max(s.complexity for s in in_file))])
    return {
        "id": file, "group": group, "level": level, "color": color, "label": one_line(Path(file).name),
        "sub": one_line(sub), "details": details, "risks": [],
    }


def _is_noise(file: str) -> bool:
    """Tests and package __init__ files, which would connect to nearly everything."""
    return is_test_path(file) or Path(file).stem.startswith("__")


def _cap_note(shown: int, total: int, which: str) -> str:
    return f"Showing the {shown} {which}. {total - shown} of {total} are hidden." if total > shown else ""


def _distances(files: nx.DiGraph, sources: List[str]) -> Dict[str, int]:
    """Fewest dependency hops from each file to any of the sources."""
    reverse = files.reverse(copy=False)
    out: Dict[str, int] = {}
    for s in filter(reverse.has_node, sources):
        for f, hops in nx.single_source_shortest_path_length(reverse, s).items():
            out[f] = min(hops, out.get(f, hops))
    return out


def _dependency_levels(files: nx.DiGraph) -> Dict[str, int]:
    """Longest dependency chain below each file; import cycles share a level, isolated files get -1."""
    condensed = nx.condensation(files)
    levels: Dict[str, int] = {}
    height: Dict[int, int] = {}
    for group in reversed(list(nx.topological_sort(condensed))):
        height[group] = max((height[d] + 1 for d in condensed.successors(group)), default=0)
        for f in condensed.nodes[group]["members"]:
            levels[f] = height[group] if files.degree(f) else -1
    return levels


# -------------------------------------------------------------------------- layout

def _layout(nodes: Dict[str, Node], edges: List[Edge], headings: Dict[int, str]) -> List[Dict[str, Any]]:
    """Sets x and y on every node and returns the column headings."""
    neighbours: Dict[str, List[str]] = defaultdict(list)
    for a, b in edges:
        neighbours[a].append(b)
        neighbours[b].append(a)
    columns: Dict[int, List[str]] = defaultdict(list)
    for node_id, node in sorted(nodes.items()):
        columns[node["level"]].append(node_id)

    # Barycentre ordering: move each node towards its neighbours' average row to cut crossings.
    row = {n: i - len(col) / 2 for col in columns.values() for i, n in enumerate(col)}
    order = sorted(columns)
    for level in (order + order[::-1]) * 3:
        col = columns[level]
        col.sort(key=lambda n: sum(row[m] for m in neighbours[n]) / len(neighbours[n]) if neighbours[n] else row[n])
        row.update({n: i - len(col) / 2 for i, n in enumerate(col)})

    x, titles = 0, []
    for level in order:
        col = columns[level]
        wraps = -(-len(col) // MAX_ROWS)
        per_wrap = -(-len(col) // wraps)
        top = -min(per_wrap, len(col)) * (BOX_H + ROW_GAP) / 2
        titles.append({"x": x, "y": top - 14, "text": headings.get(level, "")})
        for i, node_id in enumerate(col):
            nodes[node_id]["x"] = x + (i // per_wrap) * (BOX_W + WRAP_GAP)
            nodes[node_id]["y"] = top + (i % per_wrap) * (BOX_H + ROW_GAP)
        x += wraps * (BOX_W + WRAP_GAP) - WRAP_GAP + COL_GAP
    return [t for t in titles if t["text"]]


# -------------------------------------------------------------------------- output

def _label_nodes(nodes: Iterable[Node]) -> None:
    """Adds the folder to file names that appear twice, then trims labels to the box."""
    nodes = list(nodes)
    seen = Counter(n["label"] for n in nodes)
    for n in nodes:
        if seen[n["label"]] > 1:
            n["label"] = one_line("/".join(Path(n["id"]).parts[-2:]))
        n["label"] = n["label"] if len(n["label"]) <= 23 else "…" + n["label"][-22:]
        n["sub"] = n["sub"] if len(n["sub"]) <= 28 else n["sub"][:27] + "…"


def _script_json(data: Any) -> str:
    """JSON that can't end its <script> element. ensure_ascii already covers U+2028 and U+2029."""
    text = json.dumps(data, ensure_ascii=True)
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def _render(
    title: str, nodes: Dict[str, Node], edges: List[Edge], height: int, headings: Dict[int, str],
    legend: List[Tuple[str, str]], note: str, empty: str,
) -> str:
    _label_nodes(nodes.values())
    data = {
        "titles": _layout(nodes, edges, headings), "nodes": list(nodes.values()), "edges": edges,
        "box": [BOX_W, BOX_H], "empty": empty,
    }
    keys = "".join(
        f'<span><i style="background:{color}"></i>{html.escape(text)}</span>' for color, text in legend
    )
    return _PAGE.substitute(
        title=html.escape(title), height=int(height), data=_script_json(data), legend=keys, note=html.escape(note),
    )


_PAGE = Template("""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>Codebase Doctor: $title</title>
<style>
* { box-sizing: border-box; margin: 0; }
body { height: ${height}px; display: flex; flex-direction: column; overflow: hidden; background: #0f172a; color: #e2e8f0;
       font: 12px/1.45 system-ui, 'Segoe UI', sans-serif; border-radius: 8px; }
.bar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 14px; padding: 8px 12px; background: #1e293b; }
.bar:empty { display: none; }
.bar i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 5px; }
#note { color: #fde68a; } #hint { color: #94a3b8; }
#search { width: 190px; margin-right: auto; }
#search, button { font: inherit; color: inherit; background: #0f172a; border: 1px solid #475569; border-radius: 5px; padding: 4px 9px; }
button { cursor: pointer; } button:hover, #search:focus { border-color: #38bdf8; outline: none; }
#graph { flex: 1; min-height: 0; width: 100%; cursor: grab; touch-action: none; }
#graph.panning { cursor: grabbing; }
.edge { fill: none; stroke: #64748b; stroke-width: 1.3; transition: opacity .15s; }
.edge.on { stroke: #38bdf8; stroke-width: 2.2; }
.node { transition: opacity .15s; outline: none; } .node:focus .box { stroke-width: 3; }
.box { fill: #1e293b; stroke-width: 1.5; }
.name { fill: #f8fafc; font-size: 13px; font-weight: 600; } .sub { fill: #94a3b8; font-size: 11px; }
.heading { fill: #cbd5e1; font-size: 13px; font-weight: 600; }
.dim { opacity: .15; }
#tooltip { position: absolute; display: none; max-width: 340px; padding: 8px 12px; pointer-events: none; overflow-wrap: anywhere;
           background: #020617; border: 1px solid #475569; border-radius: 6px; }
#tooltip b { color: #94a3b8; font-weight: 500; } #tooltip .risk { color: #fca5a5; }
#empty { margin: auto; color: #94a3b8; }
</style>
</head>
<body>
<div class="bar">
  <input id="search" type="search" placeholder="Search files" aria-label="Search files">
  <span id="note">$note</span>
  <span><button id="zoom-in" aria-label="Zoom in">+</button>
  <button id="zoom-out" aria-label="Zoom out">&minus;</button>
  <button id="fit">Fit</button></span>
</div>
<svg id="graph" role="img" aria-label="$title"></svg>
<div class="bar">$legend<span id="hint">Arrows point from a file to what it depends on. Drag to pan, scroll to zoom, hover for details.</span></div>
<div id="tooltip"></div>
<script type="application/json" id="graph-data">$data</script>
<script>
(function () {
  var data = JSON.parse(document.getElementById("graph-data").textContent);
  var svg = document.getElementById("graph"), tip = document.getElementById("tooltip");
  var W = data.box[0], H = data.box[1];

  function el(tag, attrs, parent, text) {
    var e = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (text !== undefined) e.textContent = text;
    parent.appendChild(e);
    return e;
  }

  if (!data.nodes.length) {
    var message = document.createElement("p");
    message.id = "empty";
    message.textContent = data.empty;
    svg.replaceWith(message);
    return;
  }

  var defs = el("defs", {}, svg);
  [["arrow", "#64748b"], ["arrow-on", "#38bdf8"]].forEach(function (m) {
    var marker = el("marker", { id: m[0], viewBox: "0 0 8 8", refX: 8, refY: 4, markerWidth: 8, markerHeight: 8,
                                markerUnits: "userSpaceOnUse", orient: "auto" }, defs);
    el("path", { d: "M0,0 L8,4 L0,8 z", fill: m[1] }, marker);
  });
  var world = el("g", {}, svg);
  data.titles.forEach(function (t) { el("text", { "class": "heading", x: t.x, y: t.y }, world, t.text); });

  var byId = new Map();
  data.nodes.forEach(function (n) { byId.set(n.id, n); });

  // Edges are drawn first so the opaque boxes, and their labels, stay on top.
  var edges = data.edges.map(function (pair) {
    var a = byId.get(pair[0]), b = byId.get(pair[1]);
    var y1 = a.y + H / 2, y2 = b.y + H / 2, x1, x2, c1, c2, bend;
    if (a.x === b.x) {
      x1 = x2 = a.x; c1 = c2 = a.x - 40;
    } else {
      var left = b.x < a.x;
      x1 = left ? a.x : a.x + W; x2 = left ? b.x + W : b.x;
      bend = Math.max(24, Math.abs(x2 - x1) / 2) * (left ? -1 : 1);
      c1 = x1 + bend; c2 = x2 - bend;
    }
    var path = el("path", { "class": "edge", "marker-end": "url(#arrow)",
      d: "M" + x1 + "," + y1 + " C" + c1 + "," + y1 + " " + c2 + "," + y2 + " " + x2 + "," + y2 }, world);
    return { from: pair[0], to: pair[1], path: path };
  });

  var nodes = data.nodes.map(function (n) {
    var g = el("g", { "class": "node", tabindex: 0, transform: "translate(" + n.x + "," + n.y + ")" }, world);
    el("rect", { "class": "box", width: W, height: H, rx: 5, stroke: n.color }, g);
    el("rect", { width: 6, height: H, rx: 3, fill: n.color }, g);
    el("text", { "class": "name", x: 15, y: 18 }, g, n.label);
    el("text", { "class": "sub", x: 15, y: 33 }, g, n.sub);
    g.addEventListener("mouseenter", function () { focusNode(n); });
    g.addEventListener("focus", function () { focusNode(n); placeTip(g.getBoundingClientRect().right, g.getBoundingClientRect().top); });
    g.addEventListener("mousemove", function (e) { placeTip(e.clientX, e.clientY); });
    g.addEventListener("mouseleave", clearFocus);
    g.addEventListener("blur", clearFocus);
    return { data: n, el: g };
  });

  // Highlighting: search matches stay lit; hovering lights a node, its edges and its neighbours.
  var search = document.getElementById("search");
  function matches(n) {
    var q = search.value.trim().toLowerCase();
    return !q || n.id.toLowerCase().indexOf(q) !== -1;
  }
  function paint(lit, active) {
    nodes.forEach(function (n) { n.el.classList.toggle("dim", !lit(n.data)); });
    edges.forEach(function (e) {
      var on = active !== null && (e.from === active || e.to === active);
      e.path.classList.toggle("on", on);
      e.path.classList.toggle("dim", active !== null ? !on : !(lit(byId.get(e.from)) && lit(byId.get(e.to))));
      e.path.setAttribute("marker-end", on ? "url(#arrow-on)" : "url(#arrow)");
    });
  }
  function clearFocus() { tip.style.display = "none"; paint(matches, null); }
  function focusNode(n) {
    var near = new Set([n.id]);
    edges.forEach(function (e) {
      if (e.from === n.id) near.add(e.to);
      if (e.to === n.id) near.add(e.from);
    });
    paint(function (m) { return near.has(m.id); }, n.id);
    tip.replaceChildren();
    line(n.label).style.fontWeight = "600";
    n.details.forEach(function (d) { line(d[1], d[0]); });
    n.risks.slice(0, 5).forEach(function (r) { line(r).className = "risk"; });
    if (n.risks.length > 5) line("+" + (n.risks.length - 5) + " more findings").className = "risk";
    tip.style.display = "block";
  }
  function line(text, key) {
    var div = document.createElement("div");
    if (key) {
      var b = document.createElement("b");
      b.textContent = key + ": ";
      div.appendChild(b);
    }
    div.appendChild(document.createTextNode(text));
    tip.appendChild(div);
    return div;
  }
  function placeTip(x, y) {
    var right = x + 14 + tip.offsetWidth > window.innerWidth;
    tip.style.left = Math.max(4, right ? x - 14 - tip.offsetWidth : x + 14) + "px";
    tip.style.top = Math.max(4, Math.min(y + 14, window.innerHeight - tip.offsetHeight - 4)) + "px";
  }
  search.addEventListener("input", clearFocus);

  // Pan and zoom.
  var view = { x: 0, y: 0, k: 1 }, moved = false;
  function apply() { world.setAttribute("transform", "translate(" + view.x + "," + view.y + ") scale(" + view.k + ")"); }
  function fit() {
    var size = svg.getBoundingClientRect(), box = world.getBBox(), pad = 20;
    if (!size.width || !box.width) return;
    view.k = Math.min((size.width - 2 * pad) / box.width, (size.height - 2 * pad) / box.height, 1.25);
    view.x = (size.width - box.width * view.k) / 2 - box.x * view.k;
    view.y = (size.height - box.height * view.k) / 2 - box.y * view.k;
    apply();
  }
  function zoom(factor, cx, cy) {
    var k = Math.min(4, Math.max(0.1, view.k * factor)), r = k / view.k;
    view = { x: cx - (cx - view.x) * r, y: cy - (cy - view.y) * r, k: k };
    moved = true;
    apply();
  }
  function zoomCentre(factor) { zoom(factor, svg.clientWidth / 2, svg.clientHeight / 2); }
  document.getElementById("zoom-in").addEventListener("click", function () { zoomCentre(1.3); });
  document.getElementById("zoom-out").addEventListener("click", function () { zoomCentre(1 / 1.3); });
  document.getElementById("fit").addEventListener("click", function () { moved = false; fit(); });
  svg.addEventListener("wheel", function (e) {
    e.preventDefault();
    var r = svg.getBoundingClientRect();
    zoom(Math.exp(-e.deltaY * 0.0015), e.clientX - r.left, e.clientY - r.top);
  }, { passive: false });
  var drag = null;
  svg.addEventListener("pointerdown", function (e) {
    drag = { x: e.clientX - view.x, y: e.clientY - view.y };
    svg.setPointerCapture(e.pointerId);
    svg.classList.add("panning");
  });
  svg.addEventListener("pointermove", function (e) {
    if (!drag) return;
    view.x = e.clientX - drag.x; view.y = e.clientY - drag.y;
    moved = true;
    apply();
  });
  function endDrag() { drag = null; svg.classList.remove("panning"); }
  svg.addEventListener("pointerup", endDrag);
  svg.addEventListener("pointercancel", endDrag);

  // Dashboard tabs start hidden with zero size, so fit again whenever the size changes.
  new ResizeObserver(function () { if (!moved) fit(); }).observe(svg);
})();
</script>
</body>
</html>
""")
