---
name: stack-limits
description: What this builder's stack can and can't deliver (Next.js 16 + Postgres + Better Auth, with kits). Always used by the planner so it never promises something the builder can't build.
metadata:
  triggers: ".*"
  always: "planner"
---

# What the stack can deliver

## Planning
- Can: web apps (desktop and mobile browsers) with accounts, private and shared data, forms, lists,
  dashboards, file uploads, email, background jobs, instant updates between browsers (server-sent
  events), payments in test mode, and calls to third-party APIs when the user provides keys.
- Can't, so offer the nearest thing in plain words instead: native iOS/Android apps (offer a
  mobile-friendly web app); WebSockets (offer instant updates); peer-to-peer video/voice; long-running
  processes or anything needing a GPU; scraping sites that block bots.
- Needs a key from the user (mark as deferred with a visible placeholder until provided): AI/LLM features,
  maps, SMS, real payments, external data APIs.
- Keep the first version small enough to build and verify in one turn: at most ~12 requirements. Put the
  rest in optional extras for later turns.

## Building
- Stick to the template's stack. Don't add a separate server process, a different database or a
  WebSocket library.

## Testing
- If a requirement depends on something only the user can provide (a key, a real inbox), report it as
  not checkable from outside rather than writing a check that always fails.
