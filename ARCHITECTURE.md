# Architecture Specification

This document describes the modules, data structures, and execution pipeline implemented in `codebase_doctor` and `app.py`.

---

## 1. System Topology

```text
Local Path / Git URL (/tree/<branch>/<subpath>, /blob/<branch>/<file>)
   │
   ▼
RepoManager (codebase_doctor/repo_manager.py)
   │  Shallow clone & cache, URL scoping, POSIX normalization, git diff, SHA-256 hashes
   ▼
CodeParser (codebase_doctor/parsers/)
   │  Python ast + Tree-sitter (JS/TS/TSX, C/C++/Arduino, Go) + regex visitors
   ├──────────────────────────────────────┐
   ▼                                      ▼
CodeGraph (codebase_doctor/graph.py)    RiskAnalyzer (codebase_doctor/risk_analyzer.py)
   │  nx.DiGraph + O(1) lookup indices     Static AST & regex checks
   ├──────────────────────┐               │
   ▼                      ▼               │
ImpactAnalyzer         GraphRAG           │
   │  Reverse BFS         │  Context +    │
   │  & Blast Radius      │  LLM / Offline│
   ▼                      ▼               ▼
TestGenerator & TestRunner             ReportGenerator & GraphVisualizer
   │  Ephemeral pytest execution          Rich CLI, Markdown, PR comment, HTML, vis-network
   ▼
CLI (codebase_doctor/cli.py) & Streamlit UI (app.py)
```

All high-level operations are coordinated by `CodebaseDoctor` in `codebase_doctor/doctor.py`.

---

## 2. Core Data Models (`codebase_doctor/models.py`)

- **`Symbol`** (`SymbolType`: `module`, `class`, `function`, `method`, `variable`, `test`, `struct`, `interface`, `enum`, `endpoint`, `schema`, `global`): Stores symbol name, `qualified_name`, normalized `file_path`, line range, `docstring`, `parameters`, `return_type`, `decorators`, cyclomatic `complexity`, bounded `source_code`, and `language`.
- **`DependencyEdge`** (`EdgeType`: `IMPORTS`, `CALLS`, `DEFINES`, `INHERITS`, `INSTANTIATES`, `TESTS`, `INCLUDES`, `REFERENCES`): Directed relation from `source` to `target` with optional `line_number` and `metadata`.
- **`RiskItem`** (`RiskCategory`, `RiskSeverity`: `LOW`, `MEDIUM`, `HIGH`, `CRITICAL`): Static finding with location, affected symbol, description, and remediation guidance.
- **`ImpactReport` & `ChangesetImpactReport`**: Target file(s), target symbols, `ImpactNode` entries (with hop `depth` and `dependency_path`), `affected_files`, `blast_radius_score`, `risk_areas`, `suggested_tests`, `detailed_risks`, and `affected_test_files`.
- **`TestSuiteExecution` & `TestResult`**: Subprocess `pytest` counts, duration, per-test outcomes, and raw output.

---

## 3. Component Breakdown

### Repository Ingestion & Git Diffing (`codebase_doctor/repo_manager.py`)

- **URL Parsing & Scoping (`ParsedGitURL`):** Normalizes local paths and remote Git URLs (`http://`, `https://`, `git://`, `ssh://`, `git@`, schemeless `github.com/`, `gitlab.com/`, `bitbucket.org/`), including GitHub/GitLab `/tree/<branch>/<subpath>` and `/blob/<branch>/<file>` plus Bitbucket `/src/<branch>[/<subpath>]` URLs.
  - `/tree/` (and Bitbucket `/src/` subpath) URLs check out the specified branch and set `scan_root` to the validated subpath while keeping `root_path` at the repository root.
  - `/blob/` URLs record `focus_file` to prioritize that file in Graph-RAG retrieval and UI defaults while indexing the full repository.
- **Caching & Shallow Clones:** Clones remote repositories with `--depth 1` and `GIT_TERMINAL_PROMPT=0` into `~/.cache/codebase_doctor/repos/<slug>-<hash>` (or `CODEBASE_DOCTOR_CACHE_DIR`). Existing checkouts are reused unless `refresh=True` (`--refresh`) triggers a fetch and reset.
- **Discovery & Hashing:** Walks `scan_root` while pruning ignored directories (`.git`, `node_modules`, `venv`, `.venv`, build/cache directories), lockfiles, minified assets (`.min.js`, `.min.css`, `.bundle.js`), and files larger than `512 KiB`. Computes SHA-256 hashes for incremental change detection (`get_incremental_changes`).
- **Diff Inspection:** `get_changed_files` inspects unstaged, staged, and untracked files (falling back to `HEAD~1` when clean) or diffs against a `base_ref`. Shallow clones automatically attempt `--deepen=1`, branch fetch, or `--unshallow` via `_ensure_ref_available` when needed.

