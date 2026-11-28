"""
Code Knowledge Graph Interactive Visualizer
Generates interactive force-directed graphs using vis-network embedded in Streamlit.
Visual node styling:
- Ground Zero (Modified file/symbol) in Crimson (#dc2626)
- Direct dependents (Depth 1) in Amber/Orange (#ea580c)
- Transitive dependents (Depth 2+) in Gold (#ca8a04)
- Surrounding components in Slate (#64748b)

Interactive features: physics layout, drag/pan/zoom, O(1) search filter, physics toggle,
and tooltips with symbol names, language, lines, cyclomatic complexity, and risk flags.
"""

import html
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from codebase_doctor.graph import CodeGraph
from codebase_doctor.models import ChangesetImpactReport, ImpactReport
from codebase_doctor.repo_manager import RepoManager


class GraphVisualizer:
    """Renders interactive force-directed graph HTML for Codebase Doctor."""

    COLOR_GROUND_ZERO = {
        "background": "#dc2626",
        "border": "#991b1b",
        "highlight": {"background": "#ef4444", "border": "#991b1b"},
        "hover": {"background": "#ef4444", "border": "#991b1b"},
    }
    COLOR_DEPTH_1 = {
        "background": "#ea580c",
        "border": "#9a3412",
        "highlight": {"background": "#f97316", "border": "#9a3412"},
        "hover": {"background": "#f97316", "border": "#9a3412"},
    }
    COLOR_DEPTH_2_PLUS = {
        "background": "#ca8a04",
        "border": "#854d0e",
        "highlight": {"background": "#eab308", "border": "#854d0e"},
        "hover": {"background": "#eab308", "border": "#854d0e"},
    }
    COLOR_SURROUNDING = {
        "background": "#64748b",
        "border": "#475569",
        "highlight": {"background": "#94a3b8", "border": "#334155"},
        "hover": {"background": "#94a3b8", "border": "#334155"},
    }

    # Language color palette for global architecture view
    LANGUAGE_COLORS = {
        "python": "#2563eb",
        "c": "#be185d",
        "cpp": "#dc2626",
        "c++": "#dc2626",
        "arduino": "#059669",
        "arduino/c++": "#059669",
        "javascript": "#d97706",
        "typescript": "#4f46e5",
        "java": "#ea580c",
        "go": "#0891b2",
        "rust": "#b91c1c",
        "sql": "#7c3aed",
        "shell": "#4d7c0f",
        "config": "#64748b",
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
        """Constructs clean HTML content for node hover tooltips."""
        if risk_flags:
            risk_items = "".join(
                f"<li style='color:#b91c1c; margin-bottom:2px;'>{html.escape(r)}</li>"
                for r in risk_flags[:4]
            )
            if len(risk_flags) > 4:
                risk_items += f"<li style='color:#64748b;'>+{len(risk_flags) - 4} more</li>"
            risks_html = f"<ul style='margin:4px 0 0 16px; padding:0;'>{risk_items}</ul>"
        else:
            risks_html = "<span style='color:#15803d;'>Clean (0 risk flags)</span>"

        comp_color = "#b91c1c" if complexity >= 10 else ("#b45309" if complexity >= 5 else "#15803d")
        file_row = (
            f'<div style="margin-bottom: 3px;"><span style="color: #475569; font-weight: 600;">File:</span> '
            f'<code style="background:#f1f5f9; padding:1px 4px; border-radius:3px;">{html.escape(file_path)}</code></div>'
            if file_path
            else ""
        )

        return f"""
<div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; font-size: 12px; line-height: 1.5; color: #0f172a;">
    <div style="font-size: 13px; font-weight: 700; color: #0f172a; border-bottom: 1px solid #e2e8f0; padding-bottom: 4px; margin-bottom: 6px;">
        {html.escape(name)}
    </div>
    <div style="margin-bottom: 3px;">
        <span style="color: #475569; font-weight: 600;">Status:</span>
        <span style="color: {role_color}; font-weight: 600; background: #f1f5f9; padding: 1px 6px; border-radius: 4px;">{html.escape(role)}</span>
    </div>
    <div style="margin-bottom: 3px;"><span style="color: #475569; font-weight: 600;">Type:</span> {html.escape(symbol_type)}</div>
    {file_row}
    <div style="margin-bottom: 3px;"><span style="color: #475569; font-weight: 600;">Language:</span> {html.escape(language)}</div>
    <div style="margin-bottom: 3px;"><span style="color: #475569; font-weight: 600;">Lines:</span> {html.escape(lines_str)}</div>
    <div style="margin-bottom: 4px;"><span style="color: #475569; font-weight: 600;">Cyclomatic Complexity:</span> <b style="color: {comp_color};">{complexity}</b></div>
    <div style="margin-top: 6px; border-top: 1px solid #e2e8f0; padding-top: 4px;">
        <span style="color: #475569; font-weight: 600;">Risk Flags:</span>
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
        border_width: int = 2,
        font_size: int = 11,
        font_color: Optional[str] = None,
        bold: bool = False,
        group: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Builds a uniform vis-network node dictionary."""
        resolved_font_color = font_color or ("#ffffff" if shape == "box" else "#0f172a")
        font_cfg: Dict[str, Any] = {
            "color": resolved_font_color,
            "face": "ui-monospace, SFMono-Regular, Menlo, monospace",
            "size": font_size,
        }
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
        }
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
        color: str = "#cbd5e1",
        highlight_color: str = "#2563eb",
        width: float = 1.2,
        dashes: bool = False,
        font_size: int = 9,
    ) -> Dict[str, Any]:
        """Builds a uniform vis-network edge dictionary."""
        entry: Dict[str, Any] = {
            "id": edge_id,
            "from": source,
            "to": target,
            "label": label,
            "color": {"color": color, "highlight": highlight_color, "hover": highlight_color},
            "width": width,
            "arrows": {"to": {"enabled": True, "scaleFactor": 0.75}},
            "font": {
                "color": "#64748b",
                "size": font_size,
                "face": "ui-monospace, SFMono-Regular, Menlo, monospace",
                "align": "top",
                "strokeWidth": 2,
                "strokeColor": "#f8fafc",
            },
        }
        if dashes:
            entry["dashes"] = True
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
                role_color="#dc2626",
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
                color=cls.COLOR_GROUND_ZERO,
                size=28,
                shape="box",
                tooltip_html=tooltip_html,
                border_width=2,
                font_size=12,
                font_color="#ffffff",
                bold=True,
                group="ground_zero",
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
                    role_color="#dc2626",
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
                    size=25,
                    shape="dot",
                    tooltip_html=tooltip_html,
                    border_width=2,
                    font_size=12,
                    bold=True,
                    group="ground_zero",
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
            role_color = "#ea580c" if is_depth_1 else "#ca8a04"
            group_name = "depth_1" if is_depth_1 else "depth_2_plus"
            size = 22 if is_depth_1 else 18
            badge = "1°" if is_depth_1 else f"{depth}°"

            sym = graph.get_symbol(name)
            sym_file = comp.file_path or (sym.file_path if sym else "")
            lang = (sym.language if sym else "") or RepoManager.detect_language(sym_file)
            lines_str = f"{sym.line_start}-{sym.line_end} ({sym.line_end - sym.line_start + 1} lines)" if sym else "File Module"
            comp_score = sym.complexity if sym else 1
            comp_risks = risks_by_file.get(sym_file.replace("\\", "/").lower(), [])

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
                label=f"{badge} {name}",
                color=color,
                size=size,
                shape="dot",
                tooltip_html=tooltip_html,
                border_width=2,
                font_size=11,
                group=group_name,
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
                role_color="#ea580c",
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
                color=cls.COLOR_DEPTH_1,
                size=20,
                shape="box",
                tooltip_html=tooltip_html,
                border_width=2,
                font_size=11,
                font_color="#ffffff",
                group="depth_1",
            )

        # 3. Surrounding Internal Components
        surrounding_count = 0
        max_surrounding = 20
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
                    role_color="#475569",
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
                    size=14,
                    shape="dot",
                    tooltip_html=tooltip_html,
                    border_width=1,
                    font_size=10,
                    font_color="#475569",
                    group="surrounding",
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
                edges_list.append(
                    cls._build_edge_entry(
                        edge_id=f"e{edge_id}",
                        source=src,
                        target=tgt,
                        label=data.get("edge_type", "CALLS"),
                        color="#ea580c" if is_active else "#cbd5e1",
                        width=2.2 if is_active else 1.0,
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
                        color="#ea580c" if is_active else "#cbd5e1",
                        width=2.2 if is_active else 1.0,
                    )
                )

        connected_nodes = {e["from"] for e in edges_list}.union({e["to"] for e in edges_list})
        gz_nodes = [nid for nid, d in nodes_dict.items() if d.get("group") == "ground_zero"]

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
                        color="#ea580c",
                        width=1.8,
                        dashes=True,
                    )
                )
                connected_nodes.add(nid)
                connected_nodes.add(target_cand)

        return cls._render_vis_canvas(
            nodes=list(nodes_dict.values()),
            edges=edges_list,
            height=height,
            title=title or "Interactive Blast Radius Force-Directed Graph",
            show_legend=True,
        )

    @classmethod
    def generate_architecture_graph_html(
        cls,
        graph: CodeGraph,
        height: int = 650,
        max_nodes: int = 60,
    ) -> str:
        """Generates an interactive force-directed architecture graph of defined internal symbols and modules."""
        nodes_dict: Dict[str, Dict[str, Any]] = {}
        edges_list: List[Dict[str, Any]] = []

        top_symbols = graph.get_top_symbols(limit=max_nodes * 2, exclude_tests=True)
        added_symbols = 0
        for s, pr_score in top_symbols:
            if added_symbols >= max_nodes:
                break
            if s.name.startswith("__"):
                continue

            lang = s.language.lower()
            lang_color = cls.LANGUAGE_COLORS.get(lang, "#2563eb")
            node_size = int(max(14, min(34, 12 + pr_score * 300)))

            tooltip_html = cls._build_node_tooltip(
                name=s.name,
                role=f"Core Component (PageRank: {pr_score:.4f})",
                role_color=lang_color,
                language=s.language,
                lines_str=f"{s.line_start}-{s.line_end} ({s.line_end - s.line_start + 1} lines)",
                complexity=s.complexity,
                risk_flags=[],
                file_path=s.file_path,
                symbol_type=s.symbol_type.value,
            )
            nodes_dict[s.qualified_name] = cls._build_node_entry(
                node_id=s.qualified_name,
                label=s.name,
                color={
                    "background": lang_color,
                    "border": "#334155",
                    "highlight": {"background": "#1d4ed8", "border": "#0f172a"},
                },
                size=node_size,
                shape="dot",
                tooltip_html=tooltip_html,
                border_width=2,
                font_size=11,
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
            lang = RepoManager.detect_language(clean_f).lower()
            lang_color = cls.LANGUAGE_COLORS.get(lang, "#64748b")
            tooltip_html = cls._build_node_tooltip(
                name=Path(clean_f).name,
                role="File Module",
                role_color=lang_color,
                language=RepoManager.detect_language(clean_f),
                lines_str="File Module",
                complexity=1,
                risk_flags=[],
                file_path=clean_f,
                symbol_type="File",
            )
            nodes_dict[clean_f] = cls._build_node_entry(
                node_id=clean_f,
                label=Path(clean_f).name,
                color={"background": lang_color, "border": "#334155"},
                size=17,
                shape="box",
                tooltip_html=tooltip_html,
                border_width=1,
                font_size=10,
                font_color="#ffffff",
            )

        edge_id = 0
        seen_edges: Set[Tuple[str, str]] = set()
        node_keys = set(nodes_dict.keys())

        for u, v, data in graph.graph.edges(data=True):
            if u in node_keys and v in node_keys and u != v and (u, v) not in seen_edges:
                seen_edges.add((u, v))
                edge_id += 1
                edges_list.append(
                    cls._build_edge_entry(
                        edge_id=f"e{edge_id}",
                        source=u,
                        target=v,
                        label=data.get("edge_type", "CALLS"),
                        color="#94a3b8",
                        width=1.2,
                        font_size=8,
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
                        color="#64748b",
                        width=1.5,
                        font_size=8,
                    )
                )

        return cls._render_vis_canvas(
            nodes=list(nodes_dict.values()),
            edges=edges_list,
            height=height,
            title="Architecture Knowledge Graph (PageRank Weighted)",
            show_legend=False,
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

    @classmethod
    def _render_vis_canvas(
        cls,
        nodes: List[Dict[str, Any]],
        edges: List[Dict[str, Any]],
        height: int,
        title: str,
        show_legend: bool = True,
    ) -> str:
        """Assembles standalone light-neutral HTML document with vis-network canvas and O(1) lookup controls."""
        nodes_json = cls._safe_script_json(nodes)
        edges_json = cls._safe_script_json(edges)

        legend_html = ""
        if show_legend:
            legend_html = """
            <div class="legend-bar">
                <span class="legend-title">Impact Tiers:</span>
                <span class="legend-item"><span class="dot red"></span> Ground Zero (Modified)</span>
                <span class="legend-item"><span class="dot orange"></span> Depth 1 (Direct)</span>
                <span class="legend-item"><span class="dot yellow"></span> Depth 2+ (Transitive)</span>
                <span class="legend-item"><span class="dot gray"></span> Surrounding</span>
            </div>
            """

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
            background: #f8fafc;
            color: #0f172a;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            overflow: hidden;
            width: 100%;
            height: {height}px;
            position: relative;
        }}
        #container {{
            width: 100%;
            height: 100%;
            position: relative;
            background: #f8fafc;
            border: 1px solid #e2e8f0;
            border-radius: 8px;
            overflow: hidden;
        }}
        #network-canvas {{
            width: 100%;
            height: 100%;
        }}
        .controls-bar {{
            position: absolute;
            top: 10px;
            left: 12px;
            right: 12px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            z-index: 10;
            pointer-events: none;
            gap: 10px;
        }}
        .controls-left, .controls-right {{
            display: flex;
            align-items: center;
            gap: 8px;
            pointer-events: auto;
        }}
        .search-input {{
            background: #ffffff;
            border: 1px solid #cbd5e1;
            color: #0f172a;
            font-size: 12px;
            padding: 6px 12px;
            border-radius: 6px;
            outline: none;
            width: 190px;
            transition: border-color 0.15s, width 0.15s;
        }}
        .search-input:focus {{
            border-color: #2563eb;
            box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.15);
            width: 230px;
        }}
        .btn {{
            background: #ffffff;
            border: 1px solid #cbd5e1;
            color: #0f172a;
            font-size: 12px;
            padding: 6px 10px;
            border-radius: 6px;
            cursor: pointer;
            transition: background 0.15s, border-color 0.15s;
            user-select: none;
        }}
        .btn:hover {{
            background: #f1f5f9;
            border-color: #94a3b8;
        }}
        .legend-bar {{
            position: absolute;
            bottom: 10px;
            left: 12px;
            display: flex;
            align-items: center;
            gap: 14px;
            background: rgba(255, 255, 255, 0.94);
            padding: 6px 14px;
            border-radius: 6px;
            border: 1px solid #e2e8f0;
            color: #334155;
            font-size: 11px;
            z-index: 10;
            pointer-events: auto;
        }}
        .legend-title {{ font-weight: 600; color: #0f172a; }}
        .legend-item {{ display: flex; align-items: center; gap: 5px; }}
        .dot {{ width: 10px; height: 10px; border-radius: 50%; display: inline-block; }}
        .dot.red {{ background: #dc2626; }}
        .dot.orange {{ background: #ea580c; }}
        .dot.yellow {{ background: #ca8a04; }}
        .dot.gray {{ background: #64748b; }}

        #custom-tooltip {{
            position: absolute;
            display: none;
            background: #ffffff;
            border: 1px solid #cbd5e1;
            border-radius: 8px;
            padding: 10px 14px;
            box-shadow: 0 8px 20px rgba(15, 23, 42, 0.12);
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
                <input id="node-search" class="search-input" type="text" placeholder="Search component..." />
            </div>
            <div class="controls-right">
                <button id="btn-physics" class="btn" title="Toggle physics simulation">Pause Physics</button>
                <button id="btn-zoom-in" class="btn" title="Zoom In">+</button>
                <button id="btn-zoom-out" class="btn" title="Zoom Out">-</button>
                <button id="btn-fit" class="btn" title="Fit to Screen">Fit View</button>
            </div>
        </div>

        {legend_html}

        <div id="network-canvas"></div>
        <div id="custom-tooltip"></div>
    </div>

    <script type="text/javascript">
        (function() {{
            var rawNodes = {nodes_json};
            var rawEdges = {edges_json};

            var nodeById = {{}};
            for (var i = 0; i < rawNodes.length; i++) {{
                nodeById[rawNodes[i].id] = rawNodes[i];
            }}

            var container = document.getElementById("network-canvas");
            var tooltipEl = document.getElementById("custom-tooltip");
            var searchInput = document.getElementById("node-search");
            var physicsBtn = document.getElementById("btn-physics");
            var zoomInBtn = document.getElementById("btn-zoom-in");
            var zoomOutBtn = document.getElementById("btn-zoom-out");
            var fitBtn = document.getElementById("btn-fit");

            if (!rawNodes || rawNodes.length === 0) {{
                container.innerHTML = '<div style="display:flex;justify-content:center;align-items:center;height:100%;color:#475569;flex-direction:column;font-size:13px;padding:20px;text-align:center;">' +
                    '<h4 style="color:#0f172a;margin-bottom:6px;">No Components in Graph</h4>' +
                    '<p style="color:#64748b;">No modified or impacted components were detected.</p>' +
                    '</div>';
                return;
            }}

            if (typeof vis === "undefined") {{
                container.innerHTML = '<div style="display:flex;justify-content:center;align-items:center;height:100%;color:#475569;flex-direction:column;text-align:center;padding:20px;">' +
                    '<h3 style="color:#0f172a;margin-bottom:8px;">Knowledge Graph (' + rawNodes.length + ' nodes, ' + rawEdges.length + ' edges)</h3>' +
                    '<p>Ground Zero: <b style="color:#dc2626;">' + rawNodes.filter(function(n){{return n.group==='ground_zero';}}).length + '</b> | ' +
                    'Depth 1: <b style="color:#ea580c;">' + rawNodes.filter(function(n){{return n.group==='depth_1';}}).length + '</b> | ' +
                    'Depth 2+: <b style="color:#ca8a04;">' + rawNodes.filter(function(n){{return n.group==='depth_2_plus';}}).length + '</b></p>' +
                    '</div>';
                return;
            }}

            var nodesDataSet = new vis.DataSet(rawNodes);
            var edgesDataSet = new vis.DataSet(rawEdges);

            var data = {{
                nodes: nodesDataSet,
                edges: edgesDataSet
            }};

            var options = {{
                nodes: {{
                    borderWidth: 2,
                    shadow: {{ enabled: true, color: 'rgba(15,23,42,0.08)', size: 6, x: 1, y: 2 }},
                    font: {{ color: '#0f172a', face: 'ui-monospace, SFMono-Regular, Menlo, monospace', size: 11 }}
                }},
                edges: {{
                    smooth: {{ type: 'cubicBezier', forceDirection: 'none', roundness: 0.2 }},
                    shadow: {{ enabled: false }}
                }},
                physics: {{
                    enabled: true,
                    solver: 'forceAtlas2Based',
                    forceAtlas2Based: {{
                        gravitationalConstant: -40,
                        centralGravity: 0.008,
                        springLength: 90,
                        springConstant: 0.08,
                        damping: 0.45,
                        avoidOverlap: 0.8
                    }},
                    stabilization: {{
                        enabled: true,
                        iterations: 150,
                        updateInterval: 25
                    }}
                }},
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

            physicsBtn.addEventListener("click", function() {{
                physicsRunning = !physicsRunning;
                network.setOptions({{ physics: {{ enabled: physicsRunning }} }});
                physicsBtn.textContent = physicsRunning ? "Pause Physics" : "Resume Physics";
            }});

            zoomInBtn.addEventListener("click", function() {{
                var scale = network.getScale();
                network.moveTo({{ scale: scale * 1.3, animation: {{ duration: 200 }} }});
            }});
            zoomOutBtn.addEventListener("click", function() {{
                var scale = network.getScale();
                network.moveTo({{ scale: scale / 1.3, animation: {{ duration: 200 }} }});
            }});
            fitBtn.addEventListener("click", function() {{
                network.fit({{ animation: {{ duration: 400, easingFunction: 'easeInOutQuad' }} }});
            }});

            searchInput.addEventListener("input", function(e) {{
                var q = e.target.value.trim().toLowerCase();
                var updates = [];
                if (!q) {{
                    nodesDataSet.forEach(function(node) {{
                        var orig = nodeById[node.id];
                        if (orig) {{
                            updates.push({{ id: node.id, color: orig.color, opacity: 1.0 }});
                        }}
                    }});
                    if (updates.length > 0) {{
                        nodesDataSet.update(updates);
                    }}
                    return;
                }}

                var matchedId = null;
                nodesDataSet.forEach(function(node) {{
                    var label = (node.label || "").toLowerCase();
                    var idStr = String(node.id).toLowerCase();
                    var orig = nodeById[node.id];
                    if (label.indexOf(q) !== -1 || idStr.indexOf(q) !== -1) {{
                        matchedId = node.id;
                        updates.push({{
                            id: node.id,
                            color: {{ background: '#2563eb', border: '#1d4ed8' }},
                            opacity: 1.0
                        }});
                    }} else {{
                        updates.push({{
                            id: node.id,
                            color: orig ? orig.color : node.color,
                            opacity: 0.25
                        }});
                    }}
                }});
                if (updates.length > 0) {{
                    nodesDataSet.update(updates);
                }}

                if (matchedId) {{
                    network.focus(matchedId, {{
                        scale: 1.2,
                        animation: {{ duration: 300, easingFunction: 'easeInOutQuad' }}
                    }});
                }}
            }});

            network.on("hoverNode", function(params) {{
                var nodeId = params.node;
                var nodeData = nodesDataSet.get(nodeId);
                if (nodeData && nodeData.tooltipHtml) {{
                    tooltipEl.innerHTML = nodeData.tooltipHtml;
                    tooltipEl.style.display = "block";
                    if (params.pointer && params.pointer.DOM) {{
                        var rect = container.getBoundingClientRect();
                        var x = params.pointer.DOM.x + 16;
                        var y = params.pointer.DOM.y + 16;
                        if (x + 340 > rect.width) x = params.pointer.DOM.x - 350;
                        if (y + 200 > rect.height) y = params.pointer.DOM.y - 200;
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

                    if (x + 340 > rect.width) {{
                        x = e.clientX - rect.left - 350;
                    }}
                    if (y + 200 > rect.height) {{
                        y = e.clientY - rect.top - 200;
                    }}

                    tooltipEl.style.left = Math.max(10, x) + "px";
                    tooltipEl.style.top = Math.max(10, y) + "px";
                }}
            }});

            network.once("stabilizationIterationsDone", function() {{
                network.setOptions({{
                    physics: {{
                        forceAtlas2Based: {{ damping: 0.8 }}
                    }}
                }});
            }});
        }})();
    </script>
</body>
</html>
        """.strip()

        return html_template
