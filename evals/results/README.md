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
