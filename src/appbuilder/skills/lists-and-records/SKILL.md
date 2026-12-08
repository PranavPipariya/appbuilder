---
name: lists-and-records
description: Apps that keep lists of things — trackers, notes, bookmarks, tasks, inventories, reading lists. Covers add/edit/delete, empty states, validation and sorting.
metadata:
  triggers: "track|list|add|save|notes?|tasks?|todo|bookmark|record|log|inventory|catalog|collection|crud|manage"
---

# Lists and records

## Planning
- Decide silently and list as assumptions: items persist; an empty list says what to do next; required
  fields are validated with an inline message; newest first unless the request implies another order.
- Worth a choice (reversible, so not a blocking question): sort order, whether items can be edited or
  only deleted, and status values when the request names them loosely.
- Only include delete/edit if the request implies them or they're necessary to make the app usable;
  otherwise offer them as optional extras.

## Building
- One table per kind of record with `owner_id`, `created_at`; zod schema shared by the form and the API.
- Server actions or `/api` routes with session checks; the UI re-renders from the database after each
  change (no optimistic state that can drift).
- Empty, loading and error states are real UI, not blank space.

## Testing
- Add an item, see it immediately, reload, still there; with data containing an apostrophe and emoji.
- Submitting an empty required field shows a message and saves nothing (wait for the request first).
- The empty state is visible for a brand-new user.
