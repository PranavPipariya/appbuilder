# Your hand-written bugs (Phase 5 slot)

Drop 5–10 JSON files here; they run as an independent test of the verifier and are reported separately from the model-written and rule-based bugs.

```json
{
  "id": "user-01",
  "class": "missing_authz",
  "description": "What the bug does, in one line",
  "source": "user",
  "edits": [
    { "file": "src/server/notes.ts", "find": "exact text in the template app", "replace": "the buggy version" }
  ]
}
```

`file` is relative to the generated app (`template/app/` for the template campaign). `find` must occur exactly once. Classes used so far: missing_authz, not_persisted, mocked_data, removed_handler, api_auth_removed, broken_migration, input_crash, missing_redirect — new ones are welcome.

Run: `uv run python -m appbuilder.evals_bugs --set user`
