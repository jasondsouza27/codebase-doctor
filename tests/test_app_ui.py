"""
UI, Visualizer integration, and CLI flag tests for Codebase Knowledge Graph.
"""

import json
import logging
import re
import warnings
from pathlib import Path

from click.testing import CliRunner
from streamlit.testing.v1 import AppTest
import streamlit as st

from codebase_doctor.cli import main
from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.visualizer import GraphVisualizer

APP_PATH = str(Path(__file__).resolve().parent.parent / "app.py")


def test_visualizer_uses_o1_lookup_and_clean_palette():
    doctor = CodebaseDoctor(repo_path="demo_repo")
    doctor.scan()

    report = doctor.analyze_change("payment_service.py")
    impact_html = GraphVisualizer.generate_impact_graph_html(doctor.graph, report, height=500)
    arch_html = GraphVisualizer.generate_architecture_graph_html(doctor.graph, height=600)

    for html_out in (impact_html, arch_html):
        assert "vis-network" in html_out
        assert "btn-physics" in html_out
        assert "btn-zoom-in" in html_out
        assert "btn-fit" in html_out
        assert "node-search" in html_out
        assert ("nodeById" in html_out) or ("nodeMap" in html_out)
        assert "rawNodes.find" not in html_out

        # Clean light-neutral palette, no neon dark glow or ASCII badges
        assert "#f8fafc" in html_out
        assert "#0f172a" in html_out
        assert "#0b1120" not in html_out
        assert "radial-gradient" not in html_out
        assert "[● Red]" not in html_out
        assert "[!]" not in html_out

    # Impact tier palette
    assert "#dc2626" in impact_html
    assert "#ea580c" in impact_html
    assert "#ca8a04" in impact_html or "#64748b" in impact_html

    # Architecture graph only includes defined internal symbols (no unresolved external refs or test_* nodes)
    m = re.search(r"var rawNodes = (\[.*?\]);", arch_html)
    assert m is not None
    arch_nodes = json.loads(m.group(1))
    arch_ids = [n["id"] for n in arch_nodes]
    assert arch_ids
    assert all(not nid.startswith("test_") for nid in arch_ids)
    assert "typing.Any" not in arch_ids


def test_cli_ask_supports_provider_and_refresh_flags(tmp_path):
    runner = CliRunner()

    res_ask = runner.invoke(
        main,
        [
            "ask",
            "What does this repository do?",
            "--repo",
            "demo_repo",
            "--provider",
            "offline",
            "--model",
            "none",
            "--refresh",
        ],
    )
    assert res_ask.exit_code == 0
    for tag in ("[ok]", "[warn]", "[error]", "[git]", "[scan]", "[query]", "[diff]", "[saved]", "[info]"):
        assert tag not in res_ask.output.lower()
    assert "OfflineDoctorEngine" in res_ask.output
    assert "PaymentService" in res_ask.output or "OrderService" in res_ask.output

    res_scan = runner.invoke(main, ["scan", "--repo", "demo_repo", "--refresh"])
    assert res_scan.exit_code == 0
    for tag in ("[ok]", "[warn]", "[error]", "[git]", "[scan]", "[query]", "[diff]"):
        assert tag not in res_scan.output.lower()

    res_risks = runner.invoke(main, ["risks", "--repo", "demo_repo", "--refresh"])
    assert res_risks.exit_code == 0
    for tag in ("[ok]", "[warn]", "[error]", "[git]", "[scan]", "[query]", "[diff]"):
        assert tag not in res_risks.output.lower()

    out_dir = tmp_path / "impact_tests"
    res_impact = runner.invoke(
        main,
        [
            "impact",
            "payment_service.py",
            "--repo",
            "demo_repo",
            "--refresh",
            "--output-dir",
            str(out_dir),
        ],
    )
    assert res_impact.exit_code == 0
    assert out_dir.exists() and list(out_dir.glob("test_generated_*.py"))
    assert not list((Path("demo_repo") / "tests").glob("test_generated_*.py"))


