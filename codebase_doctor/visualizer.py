"""
Code Knowledge Graph Interactive Visualizer
Generates interactive force-directed and hierarchical graphs using vis-network embedded in Streamlit.
Visual node styling:
- Dark obsidian slate canvas (#0e1117) aligned with Streamlit dark UI
- Impact tiers: Ground Zero (#dc2626), Direct Depth 1 (#ea580c), Transitive Depth 2+ (#ca8a04), Context (#64748b)
- Architecture nodes: Modules (pill cards), Classes/Structs (diamonds), Functions/Methods (dots) grouped by language

Interactive features: Flex toolbar + legend framing (no canvas overlap), edge labels shown on demand/focus,
click-to-isolate 1-hop neighborhood, Force/Tree layout toggle, Modules-Only filter, O(1) search lookup,
auto-fit stabilization, and rich tooltips.
"""

import html
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from codebase_doctor.graph import CodeGraph
from codebase_doctor.models import ChangesetImpactReport, ImpactReport, SymbolType
from codebase_doctor.repo_manager import RepoManager


class GraphVisualizer:
    """Renders interactive force-directed and hierarchical graph HTML for Codebase Doctor."""

    CANVAS_BG = "#0e1117"
    SURFACE_BG = "#161b22"
    BORDER_COLOR = "#262f3f"
    TEXT_PRIMARY = "#e6edf3"
    TEXT_MUTED = "#8b949e"

    # Impact tier palettes (high contrast on #0e1117 while preserving #dc2626/#ea580c/#ca8a04/#64748b tokens)
    COLOR_GROUND_ZERO = {
        "background": "#991b1b",
        "border": "#dc2626",
        "highlight": {"background": "#dc2626", "border": "#fca5a5"},
        "hover": {"background": "#dc2626", "border": "#fca5a5"},
    }
    COLOR_GROUND_ZERO_BOX = {
        "background": "#2d1215",
        "border": "#dc2626",
        "highlight": {"background": "#451a1f", "border": "#fca5a5"},
        "hover": {"background": "#451a1f", "border": "#fca5a5"},
    }
    COLOR_DEPTH_1 = {
        "background": "#9a3412",
        "border": "#ea580c",
        "highlight": {"background": "#ea580c", "border": "#fdba74"},
        "hover": {"background": "#ea580c", "border": "#fdba74"},
    }
    COLOR_DEPTH_1_BOX = {
        "background": "#2d1a0d",
        "border": "#ea580c",
        "highlight": {"background": "#432410", "border": "#fdba74"},
        "hover": {"background": "#432410", "border": "#fdba74"},
    }
    COLOR_DEPTH_2_PLUS = {
        "background": "#713f12",
        "border": "#ca8a04",
        "highlight": {"background": "#ca8a04", "border": "#fde047"},
        "hover": {"background": "#ca8a04", "border": "#fde047"},
    }
    COLOR_SURROUNDING = {
        "background": "#1e293b",
        "border": "#64748b",
        "highlight": {"background": "#334155", "border": "#94a3b8"},
        "hover": {"background": "#334155", "border": "#94a3b8"},
    }

    # Language accent + tinted core colors for architecture view
    LANGUAGE_COLORS = {
        "python": "#3b82f6",
        "c": "#f43f5e",
        "cpp": "#f43f5e",
        "c++": "#f43f5e",
        "c/c++ header": "#f43f5e",
        "arduino": "#10b981",
        "arduino/c++": "#10b981",
        "javascript": "#f59e0b",
        "typescript": "#818cf8",
        "java": "#ea580c",
        "go": "#06b6d4",
        "rust": "#fb923c",
        "sql": "#c084fc",
        "shell": "#84cc16",
        "config": "#64748b",
    }

    _LANGUAGE_CORE_COLORS = {
        "python": "#172554",
        "c": "#4c0519",
        "cpp": "#4c0519",
        "c++": "#4c0519",
        "c/c++ header": "#4c0519",
        "arduino": "#064e3b",
        "arduino/c++": "#064e3b",
        "javascript": "#422006",
        "typescript": "#1e1b4b",
        "java": "#431407",
        "go": "#083344",
        "rust": "#431407",
        "sql": "#3b0764",
        "shell": "#1a2e05",
        "config": "#1e293b",
    }

    _CLASS_SYMBOL_TYPES = {
        SymbolType.CLASS,
        SymbolType.STRUCT,
        SymbolType.INTERFACE,
        SymbolType.SCHEMA,
        SymbolType.ENUM,
    }

    @classmethod
    def _build_node_tooltip(
        cls,
        name: str,
        role: str,
        role_color: str,
        language: str,
        lines_str: str,
        complexity: int,
        risk_flags: List[str],
        file_path: str = "",
        symbol_type: str = "Component",
    ) -> str:
        """Constructs crisp dark-slate HTML content for node hover tooltips."""
        if risk_flags:
            risk_items = "".join(
                f"<li style='color:#fca5a5; margin-bottom:2px;'>{html.escape(r)}</li>"
                for r in risk_flags[:4]
            )
            if len(risk_flags) > 4:
                risk_items += f"<li style='color:#8b949e;'>+{len(risk_flags) - 4} more</li>"
            risks_html = f"<ul style='margin:4px 0 0 16px; padding:0;'>{risk_items}</ul>"
        else:
            risks_html = "<span style='color:#34d399;'>Clean (0 risk flags)</span>"

        comp_color = "#f87171" if complexity >= 10 else ("#fbbf24" if complexity >= 5 else "#34d399")
        file_row = (
            f'<div style="margin-bottom: 3px;"><span style="color: #8b949e; font-weight: 600;">File:</span> '
            f'<code style="background:#0e1117; color:#cbd5e1; border:1px solid #262f3f; padding:1px 5px; border-radius:4px;">{html.escape(file_path)}</code></div>'
            if file_path
            else ""
        )

        return f"""
<div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; font-size: 12px; line-height: 1.5; color: #e6edf3;">
    <div style="font-size: 13px; font-weight: 600; color: #f8fafc; border-bottom: 1px solid #262f3f; padding-bottom: 5px; margin-bottom: 6px;">
        {html.escape(name)}
    </div>
    <div style="margin-bottom: 4px;">
        <span style="color: #8b949e; font-weight: 600;">Role:</span>
        <span style="color: {role_color}; font-weight: 600; background: #0e1117; border: 1px solid #262f3f; padding: 1px 6px; border-radius: 4px;">{html.escape(role)}</span>
    </div>
    <div style="margin-bottom: 3px;"><span style="color: #8b949e; font-weight: 600;">Type:</span> {html.escape(symbol_type)}</div>
    {file_row}
    <div style="margin-bottom: 3px;"><span style="color: #8b949e; font-weight: 600;">Language:</span> {html.escape(language)}</div>
    <div style="margin-bottom: 3px;"><span style="color: #8b949e; font-weight: 600;">Lines:</span> {html.escape(lines_str)}</div>
    <div style="margin-bottom: 4px;"><span style="color: #8b949e; font-weight: 600;">Cyclomatic Complexity:</span> <b style="color: {comp_color};">{complexity}</b></div>
    <div style="margin-top: 6px; border-top: 1px solid #262f3f; padding-top: 5px;">
        <span style="color: #8b949e; font-weight: 600;">Risk Flags:</span>
        {risks_html}
    </div>
</div>
        """.strip()

    @classmethod
    def _build_node_entry(
        cls,
        node_id: str,
        label: str,
        color: Dict[str, Any],
        size: int,
        shape: str,
        tooltip_html: str,
        border_width: float = 2,
        font_size: int = 11,
        font_color: Optional[str] = None,
        bold: bool = False,
        group: Optional[str] = None,
        node_kind: str = "symbol",
    ) -> Dict[str, Any]:
        """Builds a uniform vis-network node dictionary."""
        is_box = shape == "box"
        resolved_font_color = font_color or ("#f1f5f9" if is_box else "#e6edf3")
        font_cfg: Dict[str, Any] = {
            "color": resolved_font_color,
            "face": "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif",
            "size": font_size,
        }
        if not is_box:
            font_cfg["strokeWidth"] = 3
            font_cfg["strokeColor"] = cls.CANVAS_BG
        if bold:
            font_cfg["bold"] = True

        entry: Dict[str, Any] = {
            "id": node_id,
            "label": label,
            "color": color,
            "size": size,
            "shape": shape,
            "font": font_cfg,
            "borderWidth": border_width,
            "tooltipHtml": tooltip_html,
            "nodeKind": node_kind,
        }
        if is_box:
            entry["shapeProperties"] = {"borderRadius": 6}
            entry["margin"] = {"top": 6, "right": 10, "bottom": 6, "left": 10}
        if group is not None:
            entry["group"] = group
        return entry

    @classmethod
    def _build_edge_entry(
        cls,
        edge_id: str,
        source: str,
        target: str,
        label: str,
        color: str = "rgba(148, 163, 184, 0.35)",
        highlight_color: str = "#60a5fa",
        width: float = 1.3,
        dashes: Union[bool, List[int]] = False,
        font_size: int = 9,
        arrow_scale: float = 0.6,
        edge_kind: str = "call",
    ) -> Dict[str, Any]:
        """Builds a uniform vis-network edge dictionary with hidden-by-default labels to prevent overlap."""
        entry: Dict[str, Any] = {
            "id": edge_id,
            "from": source,
            "to": target,
            "label": "",
            "rawLabel": label,
            "edgeKind": edge_kind,
            "baseColor": color,
            "baseWidth": width,
            "color": {"color": color, "highlight": highlight_color, "hover": highlight_color},
            "width": width,
            "arrows": {"to": {"enabled": True, "scaleFactor": arrow_scale}},
            "font": {
                "color": "#94a3b8",
                "size": font_size,
                "face": "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif",
                "align": "horizontal",
                "strokeWidth": 3,
                "strokeColor": cls.CANVAS_BG,
            },
        }
        if dashes:
            entry["dashes"] = dashes
        return entry

    @classmethod
    def generate_impact_graph_html(
        cls,
        graph: CodeGraph,
        report: Union[ImpactReport, ChangesetImpactReport],
        height: int = 580,
        title: str = "",
    ) -> str:
        """
        Generates an interactive force-directed graph HTML for a single-file or changeset impact report.
        Styling:
        - Target / Modified components in Crimson (#dc2626, Ground Zero)
        - Direct dependents in Orange (#ea580c, Depth 1)
        - Transitive dependents in Gold (#ca8a04, Depth 2+)
        - Surrounding components in Slate (#64748b)
        """
        nodes_dict: Dict[str, Dict[str, Any]] = {}
        edges_list: List[Dict[str, Any]] = []

        is_changeset = isinstance(report, ChangesetImpactReport)
        target_files = report.changed_files if is_changeset else ([report.target_file] if report.target_file else [])
        target_symbols = report.target_symbols or []

        ground_zero_keys: Set[str] = set()
        risks_by_file: Dict[str, List[str]] = {}
        for r in getattr(report, "detailed_risks", []):
            rf = r.file_path.replace("\\", "/").lower()
            risks_by_file.setdefault(rf, []).append(f"[{r.severity.value}] {r.title}")

        # 1. Ground Zero Nodes
        for tf in target_files:
            if not tf:
                continue
            norm_tf = tf.replace("\\", "/")
            stem = Path(norm_tf).stem
            ground_zero_keys.add(norm_tf.lower())
            ground_zero_keys.add(stem.lower())
            ground_zero_keys.add(Path(norm_tf).name.lower())

            syms = graph.get_symbols_for_file(norm_tf)
            max_comp = max((s.complexity for s in syms), default=1)
            lang = RepoManager.detect_language(norm_tf)
            line_cnt = max((s.line_end for s in syms), default=0)
            lines_str = f"1 - {line_cnt} ({line_cnt} lines)" if line_cnt > 0 else "File Module"

            file_risks = risks_by_file.get(norm_tf.lower(), [])
            if not file_risks and report.risk_areas:
                file_risks = report.risk_areas[:3]

            tooltip_html = cls._build_node_tooltip(
                name=Path(norm_tf).name,
                role="Ground Zero (Modified File)",
                role_color="#f87171",
                language=lang,
                lines_str=lines_str,
                complexity=max_comp,
                risk_flags=file_risks,
                file_path=norm_tf,
                symbol_type="File / Module",
            )
            nodes_dict[norm_tf] = cls._build_node_entry(
                node_id=norm_tf,
                label=Path(norm_tf).name,
                color=cls.COLOR_GROUND_ZERO_BOX,
                size=22,
                shape="box",
                tooltip_html=tooltip_html,
                border_width=2,
                font_size=12,
                font_color="#fecaca",
                bold=True,
                group="ground_zero",
                node_kind="module",
            )

        if not is_changeset and target_symbols:
            primary_sym_name = target_symbols[0]
            if primary_sym_name and not primary_sym_name.startswith("__") and primary_sym_name.lower() not in ground_zero_keys:
                sym = graph.get_symbol(primary_sym_name)
                sym_file = sym.file_path if sym else ""
                ground_zero_keys.add(primary_sym_name.lower())
                tooltip_html = cls._build_node_tooltip(
                    name=primary_sym_name,
                    role="Ground Zero (Modified Symbol)",
                    role_color="#f87171",
                    language=sym.language if sym else "Code",
                    lines_str=f"{sym.line_start}-{sym.line_end} ({sym.line_end - sym.line_start + 1} lines)" if sym else "-",
                    complexity=sym.complexity if sym else 1,
                    risk_flags=report.risk_areas[:3] if report.risk_areas else [],
                    file_path=sym_file,
                    symbol_type=sym.symbol_type.value if sym else "Symbol",
                )
                nodes_dict[primary_sym_name] = cls._build_node_entry(
                    node_id=primary_sym_name,
                    label=primary_sym_name,
                    color=cls.COLOR_GROUND_ZERO,
                    size=18,
                    shape="diamond" if (sym and sym.symbol_type in cls._CLASS_SYMBOL_TYPES) else "dot",
                    tooltip_html=tooltip_html,
                    border_width=2,
                    font_size=12,
                    bold=True,
                    group="ground_zero",
                    node_kind="class" if (sym and sym.symbol_type in cls._CLASS_SYMBOL_TYPES) else "symbol",
                )

        # 2. Downstream Impacted Nodes
        impacted_keys: Set[str] = set(ground_zero_keys)

        for comp in report.affected_components:
            name = comp.symbol_name
            norm_name = name.replace("_", "").lower()
            if (
                name.lower() in ground_zero_keys
                or norm_name in ground_zero_keys
                or comp.file_path.lower() in ground_zero_keys
                or Path(comp.file_path).stem.lower() in ground_zero_keys
            ):
                continue

            impacted_keys.add(name.lower())
            impacted_keys.add(norm_name)
            impacted_keys.add(comp.file_path.lower())
            impacted_keys.add(Path(comp.file_path).stem.lower())
            impacted_keys.add(Path(comp.file_path).name.lower())

            depth = comp.depth
            is_depth_1 = depth == 1
            color = cls.COLOR_DEPTH_1 if is_depth_1 else cls.COLOR_DEPTH_2_PLUS
            role_label = "Direct Dependent (Depth 1)" if is_depth_1 else f"Transitive Dependent (Depth {depth})"
            role_color = "#fb923c" if is_depth_1 else "#fbbf24"
            group_name = "depth_1" if is_depth_1 else "depth_2_plus"
            size = 15 if is_depth_1 else 12

            sym = graph.get_symbol(name)
            sym_file = comp.file_path or (sym.file_path if sym else "")
            lang = (sym.language if sym else "") or RepoManager.detect_language(sym_file)
            lines_str = f"{sym.line_start}-{sym.line_end} ({sym.line_end - sym.line_start + 1} lines)" if sym else "File Module"
            comp_score = sym.complexity if sym else 1
            comp_risks = risks_by_file.get(sym_file.replace("\\", "/").lower(), [])
            is_cls = bool(sym and sym.symbol_type in cls._CLASS_SYMBOL_TYPES)

            tooltip_html = cls._build_node_tooltip(
                name=name,
                role=role_label,
                role_color=role_color,
                language=lang,
                lines_str=lines_str,
                complexity=comp_score,
                risk_flags=comp_risks,
                file_path=sym_file,
                symbol_type=comp.symbol_type.value if hasattr(comp.symbol_type, "value") else str(comp.symbol_type),
            )
            nodes_dict[name] = cls._build_node_entry(
                node_id=name,
                label=name,
                color=color,
                size=size,
                shape="diamond" if is_cls else "dot",
                tooltip_html=tooltip_html,
                border_width=2,
                font_size=11,
                group=group_name,
                node_kind="class" if is_cls else "symbol",
            )

        for af in report.affected_files:
            norm_af = af.replace("\\", "/")
            stem = Path(norm_af).stem.lower()
            if norm_af.lower() in impacted_keys or stem in impacted_keys:
                continue

            impacted_keys.add(norm_af.lower())
            impacted_keys.add(stem)
            tooltip_html = cls._build_node_tooltip(
                name=Path(norm_af).name,
                role="Impacted Downstream File",
                role_color="#fb923c",
                language=RepoManager.detect_language(norm_af),
                lines_str="File Module",
                complexity=1,
                risk_flags=risks_by_file.get(norm_af.lower(), []),
                file_path=norm_af,
                symbol_type="File",
            )
            nodes_dict[norm_af] = cls._build_node_entry(
                node_id=norm_af,
                label=Path(norm_af).name,
                color=cls.COLOR_DEPTH_1_BOX,
                size=18,
                shape="box",
                tooltip_html=tooltip_html,
                border_width=1.5,
                font_size=11,
                font_color="#fed7aa",
                group="depth_1",
                node_kind="module",
            )

        # 3. Surrounding Internal Components
        surrounding_count = 0
        max_surrounding = 16
        active_node_ids = list(nodes_dict.keys())
        for nid in active_node_ids:
            if surrounding_count >= max_surrounding:
                break

            neighbors: List[str] = []
            if nid in graph.graph:
                neighbors.extend(list(graph.graph.successors(nid)) + list(graph.graph.predecessors(nid)))
            if nid in graph.file_level_graph:
                neighbors.extend(list(graph.file_level_graph.successors(nid)) + list(graph.file_level_graph.predecessors(nid)))

            for neighbor in neighbors:
                if surrounding_count >= max_surrounding:
                    break

                clean_n = neighbor.replace("\\", "/")
                n_stem = Path(clean_n).stem.lower()
                n_short = clean_n.split(".")[-1]
                n_norm = n_short.replace("_", "").lower()

                sym = graph.get_symbol(neighbor)
                f_path = sym.file_path if sym else clean_n
                is_internal_file = clean_n in graph.file_level_graph.nodes or f_path in graph.file_level_graph.nodes
                is_internal_symbol = neighbor in graph.symbols_by_name or (sym is not None and sym.qualified_name == neighbor)
                if not is_internal_file and not is_internal_symbol:
                    continue

                if (
                    clean_n in nodes_dict
                    or n_short in nodes_dict
                    or clean_n.lower() in impacted_keys
                    or n_stem in impacted_keys
                    or n_norm in impacted_keys
                    or n_short.lower() in impacted_keys
                ):
                    continue

                display_name = sym.name if sym else Path(clean_n).name
                if (
                    display_name.startswith("__")
                    or RepoManager.is_test_file(f_path)
                    or "test" in display_name.lower()
                    or display_name.lower() in ("any", "dict", "list", "optional", "union", "tuple", "set")
                ):
                    continue

                lang = (sym.language if sym else "") or RepoManager.detect_language(f_path)
                tooltip_html = cls._build_node_tooltip(
                    name=display_name,
                    role="Surrounding Component (Context)",
                    role_color="#94a3b8",
                    language=lang,
                    lines_str=f"{sym.line_start}-{sym.line_end}" if sym else "-",
                    complexity=sym.complexity if sym else 1,
                    risk_flags=[],
                    file_path=f_path,
                    symbol_type=sym.symbol_type.value if sym else "Module",
                )
                nodes_dict[display_name] = cls._build_node_entry(
                    node_id=display_name,
                    label=display_name,
                    color=cls.COLOR_SURROUNDING,
                    size=10,
                    shape="dot",
                    tooltip_html=tooltip_html,
                    border_width=1.5,
                    font_size=10,
                    font_color="#94a3b8",
                    group="surrounding",
                    node_kind="symbol",
                )
                impacted_keys.add(display_name.lower())
                impacted_keys.add(display_name.replace("_", "").lower())
                surrounding_count += 1

        # 4. Directed Edges
        edge_id = 0
        seen_edges: Set[Tuple[str, str]] = set()
        node_lookup: Dict[str, str] = {}
        for nid in nodes_dict:
            node_lookup[nid.lower()] = nid
            node_lookup[Path(nid).name.lower()] = nid
            node_lookup[Path(nid).stem.lower()] = nid
            node_lookup[nid.replace("_", "").lower()] = nid
            sym_ref = graph.get_symbol(nid)
            if sym_ref:
                node_lookup[sym_ref.qualified_name.lower()] = nid
                node_lookup[sym_ref.name.lower()] = nid
                if sym_ref.file_path:
                    node_lookup[sym_ref.file_path.replace("\\", "/").lower()] = nid

        def _resolve_to_node_id(key: str) -> Optional[str]:
            k_clean = key.replace("\\", "/").lower()
            if k_clean in node_lookup:
                return node_lookup[k_clean]
            k_short = k_clean.split(".")[-1]
            if k_short in node_lookup:
                return node_lookup[k_short]
            k_stem = Path(k_clean).stem
            if k_stem in node_lookup:
                return node_lookup[k_stem]
            return None

        active_groups = ("ground_zero", "depth_1", "depth_2_plus")
        for u, v, data in graph.graph.edges(data=True):
            src = _resolve_to_node_id(u)
            tgt = _resolve_to_node_id(v)
            if src and tgt and src != tgt and (src, tgt) not in seen_edges:
                seen_edges.add((src, tgt))
                edge_id += 1
                is_active = nodes_dict[src].get("group") in active_groups and nodes_dict[tgt].get("group") in active_groups
                rel = data.get("edge_type", "CALLS")
                edges_list.append(
                    cls._build_edge_entry(
                        edge_id=f"e{edge_id}",
                        source=src,
                        target=tgt,
                        label=rel,
                        color="rgba(249, 115, 22, 0.72)" if is_active else "rgba(148, 163, 184, 0.25)",
                        highlight_color="#fb923c" if is_active else "#60a5fa",
                        width=2.0 if is_active else 1.1,
                        dashes=[3, 4] if rel == "DEFINES" else False,
                        edge_kind="defines" if rel == "DEFINES" else "call",
                    )
                )

        for u, v, data in graph.file_level_graph.edges(data=True):
            src = _resolve_to_node_id(u)
            tgt = _resolve_to_node_id(v)
            if src and tgt and src != tgt and (src, tgt) not in seen_edges:
                seen_edges.add((src, tgt))
                edge_id += 1
                is_active = nodes_dict[src].get("group") in active_groups and nodes_dict[tgt].get("group") in active_groups
                edges_list.append(
                    cls._build_edge_entry(
                        edge_id=f"e{edge_id}",
                        source=src,
                        target=tgt,
                        label=data.get("relation", "IMPORTS"),
                        color="rgba(249, 115, 22, 0.72)" if is_active else "rgba(148, 163, 184, 0.28)",
                        highlight_color="#fb923c" if is_active else "#60a5fa",
                        width=2.0 if is_active else 1.2,
                        edge_kind="import",
                    )
                )

        connected_nodes = {e["from"] for e in edges_list}.union({e["to"] for e in edges_list})
        gz_nodes = [nid for nid, d in nodes_dict.items() if d.get("group") == "ground_zero"]

        # Link target file module to its Ground Zero symbol if present and unconnected
        for gz in gz_nodes:
            if nodes_dict[gz].get("nodeKind") != "module" and gz not in connected_nodes:
                file_cand = next(
                    (fn for fn in gz_nodes if nodes_dict[fn].get("nodeKind") == "module"),
                    None,
                )
                if file_cand and (file_cand, gz) not in seen_edges and (gz, file_cand) not in seen_edges:
                    seen_edges.add((file_cand, gz))
                    edge_id += 1
                    edges_list.append(
                        cls._build_edge_entry(
                            edge_id=f"e_gz_{edge_id}",
                            source=file_cand,
                            target=gz,
                            label="DEFINES",
                            color="rgba(248, 113, 113, 0.45)",
                            highlight_color="#f87171",
                            width=1.4,
                            dashes=[3, 4],
                            edge_kind="defines",
                        )
                    )
                    connected_nodes.add(file_cand)
                    connected_nodes.add(gz)

        for comp in report.affected_components:
            nid = comp.symbol_name if comp.symbol_name in nodes_dict else _resolve_to_node_id(comp.symbol_name)
            if not nid or nid in connected_nodes:
                continue

            target_cand = None
            if comp.dependency_path and len(comp.dependency_path) >= 2:
                for step in reversed(comp.dependency_path[:-1]):
                    step_nid = _resolve_to_node_id(step)
                    if step_nid and step_nid != nid:
                        target_cand = step_nid
                        break

            if not target_cand and gz_nodes:
                target_cand = gz_nodes[0]

            if target_cand and (nid, target_cand) not in seen_edges and nid != target_cand:
                seen_edges.add((nid, target_cand))
                edge_id += 1
                edges_list.append(
                    cls._build_edge_entry(
                        edge_id=f"e_path_{edge_id}",
                        source=nid,
                        target=target_cand,
                        label="DEPENDS_ON",
                        color="rgba(249, 115, 22, 0.72)",
                        highlight_color="#fb923c",
                        width=1.8,
                        dashes=True,
                        edge_kind="call",
                    )
                )
                connected_nodes.add(nid)
                connected_nodes.add(target_cand)

        return cls._render_vis_canvas(
            nodes=list(nodes_dict.values()),
            edges=edges_list,
            height=height,
            title=title or "Interactive Blast Radius Graph",
            mode="impact",
        )

    _CANONICAL_LANGUAGE_NAMES = {
        "python": "Python",
        "javascript": "JavaScript",
        "typescript": "TypeScript",
        "c": "C/C++",
        "cpp": "C/C++",
        "c++": "C/C++",
        "c/c++ header": "C/C++",
        "arduino": "Arduino/C++",
        "arduino/c++": "Arduino/C++",
        "go": "Go",
        "rust": "Rust",
        "java": "Java",
        "sql": "SQL",
        "shell": "Shell",
        "config": "Config",
    }

    @classmethod
    def _canonical_language_name(cls, lang: str) -> str:
        """Normalizes language labels so symbol and file languages deduplicate in legends."""
        cleaned = (lang or "Unknown").strip()
        return cls._CANONICAL_LANGUAGE_NAMES.get(cleaned.lower(), cleaned.title())

    @classmethod
    def _architecture_symbol_label(cls, s: Any) -> str:
        """Formats a concise readable label, disambiguating class methods cleanly."""
        if s.symbol_type == SymbolType.METHOD and "." in s.qualified_name:
            parts = s.qualified_name.split(".")
            if len(parts) >= 2:
                candidate = f"{parts[-2]}.{parts[-1]}"
                return candidate if len(candidate) <= 28 else f"{parts[-2][:12]}.{parts[-1]}"
        return s.name

    @classmethod
    def generate_architecture_graph_html(
        cls,
        graph: CodeGraph,
        height: int = 650,
        max_nodes: int = 40,
    ) -> str:
        """Generates an interactive dark-slate architecture graph of defined internal symbols and modules."""
        nodes_dict: Dict[str, Dict[str, Any]] = {}
        edges_list: List[Dict[str, Any]] = []
        present_languages: Dict[str, str] = {}

        top_symbols = graph.get_top_symbols(limit=max_nodes * 2, exclude_tests=True)
        added_symbols = 0
        for s, pr_score in top_symbols:
            if added_symbols >= max_nodes:
                break
            if s.name.startswith("__"):
                continue

            lang_disp = cls._canonical_language_name(s.language)
            lang_key = s.language.lower()
            accent = cls.LANGUAGE_COLORS.get(lang_key, "#3b82f6")
            core = cls._LANGUAGE_CORE_COLORS.get(lang_key, "#1e293b")
            present_languages.setdefault(lang_disp, accent)

            is_cls = s.symbol_type in cls._CLASS_SYMBOL_TYPES
            node_size = int(max(11, min(22, 11 + pr_score * 260))) + (3 if is_cls else 0)

            tooltip_html = cls._build_node_tooltip(
                name=s.qualified_name,
                role=f"Core Component (PageRank: {pr_score:.4f})",
                role_color=accent,
                language=lang_disp,
                lines_str=f"{s.line_start}-{s.line_end} ({s.line_end - s.line_start + 1} lines)",
                complexity=s.complexity,
                risk_flags=[],
                file_path=s.file_path,
                symbol_type=s.symbol_type.value,
            )
            nodes_dict[s.qualified_name] = cls._build_node_entry(
                node_id=s.qualified_name,
                label=cls._architecture_symbol_label(s),
                color={
                    "background": core,
                    "border": accent,
                    "highlight": {"background": accent, "border": "#f8fafc"},
                    "hover": {"background": core, "border": "#f8fafc"},
                },
                size=node_size,
                shape="diamond" if is_cls else "dot",
                tooltip_html=tooltip_html,
                border_width=2,
                font_size=12,
                node_kind="class" if is_cls else "symbol",
            )
            added_symbols += 1

        for f in sorted(graph.file_level_graph.nodes):
            clean_f = f.replace("\\", "/")
            if (
                clean_f in nodes_dict
                or Path(clean_f).stem.startswith("__")
                or RepoManager.is_test_file(clean_f)
            ):
                continue
            raw_lang = RepoManager.detect_language(clean_f)
            lang_disp = cls._canonical_language_name(raw_lang)
            lang_key = raw_lang.lower()
            accent = cls.LANGUAGE_COLORS.get(lang_key, "#64748b")
            present_languages.setdefault(lang_disp, accent)

            tooltip_html = cls._build_node_tooltip(
                name=Path(clean_f).name,
                role="File Module",
                role_color=accent,
                language=lang_disp,
                lines_str="File Module",
                complexity=1,
                risk_flags=[],
                file_path=clean_f,
                symbol_type="File",
            )
            nodes_dict[clean_f] = cls._build_node_entry(
                node_id=clean_f,
                label=Path(clean_f).name,
                color={
                    "background": "#161f2e",
                    "border": accent,
                    "highlight": {"background": "#1e293b", "border": "#f8fafc"},
                    "hover": {"background": "#1e293b", "border": "#f8fafc"},
                },
                size=16,
                shape="box",
                tooltip_html=tooltip_html,
                border_width=1.8,
                font_size=12,
                font_color="#f1f5f9",
                bold=True,
                node_kind="module",
            )

        edge_id = 0
        seen_edges: Set[Tuple[str, str]] = set()
        node_keys = set(nodes_dict.keys())

        for u, v, data in graph.graph.edges(data=True):
            if u in node_keys and v in node_keys and u != v and (u, v) not in seen_edges:
                seen_edges.add((u, v))
                edge_id += 1
                rel = data.get("edge_type", "CALLS")
                is_defines = rel == "DEFINES"
                edges_list.append(
                    cls._build_edge_entry(
                        edge_id=f"e{edge_id}",
                        source=u,
                        target=v,
                        label=rel,
                        color="rgba(100, 116, 139, 0.16)" if is_defines else "rgba(148, 163, 184, 0.42)",
                        highlight_color="#60a5fa",
                        width=0.8 if is_defines else 1.4,
                        dashes=[3, 4] if is_defines else False,
                        arrow_scale=0.45 if is_defines else 0.6,
                        edge_kind="defines" if is_defines else "call",
                    )
                )

        for u, v, data in graph.file_level_graph.edges(data=True):
            u_c = u.replace("\\", "/")
            v_c = v.replace("\\", "/")
            if u_c in node_keys and v_c in node_keys and u_c != v_c and (u_c, v_c) not in seen_edges:
                seen_edges.add((u_c, v_c))
                edge_id += 1
                edges_list.append(
                    cls._build_edge_entry(
                        edge_id=f"e{edge_id}",
                        source=u_c,
                        target=v_c,
                        label=data.get("relation", "IMPORTS"),
                        color="rgba(96, 165, 250, 0.48)",
                        highlight_color="#93c5fd",
                        width=1.6,
                        arrow_scale=0.65,
                        edge_kind="import",
                    )
                )

        return cls._render_vis_canvas(
            nodes=list(nodes_dict.values()),
            edges=edges_list,
            height=height,
            title="Architecture Knowledge Graph (PageRank Weighted)",
            mode="architecture",
            language_legend=list(present_languages.items()),
        )

    @staticmethod
    def _safe_script_json(data: Any) -> str:
        """Serializes data to JSON with <, >, and & escaped for safe inline <script> embedding."""
        return (
            json.dumps(data)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
        )

    @staticmethod
    def _build_legend_html(mode: str, language_legend: Optional[List[Tuple[str, str]]] = None) -> str:
        """Builds a compact bottom footer legend tailored to impact or architecture graphs."""
        if mode == "architecture":
            items = []
            for lang_name, color_hex in (language_legend or [])[:6]:
                items.append(
                    f'<span class="legend-item">'
                    f'<span class="dot" style="background:{html.escape(color_hex)};"></span>'
                    f'{html.escape(lang_name)}</span>'
                )
            lang_html = "".join(items)
            return f"""
            <div class="legend-bar">
                <div class="legend-left">
                    <span class="legend-title">Architecture:</span>
                    {lang_html}
                    <span class="legend-sep">|</span>
                    <span class="legend-muted">Box = Module · Diamond = Class · Dot = Function</span>
                </div>
                <div class="legend-hint">Click node to isolate · Hover for details</div>
            </div>
            """.strip()

        return """
        <div class="legend-bar">
            <div class="legend-left">
                <span class="legend-title">Impact Tiers:</span>
                <span class="legend-item"><span class="dot red"></span> Ground Zero (Modified)</span>
                <span class="legend-item"><span class="dot orange"></span> Depth 1 (Direct)</span>
                <span class="legend-item"><span class="dot yellow"></span> Depth 2+ (Transitive)</span>
                <span class="legend-item"><span class="dot gray"></span> Context</span>
            </div>
            <div class="legend-hint">Click node to isolate · Hover for details</div>
        </div>
        """.strip()

    @classmethod
    def _render_vis_canvas(
        cls,
        nodes: List[Dict[str, Any]],
        edges: List[Dict[str, Any]],
        height: int,
        title: str,
        mode: str = "impact",
        language_legend: Optional[List[Tuple[str, str]]] = None,
    ) -> str:
        """Assembles standalone dark-slate HTML document with flex chrome, O(1) lookup, and neighborhood isolation."""
        nodes_json = cls._safe_script_json(nodes)
        edges_json = cls._safe_script_json(edges)
        legend_html = cls._build_legend_html(mode, language_legend)

        modules_btn_html = (
            '<button id="btn-modules" class="btn" title="Toggle between file modules only and full symbol graph">Modules</button>'
            if mode == "architecture"
            else ""
        )

        html_template = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>{html.escape(title)}</title>
    <script type="text/javascript" src="https://unpkg.com/vis-network@9.1.9/standalone/umd/vis-network.min.js"></script>
    <script type="text/javascript">
        if (typeof vis === "undefined") {{
            document.write('<script src="https://cdnjs.cloudflare.com/ajax/libs/vis-network/9.1.9/standalone/umd/vis-network.min.js"><\\/script>');
        }}
    </script>
    <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            background: {cls.CANVAS_BG};
            color: {cls.TEXT_PRIMARY};
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            overflow: hidden;
            width: 100%;
            height: {height}px;
        }}
        #container {{
            width: 100%;
            height: 100%;
            display: flex;
            flex-direction: column;
            background: {cls.CANVAS_BG};
            border: 1px solid {cls.BORDER_COLOR};
            border-radius: 8px;
            overflow: hidden;
        }}
        .controls-bar {{
            flex: 0 0 auto;
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 6px;
            padding: 7px 10px;
            background: {cls.SURFACE_BG};
            border-bottom: 1px solid {cls.BORDER_COLOR};
        }}
        .controls-left, .controls-right {{
            display: flex;
            align-items: center;
            gap: 5px;
        }}
        .search-input {{
            background: {cls.CANVAS_BG};
            border: 1px solid {cls.BORDER_COLOR};
            color: {cls.TEXT_PRIMARY};
            font-size: 12px;
            padding: 4px 9px;
            border-radius: 6px;
            outline: none;
            width: 150px;
            transition: border-color 0.15s, width 0.15s;
        }}
        .search-input::placeholder {{ color: {cls.TEXT_MUTED}; }}
        .search-input:focus {{
            border-color: #3b82f6;
            box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.2);
            width: 185px;
        }}
        .count-pill {{
            font-size: 11px;
            color: {cls.TEXT_MUTED};
            background: {cls.CANVAS_BG};
            border: 1px solid {cls.BORDER_COLOR};
            padding: 4px 7px;
            border-radius: 6px;
            white-space: nowrap;
        }}
        .btn {{
            background: {cls.CANVAS_BG};
            border: 1px solid {cls.BORDER_COLOR};
            color: {cls.TEXT_PRIMARY};
            font-size: 11px;
            font-weight: 500;
            padding: 4px 8px;
            border-radius: 6px;
            cursor: pointer;
            transition: background 0.15s, border-color 0.15s, color 0.15s;
            user-select: none;
            white-space: nowrap;
        }}
        .btn:hover {{
            background: #1f2937;
            border-color: #3b4963;
        }}
        .btn.active {{
            background: #1d4ed8;
            border-color: #3b82f6;
            color: #ffffff;
        }}
        .canvas-wrap {{
            flex: 1 1 auto;
            min-height: 0;
            position: relative;
            background-color: {cls.CANVAS_BG};
            background-image:
                linear-gradient(rgba(148, 163, 184, 0.04) 1px, transparent 1px),
                linear-gradient(90deg, rgba(148, 163, 184, 0.04) 1px, transparent 1px);
            background-size: 28px 28px;
        }}
        #network-canvas {{
            width: 100%;
            height: 100%;
        }}
        #focus-pill {{
            position: absolute;
            top: 10px;
            right: 12px;
            display: none;
            align-items: center;
            gap: 8px;
            background: rgba(22, 27, 34, 0.94);
            border: 1px solid #3b82f6;
            color: {cls.TEXT_PRIMARY};
            font-size: 11px;
            padding: 5px 10px;
            border-radius: 6px;
            z-index: 20;
        }}
        #focus-clear {{
            background: none;
            border: none;
            color: #93c5fd;
            cursor: pointer;
            font-weight: 600;
            font-size: 11px;
            padding: 0 2px;
        }}
        .legend-bar {{
            flex: 0 0 auto;
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 10px;
            background: {cls.SURFACE_BG};
            padding: 6px 12px;
            border-top: 1px solid {cls.BORDER_COLOR};
            color: #cbd5e1;
            font-size: 11px;
        }}
        .legend-left {{
            display: flex;
            align-items: center;
            flex-wrap: wrap;
            gap: 12px;
        }}
        .legend-title {{ font-weight: 600; color: {cls.TEXT_PRIMARY}; }}
        .legend-item {{ display: flex; align-items: center; gap: 5px; }}
        .legend-sep {{ color: {cls.BORDER_COLOR}; }}
        .legend-muted, .legend-hint {{ color: {cls.TEXT_MUTED}; font-size: 11px; }}
        .dot {{ width: 9px; height: 9px; border-radius: 50%; display: inline-block; }}
        .dot.red {{ background: #dc2626; }}
        .dot.orange {{ background: #ea580c; }}
        .dot.yellow {{ background: #ca8a04; }}
        .dot.gray {{ background: #64748b; }}

        #custom-tooltip {{
            position: absolute;
            display: none;
            background: {cls.SURFACE_BG};
            border: 1px solid #334155;
            border-radius: 8px;
            padding: 10px 14px;
            box-shadow: 0 12px 28px rgba(0, 0, 0, 0.55);
            pointer-events: none;
            z-index: 100;
            max-width: 340px;
        }}
    </style>
</head>
<body>
    <div id="container">
        <div class="controls-bar">
            <div class="controls-left">
                <input id="node-search" class="search-input" type="text" placeholder="Search nodes..." />
                <span id="graph-counts" class="count-pill"></span>
            </div>
            <div class="controls-right">
                {modules_btn_html}
                <button id="btn-layout" class="btn" title="Switch between Force and Hierarchical Tree layout">Tree</button>
                <button id="btn-labels" class="btn" title="Toggle relationship labels on edges">Labels</button>
                <button id="btn-physics" class="btn" title="Toggle physics simulation">Pause</button>
                <button id="btn-zoom-in" class="btn" title="Zoom In">+</button>
                <button id="btn-zoom-out" class="btn" title="Zoom Out">-</button>
                <button id="btn-fit" class="btn" title="Fit Graph to Screen">Fit</button>
            </div>
        </div>

        <div class="canvas-wrap">
            <div id="network-canvas"></div>
            <div id="focus-pill">
                <span id="focus-label"></span>
                <button id="focus-clear" title="Show all nodes">Reset</button>
            </div>
            <div id="custom-tooltip"></div>
        </div>

        {legend_html}
    </div>

    <script type="text/javascript">
        (function() {{
            var rawNodes = {nodes_json};
            var rawEdges = {edges_json};

            var nodeById = {{}};
            for (var i = 0; i < rawNodes.length; i++) {{
                nodeById[rawNodes[i].id] = rawNodes[i];
            }}
            var edgeById = {{}};
            for (var j = 0; j < rawEdges.length; j++) {{
                edgeById[rawEdges[j].id] = rawEdges[j];
            }}

            var container = document.getElementById("network-canvas");
            var countsEl = document.getElementById("graph-counts");
            var tooltipEl = document.getElementById("custom-tooltip");
            var focusPill = document.getElementById("focus-pill");
            var focusLabel = document.getElementById("focus-label");
            var focusClearBtn = document.getElementById("focus-clear");
            var searchInput = document.getElementById("node-search");
            var modulesBtn = document.getElementById("btn-modules");
            var layoutBtn = document.getElementById("btn-layout");
            var labelsBtn = document.getElementById("btn-labels");
            var physicsBtn = document.getElementById("btn-physics");
            var zoomInBtn = document.getElementById("btn-zoom-in");
            var zoomOutBtn = document.getElementById("btn-zoom-out");
            var fitBtn = document.getElementById("btn-fit");

            countsEl.textContent = rawNodes.length + " nodes · " + rawEdges.length + " edges";

            if (!rawNodes || rawNodes.length === 0) {{
                container.innerHTML = '<div style="display:flex;justify-content:center;align-items:center;height:100%;color:#94a3b8;flex-direction:column;font-size:13px;padding:20px;text-align:center;">' +
                    '<h4 style="color:#e6edf3;margin-bottom:6px;">No Components in Graph</h4>' +
                    '<p style="color:#8b949e;">No modified or impacted components were detected.</p>' +
                    '</div>';
                return;
            }}

            if (typeof vis === "undefined") {{
                container.innerHTML = '<div style="display:flex;justify-content:center;align-items:center;height:100%;color:#94a3b8;flex-direction:column;text-align:center;padding:20px;">' +
                    '<h3 style="color:#e6edf3;margin-bottom:8px;">Knowledge Graph (' + rawNodes.length + ' nodes, ' + rawEdges.length + ' edges)</h3>' +
                    '<p>Ground Zero: <b style="color:#dc2626;">' + rawNodes.filter(function(n){{return n.group==='ground_zero';}}).length + '</b> | ' +
                    'Depth 1: <b style="color:#ea580c;">' + rawNodes.filter(function(n){{return n.group==='depth_1';}}).length + '</b> | ' +
                    'Depth 2+: <b style="color:#ca8a04;">' + rawNodes.filter(function(n){{return n.group==='depth_2_plus';}}).length + '</b></p>' +
                    '</div>';
                return;
            }}

            var nodesDataSet = new vis.DataSet(rawNodes);
            var edgesDataSet = new vis.DataSet(rawEdges);
            var data = {{ nodes: nodesDataSet, edges: edgesDataSet }};

            var forcePhysicsOptions = {{
                enabled: true,
                solver: 'barnesHut',
                barnesHut: {{
                    gravitationalConstant: -2400,
                    centralGravity: 0.45,
                    springLength: 95,
                    springConstant: 0.04,
                    damping: 0.4,
                    avoidOverlap: 0.85
                }},
                stabilization: {{
                    enabled: true,
                    iterations: 220,
                    updateInterval: 25,
                    fit: true
                }}
            }};

            var options = {{
                nodes: {{
                    borderWidth: 2,
                    shadow: {{ enabled: true, color: 'rgba(0,0,0,0.35)', size: 8, x: 0, y: 2 }},
                    font: {{
                        color: '#e6edf3',
                        face: "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif",
                        size: 12
                    }},
                    scaling: {{
                        label: {{
                            enabled: true,
                            min: 9,
                            max: 14,
                            drawThreshold: 1
                        }}
                    }}
                }},
                edges: {{
                    smooth: {{ type: 'continuous', roundness: 0.25 }},
                    shadow: {{ enabled: false }}
                }},
                layout: {{
                    hierarchical: {{ enabled: false }}
                }},
                physics: forcePhysicsOptions,
                interaction: {{
                    hover: true,
                    dragNodes: true,
                    dragView: true,
                    zoomView: true,
                    hoverConnectedEdges: true,
                    tooltipDelay: 50
                }}
            }};

            var network = new vis.Network(container, data, options);
            var physicsRunning = true;
            var treeMode = false;
            var showEdgeLabels = false;
            var modulesOnly = false;
            var focusedNodeId = null;
            var hoveredEdgeId = null;
            var searchQuery = "";

            function fitGraph(animate) {{
                network.fit({{
                    animation: animate ? {{ duration: 300, easingFunction: 'easeInOutQuad' }} : false
                }});
            }}

            function isNodeVisible(node) {{
                if (!modulesOnly) return true;
                return node.nodeKind === "module";
            }}

            function applyVisualState() {{
                var visibleIds = {{}};
                var activeNeighbors = {{}};
                var matchedId = null;
                var visibleNodeCount = 0;
                var visibleEdgeCount = 0;

                rawNodes.forEach(function(n) {{
                    if (isNodeVisible(n)) {{
                        visibleIds[n.id] = true;
                        visibleNodeCount++;
                    }}
                }});

                if (focusedNodeId && !visibleIds[focusedNodeId]) {{
                    focusedNodeId = null;
                }}

                if (focusedNodeId) {{
                    activeNeighbors[focusedNodeId] = true;
                    rawEdges.forEach(function(e) {{
                        if (!visibleIds[e.from] || !visibleIds[e.to]) return;
                        if (e.from === focusedNodeId) activeNeighbors[e.to] = true;
                        if (e.to === focusedNodeId) activeNeighbors[e.from] = true;
                    }});
                    var focusedNode = nodeById[focusedNodeId];
                    focusLabel.textContent = "Focused: " + (focusedNode ? focusedNode.label : focusedNodeId);
                    focusPill.style.display = "flex";
                }} else {{
                    focusPill.style.display = "none";
                }}

                var nodeUpdates = [];
                rawNodes.forEach(function(orig) {{
                    var hidden = !visibleIds[orig.id];
                    if (hidden) {{
                        nodeUpdates.push({{ id: orig.id, hidden: true }});
                        return;
                    }}

                    var opacity = 1.0;
                    var color = orig.color;
                    var borderWidth = orig.borderWidth || 2;

                    if (focusedNodeId) {{
                        if (orig.id === focusedNodeId) {{
                            opacity = 1.0;
                            borderWidth = 3;
                        }} else if (activeNeighbors[orig.id]) {{
                            opacity = 1.0;
                        }} else {{
                            opacity = 0.14;
                        }}
                    }} else if (searchQuery) {{
                        var lbl = (orig.label || "").toLowerCase();
                        var idStr = String(orig.id).toLowerCase();
                        if (lbl.indexOf(searchQuery) !== -1 || idStr.indexOf(searchQuery) !== -1) {{
                            matchedId = orig.id;
                            color = {{ background: '#1d4ed8', border: '#60a5fa' }};
                            opacity = 1.0;
                        }} else {{
                            opacity = 0.16;
                        }}
                    }}

                    nodeUpdates.push({{
                        id: orig.id,
                        hidden: false,
                        color: color,
                        opacity: opacity,
                        borderWidth: borderWidth
                    }});
                }});
                if (nodeUpdates.length > 0) nodesDataSet.update(nodeUpdates);

                var edgeUpdates = [];
                rawEdges.forEach(function(origEdge) {{
                    var hidden = !visibleIds[origEdge.from] || !visibleIds[origEdge.to];
                    if (hidden) {{
                        edgeUpdates.push({{ id: origEdge.id, hidden: true }});
                        return;
                    }}
                    visibleEdgeCount++;

                    var labelText = showEdgeLabels ? (origEdge.rawLabel || "") : "";
                    var edgeColor = origEdge.baseColor || "rgba(148, 163, 184, 0.35)";
                    var edgeWidth = origEdge.baseWidth || 1.3;

                    if (focusedNodeId) {{
                        var touchesFocus = (origEdge.from === focusedNodeId || origEdge.to === focusedNodeId);
                        if (touchesFocus) {{
                            labelText = origEdge.rawLabel || "";
                            edgeColor = "#60a5fa";
                            edgeWidth = 2.2;
                        }} else {{
                            labelText = "";
                            edgeColor = "rgba(148, 163, 184, 0.06)";
                            edgeWidth = 0.7;
                        }}
                    }} else if (hoveredEdgeId === origEdge.id) {{
                        labelText = origEdge.rawLabel || "";
                        edgeColor = "#60a5fa";
                        edgeWidth = Math.max(2.0, edgeWidth);
                    }}

                    edgeUpdates.push({{
                        id: origEdge.id,
                        hidden: false,
                        label: labelText,
                        color: {{ color: edgeColor, highlight: "#60a5fa", hover: "#60a5fa" }},
                        width: edgeWidth
                    }});
                }});
                if (edgeUpdates.length > 0) edgesDataSet.update(edgeUpdates);

                countsEl.textContent = visibleNodeCount + " nodes · " + visibleEdgeCount + " edges";
                return matchedId;
            }}

            if (modulesBtn) {{
                modulesBtn.addEventListener("click", function() {{
                    modulesOnly = !modulesOnly;
                    modulesBtn.classList.toggle("active", modulesOnly);
                    applyVisualState();
                    fitGraph(true);
                }});
            }}

            layoutBtn.addEventListener("click", function() {{
                treeMode = !treeMode;
                layoutBtn.classList.toggle("active", treeMode);
                if (treeMode) {{
                    physicsRunning = false;
                    physicsBtn.textContent = "Physics";
                    physicsBtn.classList.remove("active");
                    network.setOptions({{
                        physics: {{ enabled: false }},
                        layout: {{
                            hierarchical: {{
                                enabled: true,
                                direction: 'LR',
                                sortMethod: 'directed',
                                levelSeparation: 185,
                                nodeSpacing: 110,
                                treeSpacing: 140
                            }}
                        }}
                    }});
                }} else {{
                    physicsRunning = true;
                    physicsBtn.textContent = "Pause";
                    network.setOptions({{
                        layout: {{ hierarchical: {{ enabled: false }} }},
                        physics: forcePhysicsOptions
                    }});
                    network.stabilize(160);
                }}
                fitGraph(true);
            }});

            labelsBtn.addEventListener("click", function() {{
                showEdgeLabels = !showEdgeLabels;
                labelsBtn.classList.toggle("active", showEdgeLabels);
                applyVisualState();
            }});

            physicsBtn.addEventListener("click", function() {{
                physicsRunning = !physicsRunning;
                network.setOptions({{ physics: {{ enabled: physicsRunning }} }});
                physicsBtn.textContent = physicsRunning ? "Pause" : "Physics";
                physicsBtn.classList.toggle("active", physicsRunning);
            }});

            zoomInBtn.addEventListener("click", function() {{
                network.moveTo({{ scale: network.getScale() * 1.25, animation: {{ duration: 180 }} }});
            }});
            zoomOutBtn.addEventListener("click", function() {{
                network.moveTo({{ scale: network.getScale() / 1.25, animation: {{ duration: 180 }} }});
            }});
            fitBtn.addEventListener("click", function() {{
                fitGraph(true);
            }});

            focusClearBtn.addEventListener("click", function() {{
                focusedNodeId = null;
                applyVisualState();
            }});

            searchInput.addEventListener("input", function(e) {{
                searchQuery = e.target.value.trim().toLowerCase();
                focusedNodeId = null;
                var matchedId = applyVisualState();
                if (matchedId) {{
                    network.focus(matchedId, {{
                        scale: 1.15,
                        animation: {{ duration: 280, easingFunction: 'easeInOutQuad' }}
                    }});
                }}
            }});

            network.on("click", function(params) {{
                if (params.nodes && params.nodes.length > 0) {{
                    var clickedId = params.nodes[0];
                    focusedNodeId = (focusedNodeId === clickedId) ? null : clickedId;
                }} else {{
                    focusedNodeId = null;
                }}
                applyVisualState();
            }});

            network.on("hoverEdge", function(params) {{
                hoveredEdgeId = params.edge;
                applyVisualState();
            }});
            network.on("blurEdge", function() {{
                hoveredEdgeId = null;
                applyVisualState();
            }});

            network.on("hoverNode", function(params) {{
                var nodeData = nodesDataSet.get(params.node);
                if (nodeData && nodeData.tooltipHtml) {{
                    tooltipEl.innerHTML = nodeData.tooltipHtml;
                    tooltipEl.style.display = "block";
                    if (params.pointer && params.pointer.DOM) {{
                        var rect = container.getBoundingClientRect();
                        var x = params.pointer.DOM.x + 16;
                        var y = params.pointer.DOM.y + 16;
                        if (x + 340 > rect.width) x = params.pointer.DOM.x - 350;
                        if (y + 220 > rect.height) y = params.pointer.DOM.y - 220;
                        tooltipEl.style.left = Math.max(10, x) + "px";
                        tooltipEl.style.top = Math.max(10, y) + "px";
                    }}
                }}
            }});

            network.on("blurNode", function() {{
                tooltipEl.style.display = "none";
            }});

            container.addEventListener("mousemove", function(e) {{
                if (tooltipEl.style.display === "block") {{
                    var rect = container.getBoundingClientRect();
                    var x = e.clientX - rect.left + 16;
                    var y = e.clientY - rect.top + 16;
                    if (x + 340 > rect.width) x = e.clientX - rect.left - 350;
                    if (y + 220 > rect.height) y = e.clientY - rect.top - 220;
                    tooltipEl.style.left = Math.max(10, x) + "px";
                    tooltipEl.style.top = Math.max(10, y) + "px";
                }}
            }});

            network.on("stabilizationIterationsDone", function() {{
                physicsRunning = false;
                network.setOptions({{ physics: {{ enabled: false }} }});
                physicsBtn.textContent = "Physics";
                physicsBtn.classList.remove("active");
                fitGraph(false);
            }});

            window.addEventListener("resize", function() {{
                fitGraph(false);
            }});
        }})();
    </script>
</body>
</html>
        """.strip()

        return html_template
