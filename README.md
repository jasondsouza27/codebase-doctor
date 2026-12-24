# Codebase Doctor

[![CI](https://github.com/jasondsouza27/codebase-doctor/actions/workflows/ci.yml/badge.svg)](https://github.com/jasondsouza27/codebase-doctor/actions/workflows/ci.yml)

"If I change this function, what breaks?"

Codebase Doctor parses a repository into a dependency graph, follows it backwards
from the code you changed, and shows what depends on it. For Python it also
writes tests that replay every call it found against the new signature, so a
renamed parameter fails in the pull request instead of in production.

![Impact of changing payment_service.py](docs/dashboard.png)

## Example

Rename the `amount` parameter of `convert_currency` in the demo repo, then:

```
$ codebase-doctor diff        # output shortened

Changed: payment_service.py, PaymentService.convert_currency
Blast radius: 33.3% of other non-test files

 ├── InvoiceService (invoice_service.py)
 └── OrderService (order_service.py), depth 2

Generated tests: 3 of 4 passed, 1 failed
FAIL  invoice_service.py:25 calls PaymentService.convert_currency(amount=..., from_curr=..., to_curr=...):
      call no longer matches signature (self, value: float, from_curr: str, to_curr: str) -> float
```

Only `convert_currency` was edited, so only its callers are listed, not
everything that uses the file. The command exits with 1, which fails the CI job.

## Does it work?

I measured it on real libraries instead of trusting the demo.

**Call graph.** [benchmarks/callgraph.py](benchmarks/callgraph.py) runs each library's own tests
under a tracer, records which function really called which, and compares that
with the graph.

The resolver was written while looking at its mistakes on five packages, so the honest
numbers are the two it had never seen (sympy and referencing):

| | Observed calls | Calls by name found | Links that are correct | Same, matching by name only |
| --- | ---: | ---: | ---: | ---: |
| Never seen: sympy, referencing | 13,976 | 55% | 64% | 7% |
| Developed on: networkx, joblib, jsonschema, mpmath, pyflakes | 5,838 | 68% | 86% | 63% |

- "Calls by name" leaves out operators, `len()`, iteration and other methods Python calls
  implicitly. Counting those too, recall is 37% and 50%.
- "Matching by name only" links a call to every function with that name, like a text search.
- "Correct" is strict: when a call may reach several overrides, those the tests didn't happen to
  run count as wrong.

Per package results are in [benchmarks/README.md](benchmarks/README.md). A full scan of sympy (1,532 files,
750,000 lines) took about 90 seconds on a laptop with other work running; later scans re-parse only changed files.

**Generated tests.** [benchmarks/mutation.py](benchmarks/mutation.py) makes one signature change at a
time to functions that other files call, and checks whether the generated tests notice.

Across networkx, joblib, jsonschema, mpmath and pyflakes they caught **81 of 101 breaking
changes** (80%) and raised **no false alarms on 72 harmless ones**. Renamed functions were always
caught (27 of 27) and new required parameters least often (14 of 30), because many of those functions
are only called through tables or variables. Target functions came from the traced runs, not from the tool
itself, but these are the packages it was developed on, so expect somewhat less elsewhere.

## Install

```bash
git clone https://github.com/jasondsouza27/codebase-doctor.git
cd codebase-doctor
pip install -e ".[dashboard]"
```

Python 3.10 or newer, and `git` for `diff` and remote repositories.

## Use

```bash
codebase-doctor impact payment_service.py --repo demo_repo   # a file or a symbol
codebase-doctor diff --base main                             # everything on this branch
codebase-doctor ask "what calls process_payment?" --repo demo_repo
codebase-doctor risks --repo demo_repo                       # static checks
codebase-doctor scan --repo https://github.com/owner/name    # graph statistics
streamlit run app.py                                         # dashboard
```

`impact` and `diff` import the analysed project to run the generated tests. Use
`--no-tests` on code you don't trust.

**In CI:** [impact-comment.yml](.github/workflows/impact-comment.yml) runs `diff` on each pull request and
keeps one comment up to date with the affected files, the broken call sites and
what to check. The job that runs the pull request's code has a read-only token.

## How it works

```
source files ──> parsers ──> linker ──> graph ──> impact ──> tests, report, PR comment
                    │                     │
                 disk index           ask (graph + optional LLM)
```

1. **Parse.** One visitor per language: `ast` for Python, Tree-sitter for
   JavaScript/TypeScript, C/C++/Arduino and Go, simple pattern matching for Java, Rust, SQL,
   shell and config files. Results are cached by content hash, so later runs only
   re-parse files that changed.
2. **Link** ([python_linker.py](codebase_doctor/python_linker.py)). Resolves what one file can't: names
   re-exported by a package, inherited methods, `super()`, attributes and variables holding
   instances, and overrides (a call to `Shape.area` may run `Square.area`). If the type of `x` is
   unknown, `x.save()` is linked only when a single class hierarchy defines `save`.
   Otherwise it is left out, not guessed.
3. **Find the impact.** A diff is mapped to the functions whose lines changed. A
   breadth-first search then runs backwards over calls, inheritance and references.
   Imports count for one step only: importing a file that imports the change isn't
   a dependency on it.
4. **Check.** For each call into the changed code, a generated pytest test binds the recorded
   arguments to the current signature with `inspect.Signature.bind`.

**Ask** picks the symbols a question is about and collects their callers, callees, source
and findings from the graph. With an LLM key set, that context goes to the
model. Without one you get the facts directly.

## Limits

- Static analysis can't see calls made through `getattr`, dispatch tables or
  callbacks passed around as values. That's most of the missing recall above, so treat
  the list as "at least these".
- Contract tests catch signature changes, not changes in behaviour. `--llm-tests`
  asks an LLM for behaviour tests, which need review.
- Test generation is Python only. JavaScript resolution doesn't track the types of
  variables. Java, Rust, SQL and shell have imports and definitions, but not calls.
- The risk checks are pattern rules meant to prompt a review. Expect false positives.

## LLM setup (optional)

Only `ask` and `--llm-tests` use a model. The first key found is used:
`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GROQ_API_KEY` or `GEMINI_API_KEY`. The
dashboard can also use a local Ollama server. `CODEBASE_DOCTOR_MODEL` overrides the model.

## Development

```bash
pip install -e ".[dev]"
python -m pytest
python benchmarks/callgraph.py     # needs Python 3.12+ and the libraries it measures
```

`demo_repo/` is a small made-up service with deliberate defects, used by the tests and
the examples. MIT licensed.