def test_streamlit_app_renders_cleanly_and_switches_llm_without_reclone(monkeypatch, caplog):
    for env_var in ("GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)

    st.cache_resource.clear()

    scan_count = 0
    orig_scan = CodebaseDoctor.scan

    def counting_scan(self, *args, **kwargs):
        nonlocal scan_count
        scan_count += 1
        return orig_scan(self, *args, **kwargs)

    monkeypatch.setattr(CodebaseDoctor, "scan", counting_scan)

    # Prevent any eager localhost Ollama probing during default startup
    monkeypatch.setattr(
        "httpx.get",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("Unexpected Ollama HTTP probe on startup")),
    )

    caplog.set_level(logging.WARNING)
    with warnings.catch_warnings(record=True) as recorded_warnings:
        warnings.simplefilter("always")
        at = AppTest.from_file(APP_PATH, default_timeout=25).run()

    assert not at.exception
    assert scan_count == 1

    # Check zero Streamlit deprecation warnings across warnings, logs, and UI warning widgets
    warning_texts = [str(w.message) for w in recorded_warnings]
    warning_texts.extend(rec.getMessage() for rec in caplog.records if rec.levelno >= logging.WARNING)
    warning_texts.extend(w.value for w in at.warning)
    combined_warnings = "\n".join(warning_texts).lower()
    assert "use_container_width" not in combined_warnings
    assert "components.v1.html" not in combined_warnings
    assert "no groq api key" not in combined_warnings

    # Verify zero ASCII status tags in UI output
    all_ui_text = "\n".join(
        [el.value for el in at.sidebar.success]
        + [el.value for el in at.sidebar.warning]
        + [el.value for el in at.sidebar.error]
        + [el.value for el in at.sidebar.info]
        + [el.value for el in at.markdown]
        + [el.value for el in at.caption]
    )
    for bad_tag in ("[OK]", "[!]", "[ERR]", "[!] No Groq API Key", "[● Red]"):
        assert bad_tag not in all_ui_text

    # Primary tab order
    tab_labels = [t.label for t in at.tabs]
    assert tab_labels == [
        "Ask Repository",
        "Architecture & Graph",
        "Change Impact & Tests",
        "Git Diff Review",
        "Risk Audit",
        "Export Reports",
    ]

    # Submit multi-turn chat messages in Ask Repository
    assert len(at.chat_input) >= 1
    at.chat_input[0].set_value("What does this repository do?").run()
    assert not at.exception
    assert len(at.chat_message) == 2
    assistant_msgs = [m for m in at.chat_message if m.name == "assistant"]
    assert assistant_msgs
    assistant_text = "\n".join(md.value for md in assistant_msgs[-1].markdown)
    assert "demo_repo" in assistant_text or "PaymentService" in assistant_text or "OrderService" in assistant_text
    assert scan_count == 1

    at.chat_input[0].set_value("If I modify payment_service.py, what breaks?").run()
    assert not at.exception
    assert len(at.chat_message) == 4
    follow_up_text = "\n".join(md.value for md in [m for m in at.chat_message if m.name == "assistant"][-1].markdown)
    assert "OrderService" in follow_up_text or "InvoiceService" in follow_up_text or "PaymentService" in follow_up_text
    assert scan_count == 1

    # Switch AI Engine in sidebar -> must NOT re-scan or re-clone repo
    engine_boxes = [sb for sb in at.sidebar.selectbox if sb.label == "AI Engine"]
    assert len(engine_boxes) == 1
    engine_boxes[0].select("Google Gemini").run()
    assert not at.exception
    assert scan_count == 1

    # Switch model -> must NOT re-scan repo
    model_boxes = [sb for sb in at.sidebar.selectbox if "Model" in sb.label]
    assert model_boxes
    model_boxes[0].select("gemini-2.5-flash").run()
    assert not at.exception
    assert scan_count == 1

    # Export Reports offers both Markdown and HTML download buttons without mutating demo_repo/tests/
    dl_labels = [b.label for b in at.download_button]
    assert any("Markdown" in lbl for lbl in dl_labels)
    assert any("HTML" in lbl for lbl in dl_labels)
    assert not list((Path("demo_repo") / "tests").glob("test_generated_*.py"))


def test_streamlit_app_surfaces_load_errors_and_keeps_tests_ephemeral(monkeypatch):
    for env_var in ("GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)

    st.cache_resource.clear()
    at = AppTest.from_file(APP_PATH, default_timeout=25).run()
    assert not at.exception

    # Run Change Impact & Tests diagnosis -> executes ephemeral tests without writing to demo_repo/tests/
    diagnose_btns = [b for b in at.button if "Diagnose Change Impact" in b.label]
    assert diagnose_btns
    diagnose_btns[0].click().run()
    assert not at.exception
    assert not list((Path("demo_repo") / "tests").glob("test_generated_*.py"))

    # Enter invalid path -> surfaces clean error without crashing
    repo_inputs = [ti for ti in at.sidebar.text_input if "Repository" in ti.label]
    assert repo_inputs
    repo_inputs[0].input("nonexistent_local_repo_xyz_12345").run()

    assert not at.exception
    assert len(at.error) >= 1
    assert "nonexistent_local_repo_xyz_12345" in at.error[0].value
