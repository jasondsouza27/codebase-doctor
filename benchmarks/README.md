# Benchmarks

Both need Python 3.12+ and the measured libraries installed. Versions used: networkx 3.6.1, joblib 1.5.2, jsonschema 4.26.0, mpmath 1.3.0, pyflakes 4.0.3, sympy 1.14.0, referencing 0.37.0. Measured on Windows 11, Python 3.13.

## Call graph: `python benchmarks/callgraph.py`

Runs part of each library's own test suite under `sys.monitoring`, records every caller and callee inside the
library, and compares those pairs with the static graph. About 5 minutes, mostly tracing sympy; `--traces DIR`
keeps the traces for reuse.

| Package | Files | Observed calls | Recall | Recall, named calls | Precision | Name-match recall | Name-match precision | Impact recall | Files listed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| networkx | 288 | 3021 | 47% | 73% | 77% | 50% | 53% | 67% | 14% |
| joblib | 46 | 363 | 83% | 86% | 97% | 83% | 70% | 62% | 8% |
| jsonschema | 25 | 324 | 51% | 53% | 99% | 64% | 61% | 74% | 45% |
| mpmath | 51 | 1776 | 44% | 60% | 97% | 51% | 79% | 69% | 30% |
| pyflakes | 8 | 354 | 72% | 72% | 100% | 54% | 96% | 80% | 33% |
| **Developed on, all** | 418 | 5838 | 50% | 68% | 86% | 54% | 63% | 68% | 26% |
| sympy | 854 | 13916 | 37% | 55% | 64% | 38% | 7% | 39% | 25% |
| referencing | 7 | 60 | 65% | 70% | 100% | 72% | 91% | 67% | 33% |
| **Held out, all** | 861 | 13976 | 37% | 55% | 64% | 38% | 7% | 39% | 29% |

- **Recall**: share of observed calls the graph contains. **Named calls** leaves out operators, `len()`,
  iteration and other methods Python calls without naming them.
- **Precision**: where a function was seen calling something named `f`, the share of the graph's links to an `f`
  that point at a function it really called. Possible overrides that the tests never ran count as wrong.
- **Name match**: links a call to every function with the same name.
- **Impact recall**: for each file, the share of files on a real call chain into it that `impact` lists.
  **Files listed** is how much of the library it lists on average.

Not measured: calls the tests never make, so the graph may contain correct links that nothing here confirms.

## Generated tests: `python benchmarks/mutation.py --seed 1`

Picks functions that a traced run saw being called from another file, makes one change at a time to the source,
and runs the tests generated from the original. About 2 minutes with 8 workers after tracing. The seed picks the functions:
seed 0 gives 80 of 101 caught, also without false alarms.

| Package | Breaking | Caught | By import checks alone | Harmless | False alarms | Attribution |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| networkx | 24 | 22 (92%) | 1 (4%) | 12 | 0 | 58/90 |
| joblib | 24 | 19 (79%) | 3 (12%) | 12 | 0 | 19/19 |
| jsonschema | 20 | 14 (70%) | 4 (20%) | 12 | 0 | 16/16 |
| mpmath | 19 | 15 (79%) | 6 (32%) | 18 | 0 | 23/23 |
| pyflakes | 14 | 11 (79%) | 0 (0%) | 18 | 0 | 11/11 |
| **All** | 101 | 81 (80%) | 14 (14%) | 72 | 0 | 127/159 |

| Mutation | Breaking | Caught | By import checks alone | Harmless | False alarms | Attribution |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| add_required | 30 | 14 (47%) | 1 (3%) | - | - | 34/66 |
| rename_param | 16 | 14 (88%) | 0 (0%) | - | - | 17/17 |
| remove_param | 28 | 26 (93%) | 2 (7%) | - | - | 37/37 |
| rename_function | 27 | 27 (100%) | 11 (41%) | - | - | 39/39 |
| add_optional | - | - | - | 30 | 0 | - |
| change_body | - | - | - | 30 | 0 | - |
| rename_unused | - | - | - | 12 | 0 | - |

```
Why breaking changes were missed:
   12  called through a variable, callback or alias
    6  method on an object of unknown type
    2  call uses *args or **kwargs
```

- **Breaking**: a new required parameter or a renamed function, or a renamed or removed parameter that an observed
  caller really passes. Ambiguous cases are left out.
- **Harmless**: a new optional parameter, a changed body, or renaming a parameter nobody passes by keyword.
  A failing test on one of these is a false alarm.
- **Caught**: a generated test fails that passed before the change. **By import checks alone** shows how many a
  plain "does it still import" test would have caught.
- **Attribution**: of the call sites reported as broken, the share known to call the changed function. The rest are
  mostly networkx methods that a subclass also defines, where the tool reports the call for each possible class.
