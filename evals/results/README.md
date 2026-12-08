# Intent eval results (optimisation set, turn 1)

Run: `uv run python -m appbuilder.evals_intent`. Each JSON file records the models, per-case questions, simulated-user answers, matches and cost.
Recall/precision exclude `edit_sequence` cases (their labels belong to later turns; measured by the multi-turn eval in Phase 6).

| Run | Change | Recall | Visible coverage | Precision | Specified cases with questions | Avg questions | $ |
|---|---|---|---|---|---|---|---|
| 20261207-224653 | first draft, opt-01 only | 1.0 | 1.0 | 0.25 | – | 12 | 0.003 |
| 20261207-225333 | **in-scope rule** (feature ideas → opt-in extras) — **kept** | 0.545 | 0.682 | 0.371 | 3/3 (10 q) | 4.25 | 0.031 |
| 20261207-225912 | + materiality/settled filter — **reverted** (hurt recall and precision) | 0.318 | 0.545 | 0.269 | 3/3 (6 q) | 3.5 | 0.033 |

Models: intent `deepseek/deepseek-v4-flash`; behavior test and matcher `anthropic/claude-haiku-5.5`; simulated user `deepseek/deepseek-v4-flash`.
Note: single runs vary even at temperature 0; changes should be compared over repeated runs (budgeted in Phase 5).
Open problem: questions on fully specified prompts (target 0). Next idea: a whole-request completeness check before per-question judging.

# Seeded-bug campaign (verifying the verifier, brief §6.12)

Run: `uv run python -m appbuilder.evals_bugs --set template`. App: the golden template (auth + CRUD + ownership), its 5 checks promoted to acceptance checks. Deterministic pipeline only: **no model calls, $0**.

| Run | Bugs detected | Clean runs falsely flagged | Note |
|---|---|---|---|
| 20261207-234322 | **7/8** | **0/3** | missed `input_crash`: the check asserted "no error page" right after the click, before the server answered |
| 20261207-234542 (bug-07 + 1 clean) | bug-07 **detected** | 0/1 | check now waits for the POST and asserts status < 500; same rule added for the check author |

By class (after the fix): missing_authz ✓ · not_persisted ✓ · mocked_data ✓ · removed_handler ✓ · api_auth_removed ✓ · broken_migration ✓ · input_crash ✓ · missing_redirect ✓ (also caught by typecheck/build/boot).

Observations:
- `broken_migration` (column renamed in the SQL) passed the static migration check and was caught only by behavior. A schema-vs-migration drift check (generate into a temp dir; any new migration = drift) would catch it statically.
- Checks run serially, so after the first failure the rest are skipped and also show as failing; "caught by" lists overstate attribution. Detection is unaffected.
- Model-written bugs (`--generate`) and the user's hand-written bugs (`evals/bugs/user/`) use the same runner; pending the cost go-ahead and the user's bugs.

## Intent: reversible decisions become non-blocking choices (8 Dec)

Brief §5.4: irreversible decisions wait for the user; reversible ones resolve to the recommended default. In Plan mode, reversible-but-distinguishable decisions are now shown on the card as changeable choices (`q2 b`) instead of blocking questions. Evaluator fixed at the same time (opt-in extras now count as offered), and both arms run with the fixed evaluator, 2 runs each:

| | ask everything (`--ablate reversible_defaults`) | **split (kept)** |
|---|---|---|
| Questions on fully specified prompts | 7, 10 (avg 8.5) | **0, 1 (avg 0.5)** |
| Blocking questions per case | 3.17, 3.75 | **1.08, 1.50** |
| Blocking-question precision | 0.46, 0.32 | 0.36, 0.54 |
| Decision recall (asked or offered) | 0.73, 0.68 | 0.59, 0.77 |
| Visible coverage | 0.77, 0.82 | 0.68, 0.82 |

Also tried and **reverted** (2 runs): a "settled by the request" judge criterion — recall 0.41/0.50, specified-prompt questions 9/10 (no improvement).
