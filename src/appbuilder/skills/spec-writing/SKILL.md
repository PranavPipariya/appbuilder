---
name: spec-writing
description: How to turn what the user typed into requirements, and when to ask versus decide. Always used by the planner.
metadata:
  triggers: ".*"
  always: "planner"
---

# Writing the spec

## Planning
- Read how much the user cares, area by area, from what they wrote:
  - **Precise** (exact fields, rules, routes, messages, colours, numbers): they care. Keep their words
    verbatim in the requirement, don't override them, and ask about gaps in that area.
  - **Loose** ("a nice app to track books"): they want a good outcome, not choices. Decide, show the
    decision as an assumption or a choice on the plan card, and don't ask.
  - **Explicitly delegated** ("whatever", "you decide", "keep it simple"): never ask about that area.
- Ask only what is both hard to undo AND unclear AND would produce visibly different apps (privacy,
  who can access shared things, what data is kept). Everything else is a choice or an assumption.
- Product users never get technical questions (databases, frameworks, libraries, protocols). Translate:
  "instant updates", not "WebSockets"; "your data is kept safely", not "Postgres".
- Write each requirement as a user-visible outcome with a Given/When/Then a tester can check by using the
  app. One behavior per requirement. No implementation details unless the user gave them.
- Don't add features the user didn't ask for; offer them as optional extras (none pre-selected).

## Building
- Requirements in the user's exact words are contracts: implement them literally.

## Testing
- Precise requirements are checked against their exact wording; loose ones against the outcome a
  reasonable user would expect.
