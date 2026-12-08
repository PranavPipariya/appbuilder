---
name: realtime-multiplayer
description: Rooms that several people join by link and see each other's actions live — turn-based games (tic-tac-toe, chess, quizzes), shared boards, live votes. Read before building anything where two browsers must stay in sync.
metadata:
  triggers: "multiplayer|real-?time|live|instantly|turn|game|room|lobby|opponent|play (with|against)|tic.?tac.?toe|chess|quiz|together"
---

# Realtime multiplayer

## Planning
- Say "instant updates" to the user, never a technology. This stack delivers live updates with
  server-sent events plus Postgres LISTEN/NOTIFY (the realtime kit), not WebSockets. Never put
  "WebSocket" in a requirement.
- Standard, decide silently and list as assumptions: the server is the referee (it validates every
  move; the browser only displays); state lives in the database, so a reload or a dropped connection
  loses nothing; a player who reloads rejoins their seat; moves appear for the other player within
  about a second.
- Worth asking only if the request leaves it open and it changes the app: who can join (anyone with
  the link vs signed-in users), what a third visitor sees (spectate vs "room full"), and what happens
  after a game ends (rematch in the same room vs a new room).
- Turn games need these requirements spelled out: whose turn it is is shown; out-of-turn moves and
  moves on taken cells are rejected by the server; the winner (or a draw) is detected and shown to both
  players; the board is locked after the game ends.

## Building
- Follow the realtime kit guide in project memory (`## Kit: realtime`): an SSE route per room that
  LISTENs on a channel, NOTIFY after every committed change, and a client that refetches state on every
  event and on reconnect. Don't add a WebSocket server; Next.js route handlers can't host one here.
- Tables: `room` (id, invite code, status, created_by), `room_player` (room_id, user_id, seat X/O),
  `move` (room_id, seat, cell, created_at) or a `board` column plus a `turn` column. Derive the board from
  the database on every request.
- Put the rules in one pure function `applyMove(state, seat, cell) → {state} | {error}` and call it in
  the API route inside a transaction (lock the room row: `SELECT … FOR UPDATE`) so two fast clicks can't
  both win the race.
- Winner check is a pure function over the 8 lines of a 3×3 board (generalise for other boards).
- The client never decides validity; it sends the move and renders whatever the server returns.
- Keep each step small: schema → room create/join API → move API with rules → SSE stream → UI. Run
  `pnpm build` after each; if the same error repeats, stop and change the approach instead of re-reading.

## Testing
- Two players = two browser contexts, each signed up separately (or joining by link if joiners don't
  need accounts). Player A creates the room and reads the invite link from the page; player B opens it.
- Live sync: A makes a move; B sees it without reloading (wait up to ~5 s for the cell to change).
- Rules: B tries to move on A's turn → nothing changes (also check the API returns a 4xx); clicking a
  taken cell changes nothing; a winning line shows the same winner to both players; the board stops
  accepting moves.
- Persistence: reload either page mid-game; the board is unchanged.
