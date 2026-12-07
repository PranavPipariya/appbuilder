## Kit: payments (Stripe test mode only)

Env: `STRIPE_SECRET_KEY` (a `sk_test_…` key from planning; without one the feature is deferred and stubbed visibly — never a live key), `STRIPE_WEBHOOK_SECRET` (dev: printed by the stripe-cli service; the harness sets it), `STRIPE_PRICE_ID` or inline price data.

Rules:
- Checkout: `POST /api/checkout` (signed in) creates a Checkout Session with `client_reference_id = session.user.id`, success/cancel URLs from `BETTER_AUTH_URL`, and redirects to `session.url`.
- Access is granted ONLY by the webhook, never by the success page: `POST /api/stripe/webhook` reads the raw body (`await req.text()`), verifies with `stripe.webhooks.constructEvent(body, sig, secret)`, and on `checkout.session.completed` grants access in the database.
- Idempotent: store processed `event.id` in a `stripe_event` table with a unique constraint; a replayed event changes nothing.
- Never trust amounts or user ids from the client.

Verification recipe: as a signed-in user start checkout, complete Stripe's hosted page with the published test card `4242 4242 4242 4242`, any future expiry, any CVC; wait (up to 30s) until the database shows access granted for that user via `DB_RO_URL`; replay the same webhook event (the harness can trigger `stripe events resend <id>` through the stripe-cli service) and assert nothing changes (no duplicate grant). A second user has no access.
