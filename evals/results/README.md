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
