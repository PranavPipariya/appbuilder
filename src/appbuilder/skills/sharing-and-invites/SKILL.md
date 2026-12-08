---
name: sharing-and-invites
description: Share links, invite links and public pages — joining a room, club or list by link, read-only public views, inviting friends. Read before building anything that hands a URL to someone else.
metadata:
  triggers: "share|sharing|invite|link|join|public|read-only|friends|guest|collaborat"
---

# Sharing and invites

## Planning
- The decision that matters (ask if unclear, it's hard to undo): does opening the link require an
  account? "Anyone with the link" vs "signed-in users with the link" changes auth, data and privacy.
- Decide silently: links use an unguessable random code (not the database id); the owner can see and
  copy the link with one click; a used or invalid code shows a friendly "this link doesn't work" page,
  not a crash; joining twice is harmless ("you're already in").
- Public read-only pages never show private fields (emails, other users' data).

## Building
- Store an `invite_code` (≥ 10 random URL-safe characters, `crypto.randomUUID()` sliced or nanoid) with a
  unique index; route `/join/[code]` or `/r/[code]`.
- Render the full absolute link from the request's host (`headers()` / the public URL), so it works
  locally, in the test environment and in production; never hard-code `localhost`.
- "Copy link" uses `navigator.clipboard.writeText` with a visible "Copied" confirmation and the link also
  shown as text, so it works where the clipboard API is blocked.
- Joining checks membership server-side and is idempotent.

## Testing
- Read the link from the page as a user would (the visible text or the copy button's target), open it in
  a second browser context, and complete the join.
- An invalid code shows a friendly message and status < 500.
- If joining needs an account, a signed-out visitor is sent to sign in and lands back in the room after.