### Polyglot Parsing (`codebase_doctor/parsers/` and `codebase_doctor/parser.py`)

`codebase_doctor/parser.py` is a compatibility re-export shim for the `codebase_doctor.parsers` package:

- **`base.py` (`CodeParser`, `BaseTreeSitterVisitor`, `_mask_text`):** Routes files by extension/name, caches Tree-sitter `Language` instances, strips comments/strings in `_mask_text` while preserving line numbers, and computes iterative AST cyclomatic complexity.
- **`python_parser.py` (`_ASTVisitor`, `parse_python_source`):** Uses Python's standard `ast` module to extract modules, classes, methods, functions, decorators, docstrings, McCabe complexity, imports, inheritance, instantiations, and calls.
- **`treesitter_parsers.py` (`_TreeSitterJSVisitor`, `_TreeSitterCppVisitor`, `_TreeSitterGoVisitor`):** Concrete Tree-sitter AST visitors for JavaScript/TypeScript/TSX/Vue/Svelte, C/C++/Headers/Arduino (`.ino`), and Go. If Tree-sitter grammars are unavailable or fail at runtime, `CodeParser` falls back automatically to the corresponding regex visitor.
- **`regex_parsers.py`:** Regex-based visitors for Java/Kotlin/Scala (`_JavaVisitor`), Rust (`_RustVisitor`), SQL (`_SqlVisitor`), Shell/PowerShell (`_ShellVisitor`), Config/Dockerfile/Makefile (`_ConfigVisitor`), fallback JS/C++/Go (`_JSVisitor`, `_CppArduinoVisitor`, `_GoVisitor`), and generic files (`_GenericVisitor`).

### Code Knowledge Graph (`codebase_doctor/graph.py`)

`CodeGraph` maintains two `networkx.DiGraph` instances:

1. **Symbol Graph (`self.graph`):** Nodes are symbol qualified names (`file_path`, `line_start`, `line_end`, `complexity`, `docstring`) and unresolved external targets; edges store `edge_type`.
2. **File Dependency Graph (`self.file_level_graph`):** Nodes are normalized POSIX file paths; edges represent cross-file dependencies.

Key mechanisms:
- **Two-Pass Indexing (`CodebaseDoctor.scan`):** Pass 1 parses all files, registers symbols, caches file hashes, and runs `RiskAnalyzer`. Pass 2 resolves and inserts edges once the full repository symbol table is populated.
- **Indexed Target Resolution (`_resolve_target`):** Uses O(1) lookup indices (`_file_by_basename`, `_symbols_by_short_name`, `_class_symbols_by_name`, `_suffix_index`) to resolve imports (relative paths, `@/` aliases, C/C++ header basenames, dotted module names) and calls (local file symbols first, dotted suffix matches, and PascalCase class names—never matching bare lowercase names globally across files).
- **Reverse BFS Traversal (`get_upstream_dependents`):** Walks `in_edges` via breadth-first search up to `max_depth`. Excludes `EdgeType.DEFINES` by default so container modules/classes are not falsely reported as callers of the symbols they define.
- **Incremental Updates (`remove_file`, `prune_orphan_nodes`):** On incremental scans, deleted and modified files are removed, only changed/added files are re-parsed and re-audited, surviving edges are re-linked, degree-0 orphan external nodes are pruned, and `file_level_graph` and PageRank caches are rebuilt.
- **Metrics:** PageRank centrality (`nx.pagerank`, `alpha=0.85`), filtered internal top symbols (`get_top_symbols` excluding unresolved references and tests), and cycle detection (`nx.simple_cycles` on `file_level_graph`).

### Change Impact & Blast Radius (`codebase_doctor/impact.py`, `codebase_doctor/formatting.py`)

- **Single-Target Analysis (`analyze_change`):** Resolves a target file or symbol, executes reverse BFS at symbol and file levels, filters test files into `affected_test_files`, and computes a bounded blast radius score (`5.0` to `98.0`) combining impacted file ratio (`40%`), impacted component ratio (`25%`), target PageRank centrality (`25%`), and component count (`10%`).
- **Multi-File Changeset Analysis (`analyze_changeset`):** Runs `analyze_change` per modified file, takes the union of affected components (retaining minimum hop depth) and affected files (excluding modified files themselves), deduplicates risks, and scales the combined score up to `99.0`.
- **Structural Signals & Formatting:** Appends high centrality, circular dependency participation, and high cyclomatic complexity (`>= 10`) notes, derives suggested test names from symbols/risks/dependents, and formats shared ASCII dependency trees via `codebase_doctor/formatting.py`.

### Static Risk Analyzer (`codebase_doctor/risk_analyzer.py`)

