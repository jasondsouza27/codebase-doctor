# Benchmarks

Both need Python 3.12+ and the measured libraries installed. Versions used: networkx 3.6.1, joblib 1.5.2, jsonschema 4.26.0, mpmath 1.3.0, pyflakes 4.0.3, sympy 1.14.0, referencing 0.37.0. Measured on Windows 11, Python 3.13.

## Call graph: `python benchmarks/callgraph.py`

Runs part of each library's own test suite under `sys.monitoring`, records every caller and callee inside the
library, and compares those pairs with the static graph. About 5 minutes, mostly tracing sympy; `--traces DIR`
keeps the traces for reuse.

| Package | Files | Observed calls | Recall | Recall, named calls | Precision | Confirmed | Name-match recall | Name-match precision | Impact recall | Files listed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| networkx | 288 | 3021 | 58% | 82% | 77% | 49% | 50% | 53% | 75% | 17% |
| joblib | 46 | 363 | 88% | 91% | 92% | 74% | 84% | 70% | 67% | 9% |
| jsonschema | 25 | 324 | 87% | 91% | 98% | 82% | 65% | 62% | 90% | 59% |
| mpmath | 51 | 1776 | 55% | 75% | 96% | 69% | 53% | 73% | 80% | 34% |
| pyflakes | 8 | 354 | 86% | 87% | 100% | 91% | 54% | 96% | 80% | 33% |
| **Developed on, all** | 418 | 5838 | 62% | 82% | 86% | 60% | 54% | 62% | 75% | 30% |
| sympy | 854 | 13916 | 40% | 60% | 64% | 42% | 38% | 7% | 48% | 32% |
| referencing | 7 | 60 | 70% | 75% | 100% | 70% | 73% | 92% | 67% | 33% |
| **Held out, all** | 861 | 13976 | 40% | 60% | 64% | 43% | 38% | 7% | 48% | 32% |

- **Recall**: share of observed calls the graph contains. **Named calls** leaves out operators, `len()`,
  iteration and other methods Python calls without naming them.
- **Precision**: where a function was seen calling something named `f`, the share of the graph's links to an `f`
  that point at a function it really called. Possible overrides that the tests never ran count as wrong.
- **Confirmed**: share of all the graph's links from functions that ran which really happened. Low by nature, since
  tests don't take every branch, but it would drop if the graph started guessing.
- **Name match**: links a call to every function with the same name.
- **Impact recall**: for each file, the share of files on a real call chain into it that `impact` lists.
  **Files listed** is how much of the library it lists on average.

Not measured: calls the tests never make, so the graph may contain correct links that nothing here confirms.

## Generated tests: `python benchmarks/mutation.py --seed 1`

Picks functions that a traced run saw being called from another file, makes one change at a time to the source,
and runs the tests generated from the original. About 2 minutes with 8 workers after tracing. The seed picks the functions.

Developed on:

| Package | Breaking | Caught | By import checks alone | Harmless | False alarms | Attribution |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| networkx | 24 | 24 (100%) | 1 (4%) | 12 | 0 | 69/99 |
| joblib | 24 | 22 (92%) | 3 (12%) | 12 | 0 | 22/22 |
| jsonschema | 20 | 20 (100%) | 4 (20%) | 12 | 0 | 22/22 |
| mpmath | 19 | 16 (84%) | 6 (32%) | 18 | 0 | 24/24 |
| pyflakes | 14 | 11 (79%) | 0 (0%) | 18 | 0 | 11/11 |
| **All** | 101 | 93 (92%) | 14 (14%) | 72 | 0 | 148/178 |

| Mutation | Breaking | Caught | By import checks alone | Harmless | False alarms | Attribution |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| add_required | 30 | 23 (77%) | 1 (3%) | - | - | 46/76 |
| rename_param | 16 | 16 (100%) | 0 (0%) | - | - | 20/20 |
| remove_param | 28 | 27 (96%) | 2 (7%) | - | - | 41/41 |
| rename_function | 27 | 27 (100%) | 11 (41%) | - | - | 41/41 |
| add_optional | - | - | - | 30 | 0 | - |
| change_body | - | - | - | 30 | 0 | - |
| rename_unused | - | - | - | 12 | 0 | - |

```
Why breaking changes were missed:
    6  called through a variable, callback or alias
    2  call uses *args or **kwargs
```

Held out (`--only sympy referencing --seed 1`), measured just before `python_flow.py` was added:

| Package | Breaking | Caught | By import checks alone | Harmless | False alarms | Attribution |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| sympy | 24 | 22 (92%) | 9 (38%) | 18 | 0 | 25/28 |
| referencing | 19 | 16 (84%) | 7 (37%) | 17 | 0 | 14/14 |
| **All** | 43 | 38 (88%) | 16 (37%) | 35 | 0 | 39/42 |

- **Breaking**: a new required parameter or a renamed function, or a renamed or removed parameter that an observed
  caller really passes. Ambiguous cases are left out.
- **Harmless**: a new optional parameter, a changed body, or renaming a parameter nobody passes by keyword.
  A failing test on one of these is a false alarm.
- **Caught**: a generated test fails that passed before the change. **By import checks alone** shows how many a
  plain "does it still import" test would have caught.
- **Attribution**: of the call sites reported as broken, the share known to call the changed function. The rest are
  mostly networkx methods that a subclass also defines, where the tool reports the call for each possible class.

## Unmodified code: `python benchmarks/unchanged.py`

Generates tests for every file that another file uses and runs them without changing anything, so any failure is a
false alarm. Skipped checks need a dependency or platform feature that wasn't available.

| Library | Files | Checks | Skipped | False alarms |
| --- | ---: | ---: | ---: | ---: |
| networkx | 285 | 6974 | 468 | 0 |
| joblib | 40 | 348 | 10 | 0 |
| jsonschema | 11 | 147 | 12 | 0 |
| mpmath | 47 | 1306 | 55 | 0 |
| pyflakes | 5 | 16 | 0 | 0 |
| referencing | 5 | 46 | 3 | 0 |

sympy is left out here: its core files have hundreds of callers each, which makes the full run very long.
