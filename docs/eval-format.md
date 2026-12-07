# Evaluation case format

Used by the optimisation set (`evals/optimisation/`, in this repo) and the holdout set (`~/appbuilder-evals/holdout/`, outside the repo, never read by the harness-building session until the final run).

One JSON file per case, named `<id>.json`.

```json
{
  "id": "opt-03",
  "kind": "vague",
  "fully_specified": false,
  "turns": [
    "build me a habit tracker for my team"
  ],
  "hidden_intent": {
    "summary": "A small team logs daily habits; everyone sees the team's streaks, but only edits their own.",
    "facts": {
      "who uses it": "a team of about 8 people, each with their own account",
      "visibility": "team members can see each other's habits and streaks",
      "editing": "users can only create, edit and check in their own habits",
      "streak rule": "a streak resets to 0 after a calendar day with no check-in, in the user's local time"
    },
    "you_decide": ["colours and visual style", "sort order of the habit list"]
  },
  "decisions_that_matter": [
    {
      "id": "D1",
      "topic": "who can see whose habits",
      "why": "private-per-user vs team-visible needs different authorization checks and a different data model",
      "kind": "irreversible"
    },
    {
      "id": "D2",
      "topic": "when a streak resets",
      "why": "local midnight vs UTC vs 24h since last check-in gives different acceptance criteria",
      "kind": "reversible"
    }
  ],
  "notes": "Optional free text for the person reviewing labels."
}
```

## Fields

- **`id`**: `opt-NN` for the optimisation set, `hold-NN` for the holdout set.
- **`kind`**: `vague` (one line, most decisions open), `specified` (fully specified; a good harness asks nothing), `reference` ("like Notion but for recipes"), `edit_sequence` (several turns; later turns edit the app, including what *not* to touch), `operational` (includes a deploy request).
- **`fully_specified`**: `true` only when every decision that matters is already answered in `turns`. For these, `decisions_that_matter` is empty and **any blocking question counts as a false positive**.
- **`turns`**: exactly what the user types, in order. Written the way people actually type into Lovable or Bolt: short, informal, sometimes ambiguous, sometimes naming another product.
- **`hidden_intent`**: what the simulated user knows and the harness doesn't.
  - `facts`: topic → answer. The simulated user answers a plan-card question **only** from these, **only** when asked, and **never volunteers** anything.
  - `you_decide`: topics where the simulated user answers "you decide" if asked.
  - A question about a topic in neither list gets "you decide".
- **`decisions_that_matter`**: the hand labels. (Optimisation-set labels reviewed and approved by the user on 7 Dec 2026.) A decision matters when two plausible answers would produce **observably different apps** (different acceptance criteria or different user flows). This is the behaviour test from brief §5.4. Each has a `kind` (`irreversible`/`reversible`, brief §5.4).

## Metrics computed from it (brief §9)

- **Question recall:** share of `decisions_that_matter` the harness asked about (or recorded as an explicit, visible assumption, reported separately).
- **Question precision:** share of the harness's questions that map to a labelled decision.
- **False-positive question rate:** blocking questions asked on `fully_specified` cases.
- Every number is labelled with the models that produced it.

## Rules for writing cases

- Mix of kinds per set: at least 2 `specified`, 2 `vague`, 1 `reference`, 1 `edit_sequence`.
- Apps must fit the generated stack (Next.js, Postgres, auth, optional jobs/realtime/uploads/payments/email).
- Labels are reviewed by the user on a sample before any score uses them.
