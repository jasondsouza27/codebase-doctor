"""
Tests for lazy LLM providers, grounded OfflineDoctorEngine, and general-purpose Graph-RAG.
"""

import time
from types import SimpleNamespace
from typing import Dict, List, Optional

import pytest

from codebase_doctor.graph import CodeGraph
from codebase_doctor.llm_provider import (
    BaseLLMProvider,
    GeminiProvider,
    GroqProvider,
    OfflineDoctorEngine,
    get_llm_provider,
)
from codebase_doctor.parser import CodeParser
from codebase_doctor.rag import GraphRAG
from codebase_doctor.repo_manager import RepoManager
from codebase_doctor.risk_analyzer import RiskAnalyzer


def _index_repo(repo_dir):
    """Helper to index a temporary repository into RepoManager + CodeGraph + risks_by_file."""
    mgr = RepoManager(str(repo_dir))
    parser = CodeParser(mgr.scan_root)
    graph = CodeGraph()
    risk_analyzer = RiskAnalyzer()
    risks_by_file = {}

    for fpath in mgr.get_source_files():
        rel = mgr.get_relative_path(fpath)
        code = mgr.read_file(str(fpath))
        symbols, edges = parser.parse_file(fpath, source_code=code)
        for sym in symbols:
            graph.add_symbol(sym)
        for edge in edges:
            graph.add_edge(edge)
        file_risks = risk_analyzer.analyze_file(rel, code)
        if file_risks:
            risks_by_file[rel] = file_risks

    graph.rebuild_file_level_graph()
    graph.compute_pagerank()
    return mgr, graph, risks_by_file