Runs per-file static checks during indexing and impact analysis (deduplicated by `(file_path, line_number, title)` with comment stripping via `_strip_line_comment`):
- **Cross-language regex & logic checks:** Hardcoded secrets/tokens (`SECRET_PATTERN`), string-formatted SQL execution (`SQL_INJECTION_PATTERN`), floating-point arithmetic on financial identifiers (`_check_universal_business_risks` for non-Python code files), and per-function non-Python refund boundary checks (`_extract_non_python_refund_blocks`).
- **Python AST checks (`_RiskVisitor` & `_check_python_business_logic_risks`):** Insecure deserialization (`pickle.load`/`pickle.loads`/`_pickle.loads`), command injection (`os.system`/`posix.system`), weak PRNG (`random.random`/`randint`/`choice`) near security identifiers, bare `except: pass` suppression, mutable default arguments (`list`/`dict`/`set`), floating-point arithmetic in financial contexts, per-function refund boundary checks, and payment status-transition exception checks (`process_payment`, `settle`, `charge` missing `FAILED`/`ERROR`).
- **Language-specific checks:** C/C++/Arduino (`strcpy`, `strcat`, `sprintf`, `gets`, security-context `rand()`, plus `.ino`/Arduino/ESP32 blocking `delay()` >= 100 ms and `while (!Serial)`), JS/TS (`eval`/`new Function`, security-context `Math.random`, `exec`/`execSync`), Shell (`rm -rf $VAR`, `eval $...`), and SQL (plaintext `password` columns without hash/salt indicators).

### Graph-Augmented RAG & LLM Providers (`codebase_doctor/rag.py`, `codebase_doctor/llm_provider.py`)

- **Intent Classification (`classify_query_intent`):** Classifies queries into `overview`, `impact`, `risk`, or `targeted`.
- **Hybrid Retrieval (`GraphRAG._find_relevant_symbols`):**
  - `overview` queries select diverse, non-config, non-test central code symbols ranked by PageRank.
  - Targeted/impact/risk queries tokenize camelCase, PascalCase, and `snake_case` identifiers, score exact filename/path matches, `focus_file` matches, symbol/qualified names, docstrings, bounded source tokens, and PageRank tie-breakers, deprioritize config/test noise unless requested, and enforce per-file diversity caps.
  - Weak follow-up queries (`top_score < 12.0`) are augmented with the previous user turn from conversation history.
- **Context Assembly:** Combines a cached `=== Repository Overview ===` block (metrics, languages, circular cycles, top symbols, directory layout, README excerpt), `=== Symbol: ... ===` blocks (signature, complexity, docstring, 2-hop upstream callers, 2-hop downstream callees, file risks, bounded source), and `=== Detected Static Risks ===`.
- **Providers & Lazy Resolution:** `CodebaseDoctor.llm` resolves lazily so `scan`, `impact`, `risks`, and `diff` incur zero network probing overhead. Supported providers:
  - `OfflineDoctorEngine` (deterministic structured synthesis, zero external APIs)
  - `GroqProvider`, `OpenAIProvider`, `GeminiProvider`, `OllamaProvider` (via `httpx`)
  - On `LLMProviderError`, `GraphRAG.answer_query` automatically falls back to `OfflineDoctorEngine` and surfaces `used_fallback` and `provider_error`.

### Test Generation, Execution, Reporting & Visualization

- **Test Generation (`codebase_doctor/test_generator.py`):** Generates `pytest` suites from AST symbols, runtime `inspect` signatures, and static risks (with optional LLM generation when `use_llm=True` and a non-offline provider is active, plus fallback suites for non-Python targets). By default `CodebaseDoctor` writes generated suites to an ephemeral directory under `<tempdir>/codebase_doctor_tests/<repo_hash>/` rather than mutating the target repository; `--save-tests` or `--output-dir` overrides this.
- **Test Execution (`codebase_doctor/test_runner.py`):** Locates a target `.venv`/`venv` Python with `pytest` installed before falling back to `sys.executable`, sets `PYTHONPATH` to include `scan_root` and `repo_root`, runs `pytest -v --tb=short` in a subprocess, and parses per-test results.
- **Reporting (`codebase_doctor/reporter.py`):** Renders Rich terminal panels/trees/tables, Markdown reports, GitHub PR review comments, and standalone HTML reports.
- **Visualization (`codebase_doctor/visualizer.py`):** Builds interactive `vis-network` HTML views for both single/changeset blast radius graphs (color-coded by ground zero, depth 1, depth 2+, and surrounding nodes) and full-repository architecture graphs (grouped by language and sized by PageRank).
- **UI (`app.py`):** Streamlit application caching indexed `CodebaseDoctor` instances per repository independently of the selected AI engine (`@st.cache_resource`), exposing Ask Repository, Architecture & Graph, Change Impact & Tests, Git Diff Review, Risk Audit, and Export Reports tabs.
