Each file holds one TypeScript construct that lizard 1.24.1 (quality-report 0.3.2 to 0.6.0)
misparsed, folding the functions after it into the function that contains it, plus the
functions that got folded. `nullish-defaults.ts` covers lizard 1.24.1 counting each `??` as two
branches. `tests/test_complexity.py::test_lizard_parses_typescript_fold_triggers` pins the
correct parse.
