---
name: accounts-and-privacy
description: Sign-in, ownership and who-can-see-what for apps with user data. Read for any app where people sign in or own records.
metadata:
  triggers: "sign ?in|sign ?up|log ?in|account|user|my |private|privacy|owner|only (i|me)|team|members?|role|admin"
---

# Accounts and privacy

## Planning
- The template already has email + password sign-in (Better Auth). Don't ask about it; list it as an
  assumption. Ask only when the request implies something else (Google sign-in, no accounts at all,
  teams with roles).
- Privacy is the one area worth a question when unclear, because it's hard to undo: is a user's data
  private, shared with a group, or public? Default to private and say so.
- Standard requirements to include (as assumptions unless the user said otherwise): signed-out visitors
  are sent to sign-in for private pages; one user never sees another's records in pages or the API; data
  survives reloads and new sessions.

## Building
- Every user-owned table has `owner_id` → `user.id` (cascade delete). Take the owner from the server
  session (`getSession()`), never from the request.
- Every API route checks the session first and returns 401 when signed out, before reading the body.
  Item routes (`/api/x/[id]`) also check ownership and return 404 for someone else's record.
- Protect pages on the server: `const session = await getSession(); if (!session) redirect("/sign-in")`
  inside a component rendered in `<Suspense>`.

## Testing
- Privacy checks act like a curious second user: sign up user B in a new browser context, open user A's
  page URLs and API URLs (including item URLs with A's real ids), and expect to be refused or see nothing.
- Signed out = a brand-new context that never signed in. `page.request` shares the signed-in cookies.
- Cover every API route the requirement is about, including item routes and every method (GET, POST,
  PATCH/PUT, DELETE).