def test_get_llm_provider_auto_is_fast_without_blocking(monkeypatch):
    """get_llm_provider('auto') must not probe localhost Ollama by default and must finish fast."""
    for env_var in ("GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)

    probe_calls: List[str] = []

    def fake_get(url, *args, **kwargs):
        probe_calls.append(url)
        raise AssertionError("get_llm_provider('auto') should not probe Ollama when probe_local=False")

    monkeypatch.setattr("httpx.get", fake_get)

    start = time.perf_counter()
    provider = get_llm_provider("auto")
    elapsed = time.perf_counter() - start

    assert isinstance(provider, OfflineDoctorEngine)
    assert elapsed < 0.5
    assert probe_calls == []

    # When probe_local=True, it probes 127.0.0.1 with short 0.25s timeout
    recorded_timeouts: List[float] = []

    def fake_probe_up(url, *args, **kwargs):
        probe_calls.append(url)
        recorded_timeouts.append(kwargs.get("timeout"))
        return SimpleNamespace(status_code=200, json=lambda: {"models": []})

    monkeypatch.setattr("httpx.get", fake_probe_up)
    probed = get_llm_provider("auto", probe_local=True)
    assert probed.__class__.__name__ == "OllamaProvider"
    assert probe_calls == ["http://127.0.0.1:11434/api/tags"]
    assert recorded_timeouts == [0.25]


def test_offline_rag_repo_overview_question_uses_readme_and_structure(tmp_path):
    """Broad repo overview questions must ground on README, directory layout, and code modules."""
    (tmp_path / "README.md").write_text(
        "# Acme Telemetry Collector\n\n"
        "Collects hardware telemetry frames over HTTP and dispatches batches to downstream workers.\n",
        encoding="utf-8",
    )
    (tmp_path / "server.ts").write_text(
        "export function routeMetricBatch(deviceId: string, value: number): string {\n"
        "  return `${deviceId}:${value}`;\n"
        "}\n\n"
        "export function startTelemetryServer(port: number): string {\n"
        "  return routeMetricBatch('boot', port);\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / ".readthedocs.yaml").write_text(
        "version: 2\nbuild:\n  os: ubuntu-22.04\n",
        encoding="utf-8",
    )

    mgr, graph, risks_by_file = _index_repo(tmp_path)
    rag = GraphRAG(graph, llm=OfflineDoctorEngine(), repo_manager=mgr, risks_by_file=risks_by_file)

    res = rag.answer_query("What does this repository do?")

    assert "Acme Telemetry Collector" in res["context_block"]
    assert "server.ts" in res["context_block"]
    assert "server.ts" in res["retrieved_files"]
    assert res["retrieved_nodes"]
    assert res["retrieved_nodes"][0] != ".readthedocs.os"

    answer_lower = res["answer"].lower()
    assert "acme telemetry collector" in answer_lower
    assert "server.ts" in answer_lower or "starttelemetryserver" in answer_lower or "routemetricbatch" in answer_lower
    assert "architectural impact analysis for .readthedocs.os" not in answer_lower
    assert ".readthedocs.os" not in res["answer"]
    assert res["used_fallback"] is False
    assert res["provider_error"] is None
    assert res["engine"] == "OfflineDoctorEngine"


def test_offline_rag_targeted_and_security_questions_distinguished(tmp_path):
    """Risk, impact, and targeted explanation queries must produce distinct grounded answers."""
    (tmp_path / "auth.py").write_text(
        "import random\n\n"
        "def issue_token(user_id: str) -> str:\n"
        "    \"\"\"Issues a session token for user_id.\"\"\"\n"
        "    token = f'tok_{random.randint(1000, 9999)}'\n"
        "    return token\n\n"
        "def verify_token(token: str) -> bool:\n"
        "    \"\"\"Validates session token prefix.\"\"\"\n"
        "    return token.startswith('tok_')\n",
        encoding="utf-8",
    )
    (tmp_path / "billing.py").write_text(
        "def charge_account(account_id: str, cents: int) -> dict:\n"
        "    \"\"\"Charges an integer cent amount.\"\"\"\n"
        "    return {'account': account_id, 'charged': cents}\n",
        encoding="utf-8",
    )
    (tmp_path / "orders.py").write_text(
        "from auth import verify_token\n"
        "from billing import charge_account\n\n"
        "def process_order(account_id: str, token: str, cents: int) -> dict:\n"
        "    \"\"\"Verifies auth token and charges account for order.\"\"\"\n"
        "    if not verify_token(token):\n"
        "        raise PermissionError('invalid token')\n"
        "    return charge_account(account_id, cents)\n",
        encoding="utf-8",
    )

    mgr, graph, risks_by_file = _index_repo(tmp_path)
    rag = GraphRAG(graph, llm=OfflineDoctorEngine(), repo_manager=mgr, risks_by_file=risks_by_file)

    risk_res = rag.answer_query("What are the risks in auth.py?")
    impact_res = rag.answer_query("If I modify auth.py, what breaks?")
    target_res = rag.answer_query("How does process_order work?")

    assert risk_res["answer"] != impact_res["answer"]
    assert impact_res["answer"] != target_res["answer"]
    assert risk_res["answer"] != target_res["answer"]

    # Risk answer surfaces real RiskAnalyzer finding without triggering Impact Analysis
    assert "random" in risk_res["answer"].lower() or "cryptographic" in risk_res["answer"].lower()
    assert "blast radius" not in risk_res["answer"].lower()
    assert "architectural impact analysis" not in risk_res["answer"].lower()

    # Impact answer identifies real upstream caller from orders.py without demo_repo hardcoding
    assert "process_order" in impact_res["answer"]
    assert "impact" in impact_res["answer"].lower() or "blast radius" in impact_res["answer"].lower()
    assert "demo_repo" not in impact_res["answer"].lower()
    assert "test_expired_token_rejection" not in impact_res["answer"]

    # Targeted explanation covers process_order details without Impact Analysis boilerplate
    assert "process_order" in target_res["answer"]
    assert "account_id" in target_res["answer"] or "verify_token" in target_res["answer"]
    assert "blast radius" not in target_res["answer"].lower()
    assert "architectural impact analysis" not in target_res["answer"].lower()


def test_rag_handles_provider_failure_cleanly_with_metadata(monkeypatch, tmp_path):
    """Provider HTTP errors must set used_fallback/provider_error metadata and keep answer clean."""
    (tmp_path / "app_core.py").write_text(
        "def run_pipeline(item: str) -> str:\n"
        "    \"\"\"Runs core pipeline transformation.\"\"\"\n"
        "    return item.upper()\n",
        encoding="utf-8",
    )

    mgr, graph, risks_by_file = _index_repo(tmp_path)

    def failing_post(url, *args, **kwargs):
        return SimpleNamespace(
            status_code=401,
            text='{"error":{"message":"Invalid API key"}}',
            json=lambda: {"error": {"message": "Invalid API key"}},
        )

    monkeypatch.setattr("httpx.post", failing_post)

    groq = GroqProvider(api_key="invalid-test-key")
    rag = GraphRAG(graph, llm=groq, repo_manager=mgr, risks_by_file=risks_by_file)

    res = rag.answer_query("How does run_pipeline work?")

    assert res["used_fallback"] is True
    assert res["provider_error"] is not None
    assert "401" in res["provider_error"]
    assert "Invalid API key" in res["provider_error"]
    assert res["engine"] == "OfflineDoctorEngine"
    assert "[Groq Error" not in res["answer"]
    assert "Fallback:" not in res["answer"]
    assert "run_pipeline" in res["answer"]


def test_rag_multi_turn_history_passed_to_llm(tmp_path):
    """GraphRAG.answer_query must pass prior conversation history to llm.generate_chat."""
    (tmp_path / "orders.py").write_text(
        "def validate_cart(items: list) -> int:\n"
        "    return len(items)\n\n"
        "def process_order(items: list) -> str:\n"
        "    count = validate_cart(items)\n"
        "    return f'processed:{count}'\n",
        encoding="utf-8",
    )

    mgr, graph, risks_by_file = _index_repo(tmp_path)

    class SpyLLM(BaseLLMProvider):
        def __init__(self):
            self.calls: List[Dict[str, object]] = []

        def generate_chat(
            self,
            messages: List[Dict[str, str]],
            system_prompt: Optional[str] = None,
        ) -> str:
            self.calls.append({"messages": list(messages), "system_prompt": system_prompt})
            return f"Spy reply #{len(self.calls)}"

    spy = SpyLLM()
    rag = GraphRAG(graph, llm=spy, repo_manager=mgr, risks_by_file=risks_by_file)

    turn1 = rag.answer_query("How does process_order work?")
    history = [
        {"role": "user", "content": "How does process_order work?"},
        {"role": "assistant", "content": turn1["answer"]},
    ]
    turn2 = rag.answer_query("What happens if it fails?", history=history)

    assert len(spy.calls) == 2
    second_messages = spy.calls[1]["messages"]
    assert len(second_messages) == 3
    assert second_messages[0] == {"role": "user", "content": "How does process_order work?"}
    assert second_messages[1] == {"role": "assistant", "content": "Spy reply #1"}
    assert second_messages[2]["role"] == "user"
    assert "What happens if it fails?" in second_messages[2]["content"]
    assert "orders.process_order" in turn2["retrieved_nodes"]


def test_gemini_provider_uses_native_system_instruction_and_chat(monkeypatch):
    """GeminiProvider must use native systemInstruction and map assistant role to model."""
    captured: Dict[str, object] = {}

    def fake_post(url, *args, **kwargs):
        captured["url"] = url
        captured["headers"] = kwargs.get("headers")
        captured["json"] = kwargs.get("json")
        return SimpleNamespace(
            status_code=200,
            text='{"candidates":[{"content":{"parts":[{"text":"Gemini response"}]}}]}',
            json=lambda: {"candidates": [{"content": {"parts": [{"text": "Gemini response"}]}}]},
        )

    monkeypatch.setattr("httpx.post", fake_post)

    gemini = GeminiProvider(api_key="test-gemini-key")
    assert gemini.model == "gemini-2.0-flash"

    out = gemini.generate_chat(
        messages=[
            {"role": "user", "content": "First question"},
            {"role": "assistant", "content": "First answer"},
            {"role": "user", "content": "Follow-up"},
        ],
        system_prompt="You are a concise architect.",
    )

    assert out == "Gemini response"
    payload = captured["json"]
    assert payload["systemInstruction"] == {"parts": [{"text": "You are a concise architect."}]}
    assert payload["contents"] == [
        {"role": "user", "parts": [{"text": "First question"}]},
        {"role": "model", "parts": [{"text": "First answer"}]},
        {"role": "user", "parts": [{"text": "Follow-up"}]},
    ]


def test_rag_cache_invalidates_on_graph_change_and_explicit_call(tmp_path):
    """GraphRAG must auto-invalidate overview cache on graph mutation/swap and support invalidate_cache()."""
    (tmp_path / "alpha.py").write_text("def alpha_fn():\n    return 1\n", encoding="utf-8")
    mgr, graph1, risks = _index_repo(tmp_path)

    rag = GraphRAG(graph1, llm=OfflineDoctorEngine(), repo_manager=mgr, risks_by_file=risks)
    res1 = rag.answer_query("What does this repository do?")
    assert "alpha_fn" in res1["context_block"]

    # Add beta.py and swap graph (simulating CodebaseDoctor.scan())
    (tmp_path / "beta.py").write_text("def beta_fn():\n    return 2\n", encoding="utf-8")
    mgr2, graph2, risks2 = _index_repo(tmp_path)
    rag.graph = graph2
    rag.repo_manager = mgr2
    rag.risks_by_file = risks2

    res2 = rag.answer_query("What does this repository do?")
    assert "beta.py" in res2["context_block"]
    assert "beta_fn" in res2["context_block"]

    # Explicit invalidate_cache clears cache cleanly
    rag.invalidate_cache()
    assert rag._repo_context_cache is None


def test_rag_camel_case_tokenization_and_file_diversity(tmp_path):
    """Identifier camelCase/PascalCase splitting and per-file capping yield diverse symbol hits."""
    (tmp_path / "TelemetryPacketRouter.ts").write_text(
        "export function parseSensorFrame(raw: string): string { return raw.trim(); }\n"
        "export function validateSensorChecksum(raw: string): boolean { return raw.length > 0; }\n"
        "export function normalizeSensorUnits(raw: string): string { return raw; }\n"
        "export function serializeSensorFrame(raw: string): string { return raw; }\n",
        encoding="utf-8",
    )
    (tmp_path / "FrameDispatcher.ts").write_text(
        "import { parseSensorFrame } from './TelemetryPacketRouter';\n"
        "export function dispatchSensorPacket(raw: string): string {\n"
        "  return parseSensorFrame(raw);\n"
        "}\n",
        encoding="utf-8",
    )

    mgr, graph, risks = _index_repo(tmp_path)
    rag = GraphRAG(graph, llm=OfflineDoctorEngine(), repo_manager=mgr, risks_by_file=risks)

    res = rag.answer_query("How does sensor frame routing and packet dispatch work?")

    assert len(res["retrieved_files"]) >= 2
    assert "TelemetryPacketRouter.ts" in res["retrieved_files"]
    assert "FrameDispatcher.ts" in res["retrieved_files"]
    assert len(res["retrieved_nodes"]) <= 6


def test_rag_non_python_repo_without_readme(tmp_path):
    """Non-Python repo with no README still yields grounded overview and targeted Q&A."""
    (tmp_path / "router.go").write_text(
        "package main\n\n"
        "// RouteEvent dispatches incoming telemetry events.\n"
        "func RouteEvent(topic string) string {\n"
        "    return \"ok:\" + topic\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "main.go").write_text(
        "package main\n\n"
        "func StartWorker() string {\n"
        "    return RouteEvent(\"metrics\")\n"
        "}\n",
        encoding="utf-8",
    )

    mgr, graph, risks = _index_repo(tmp_path)
    rag = GraphRAG(graph, llm=OfflineDoctorEngine(), repo_manager=mgr, risks_by_file=risks)

    overview = rag.answer_query("What does this repository do?")
    assert "router.go" in overview["context_block"]
    assert "main.go" in overview["context_block"]
    assert "Go" in overview["context_block"]
    assert "RouteEvent" in overview["answer"] or "StartWorker" in overview["answer"]

    targeted = rag.answer_query("How does StartWorker work?")
    assert "StartWorker" in targeted["answer"]
    assert "RouteEvent" in targeted["answer"]


def test_http_providers_raise_structured_errors_and_ollama_uses_chat(monkeypatch):
    """Cloud providers raise LLMProviderError on missing keys and OllamaProvider uses /api/chat."""
    from codebase_doctor.llm_provider import LLMProviderError, OllamaProvider, OpenAIProvider

    for env_var in ("GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)

    with pytest.raises(LLMProviderError):
        GroqProvider().generate("hello")
    with pytest.raises(LLMProviderError):
        OpenAIProvider().generate("hello")
    with pytest.raises(LLMProviderError):
        GeminiProvider().generate("hello")

    captured = {}

    def fake_post(url, *args, **kwargs):
        captured["url"] = url
        captured["json"] = kwargs.get("json")
        return SimpleNamespace(
            status_code=200,
            text='{"message":{"content":"Ollama chat reply"}}',
            json=lambda: {"message": {"content": "Ollama chat reply"}},
        )

    monkeypatch.setattr("httpx.post", fake_post)
    ollama = OllamaProvider(model="qwen2.5-coder")
    reply = ollama.generate_chat(
        messages=[
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello"},
            {"role": "user", "content": "Explain main"},
        ],
        system_prompt="System note",
    )
    assert reply == "Ollama chat reply"
    assert captured["url"] == "http://127.0.0.1:11434/api/chat"
    assert captured["json"]["messages"][0] == {"role": "system", "content": "System note"}
    assert captured["json"]["messages"][-1] == {"role": "user", "content": "Explain main"}


def test_rag_no_cross_directory_risk_misattribution_on_same_basename(tmp_path):
    """Basename fallback must not misattribute risks across distinct directories."""
    (tmp_path / "v1").mkdir()
    (tmp_path / "v2").mkdir()
    (tmp_path / "v1" / "routes.py").write_text(
        "def handle_v1(expr: str):\n"
        "    return eval(expr)\n",
        encoding="utf-8",
    )
    (tmp_path / "v2" / "routes.py").write_text(
        "def handle_v2(name: str) -> str:\n"
        "    \"\"\"Clean v2 handler.\"\"\"\n"
        "    return f'hello:{name}'\n",
        encoding="utf-8",
    )

    # Simulate JS/TS or Python RiskAnalyzer finding on v1/routes.py while v2/routes.py is clean
    from codebase_doctor.models import RiskCategory, RiskItem, RiskSeverity

    mgr, graph, risks_by_file = _index_repo(tmp_path)
    risks_by_file["v1/routes.py"] = [
        RiskItem(
            category=RiskCategory.SECURITY,
            severity=RiskSeverity.CRITICAL,
            title="Arbitrary Code Execution (eval)",
            description="Dynamic evaluation in v1 routes.",
            file_path="v1/routes.py",
            line_number=2,
        )
    ]

    rag = GraphRAG(graph, llm=OfflineDoctorEngine(), repo_manager=mgr, risks_by_file=risks_by_file)

    assert len(rag._get_risks_for_file("v1/routes.py")) == 1
    assert rag._get_risks_for_file("v2/routes.py") == []
    assert rag._get_risks_for_file("routes.py") == []

    res_targeted = rag.answer_query("How does handle_v2 work?")
    assert "Static Risks in v2/routes.py" not in res_targeted["context_block"]
    assert "Arbitrary Code Execution" not in res_targeted["answer"]

    res_v2_risks = rag.answer_query("What are the risks in v2/routes.py?")
    assert res_v2_risks["retrieved_files"] == ["v2/routes.py"]
    assert "Arbitrary Code Execution" not in res_v2_risks["context_block"]
    assert "Arbitrary Code Execution" not in res_v2_risks["answer"]


def test_rag_file_targeted_risk_query_excludes_unrelated_repo_risks(tmp_path):
    """File-targeted risk queries must not pull repo-wide risks that displace target findings."""
    (tmp_path / "auth.py").write_text(
        "def parse_claims(claims=[]):\n"
        "    \"\"\"Parses user claims.\"\"\"\n"
        "    return list(claims)\n",
        encoding="utf-8",
    )
    noisy_lines = ["import os\n", "def unsafe_batch(cmd: str):\n"]
    for idx in range(13):
        noisy_lines.append(f"    os.system(f'echo {{cmd}}_{idx}')\n")
    (tmp_path / "noisy.py").write_text("".join(noisy_lines), encoding="utf-8")

    mgr, graph, risks_by_file = _index_repo(tmp_path)
    rag = GraphRAG(graph, llm=OfflineDoctorEngine(), repo_manager=mgr, risks_by_file=risks_by_file)

    targeted_res = rag.answer_query("What are the risks in auth.py?")
    assert targeted_res["retrieved_files"] == ["auth.py"]
    assert "Mutable Default Argument" in targeted_res["context_block"]
    assert "Mutable Default Argument" in targeted_res["answer"]
    assert "noisy.py" not in targeted_res["answer"]
    assert "Command Injection" not in targeted_res["context_block"]

    repo_wide_res = rag.answer_query("What are the highest risks in this repository?")
    assert "Command Injection" in repo_wide_res["context_block"]
    assert "Command Injection" in repo_wide_res["answer"]


def test_offline_rag_handles_setext_heading_and_html_banner_in_readme(tmp_path):
    """OfflineDoctorEngine must not truncate at Setext ====== headings and must strip HTML README banners."""
    # 1. HTML-heavy README header like MarkupSafe
    html_repo = tmp_path / "html_readme_repo"
    html_repo.mkdir()
    (html_repo / "README.md").write_text(
        '<div align="center"><img src="https://example.com/logo.svg" alt="" height="150"></div>\n\n'
        "<!-- Banner comment -->\n"
        "[![CI](https://img.shields.io/badge/ci-pass-green)](https://ci.example.com)\n\n"
        "# MarkupSafe\n\n"
        "MarkupSafe implements a text object that escapes `<script>` characters safely for HTML and XML.\n",
        encoding="utf-8",
    )
    (html_repo / "escaping.py").write_text(
        "def escape(text: str) -> str:\n"
        "    \"\"\"Escapes special XML/HTML characters.\"\"\"\n"
        "    return text.replace('<', '&lt;')\n",
        encoding="utf-8",
    )

    mgr1, graph1, risks1 = _index_repo(html_repo)
    rag1 = GraphRAG(graph1, llm=OfflineDoctorEngine(), repo_manager=mgr1, risks_by_file=risks1)
    res1 = rag1.answer_query("What does this repository do?")

    assert "<div" not in res1["answer"]
    assert "<img" not in res1["answer"]
    assert "<!--" not in res1["answer"]
    assert "[![CI]" not in res1["answer"]
    assert "MarkupSafe implements a text object that escapes" in res1["answer"]
    assert "`<script>`" in res1["answer"]

    # 2. Setext ====== heading inside README Excerpt must not truncate overview parsing
    setext_repo = tmp_path / "setext_readme_repo"
    setext_repo.mkdir()
    (setext_repo / "README.md").write_text(
        "MarkupSafe\n"
        "==========\n\n"
        "Escapes untrusted text safely for templates and XML output.\n",
        encoding="utf-8",
    )
    (setext_repo / "core.py").write_text(
        "def render_safe(val: str) -> str:\n    return val\n",
        encoding="utf-8",
    )

    mgr2, graph2, risks2 = _index_repo(setext_repo)
    rag2 = GraphRAG(graph2, llm=OfflineDoctorEngine(), repo_manager=mgr2, risks_by_file=risks2)
    res2 = rag2.answer_query("What does this repository do?")

    assert "Escapes untrusted text safely for templates and XML output." in res2["answer"]
    assert "====" not in res2["answer"]
