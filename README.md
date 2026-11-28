# Codebase Knowledge Graph

Static code knowledge graph, change impact analyzer, risk scanner, and Graph-RAG Q&A tool for local repositories and remote Git URLs.

## Capabilities

- **Local & Remote Repository Ingestion:** Analyze local directories or remote GitHub/GitLab URLs, including `/tree/<branch>/<subpath>` directory scoping and `/blob/<branch>/<file>` file focus. Remote clones are shallow-cached under `~/.cache/codebase_doctor/repos` (configurable via `CODEBASE_DOCTOR_CACHE_DIR`) and updated on demand with `--refresh`.
- **Polyglot Parsing:** Parses Python via `ast`; JavaScript, TypeScript/TSX, C/C++/Arduino, and Go via Tree-sitter (with regex fallbacks); and Java/Kotlin/Scala, Rust, SQL, Shell, and configuration files via regex scanners.
- **Knowledge Graph & Reverse-BFS Impact Analysis:** Builds symbol-level and file-level directed graphs in NetworkX, computes PageRank centrality and circular import cycles, and traverses reverse caller/import edges (excluding `DEFINES` container edges) to calculate blast radius scores (`0`–`100`) and affected components.
- **Graph-Augmented Q&A (`ask`):** Answers repository overview, targeted symbol, impact, and risk questions by combining repository metadata, README context, identifier-scored symbols, 2-hop graph callers/callees, and static risks. Works deterministically offline (`OfflineDoctorEngine`) or with Groq, Google Gemini, OpenAI, or local Ollama.
- **Static Risk Scanning:** Detects common security, memory-safety, hardware/IoT, and business-logic patterns across supported languages.
- **Ephemeral Verification Tests:** Generates `pytest` suites grounded in AST symbols and signatures into an isolated temporary directory by default (leaving the target repository clean unless `--save-tests` or `--output-dir` is specified), executes them in a subprocess, and exports terminal, Markdown, HTML, or GitHub PR comment reports.
- **CLI & Web Dashboard:** Full Click CLI (`codebase_doctor.cli` / `codebase-doctor`) and a 6-tab Streamlit interface (`app.py`).

## Installation

Requires Python 3.9+ and `git` on `PATH` for remote repository cloning and diff analysis.

```bash
pip install -r requirements.txt
```

To install the package and the `codebase-doctor` console script in editable mode:

```bash
pip install -e .
```

### Optional LLM Configuration

`ask` runs deterministically without any API keys using `--provider offline` (or `--provider auto` when no keys or local Ollama server are present). To enable cloud or local LLM synthesis, configure any of the following in `.env` or your environment:

- `GROQ_API_KEY` (Groq)
- `GEMINI_API_KEY` or `GOOGLE_API_KEY` (Google Gemini)
- `OPENAI_API_KEY` (OpenAI)
- Local Ollama running at `http://127.0.0.1:11434`

## CLI Usage

Commands can be invoked with `python -m codebase_doctor.cli` (or `codebase-doctor` if installed).

### Clone a Remote Repository

```bash
python -m codebase_doctor.cli clone https://github.com/pallets/markupsafe
python -m codebase_doctor.cli clone https://github.com/pallets/markupsafe --target ./tmp_markupsafe --refresh
```

### Scan Architecture & Centrality

```bash
# Full scan on a local directory or remote URL
python -m codebase_doctor.cli scan --repo demo_repo
python -m codebase_doctor.cli scan --repo https://github.com/pallets/markupsafe/tree/main

# Incremental rescan (or force-refresh a cached remote clone)
python -m codebase_doctor.cli scan --repo demo_repo --incremental
python -m codebase_doctor.cli scan --repo https://github.com/pallets/markupsafe --refresh
```

### Ask Architectural Questions (Graph-RAG)

```bash
# Deterministic offline analysis
python -m codebase_doctor.cli ask "What does this repository do?" --repo https://github.com/pallets/markupsafe --provider offline

# Branch/subpath URL or specific symbol question
python -m codebase_doctor.cli ask "How does escape work?" --repo https://github.com/pallets/markupsafe/tree/main --provider offline

# Select a specific LLM provider and model
python -m codebase_doctor.cli ask "What depends on PaymentService?" --repo demo_repo --provider groq --model llama-3.3-70b-versatile
```

Supported `--provider` values: `auto`, `groq`, `gemini`, `openai`, `ollama`, `offline`.

### Analyze Change Blast Radius & Run Tests

```bash
# Analyze a file or symbol and run generated tests in an ephemeral temp directory
python -m codebase_doctor.cli impact payment_service.py --repo demo_repo

# Skip test execution or export reports
python -m codebase_doctor.cli impact payment_service.py --repo demo_repo --no-tests
python -m codebase_doctor.cli impact payment_service.py --repo demo_repo --export-md report.md --export-html report.html

# Save generated tests into the repository's tests/ directory or a custom directory
python -m codebase_doctor.cli impact payment_service.py --repo demo_repo --save-tests
python -m codebase_doctor.cli impact payment_service.py --repo demo_repo --output-dir ./generated_tests
```

### Inspect Git Diff Impact

```bash
# Uncommitted changes (falling back to HEAD~1 if working tree is clean)
python -m codebase_doctor.cli diff --repo .

# Diff against a base branch or ref, and export PR markdown / HTML
python -m codebase_doctor.cli diff --repo . --base main --no-tests --export-pr pr_impact.md --export-html diff_report.html
```

Supports `--refresh`, `--save-tests`, and `--output-dir` as well.

### Audit Static Risks

```bash
python -m codebase_doctor.cli risks --repo demo_repo
```

## Streamlit Web Dashboard

Launch the interactive dashboard:

```bash
streamlit run app.py
```

The dashboard provides six tabs:
1. **Ask Repository:** Multi-turn Graph-RAG chat with retrieved node/file citations, context inspector, and provider selector.
2. **Architecture & Graph:** Repository metrics, language distribution, PageRank ranking, and an interactive architecture graph.
3. **Change Impact & Tests:** Per-file blast radius scoring, interactive impact graph, risk flags, and on-demand ephemeral (or opt-in saved) `pytest` execution.
4. **Git Diff Review:** Working tree diff, base-ref diff, or simulated multi-file changeset impact analysis.
5. **Risk Audit:** Filterable table of detected security, logic, concurrency, memory-safety, and hardware/IoT risks.
6. **Export Reports:** Downloadable Markdown and HTML impact/changeset reports.

## Running Tests

```bash
python -m pytest tests -v
```

## Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md): Module-by-module design, graph model, blast radius scoring, parser pipeline, and Graph-RAG retrieval details.
