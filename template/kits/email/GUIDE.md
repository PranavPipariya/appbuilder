## Kit: email (SMTP; Mailpit locally)

Env: `SMTP_URL` (dev: `smtp://mailpit:1025`), `EMAIL_FROM`. Production uses the provider's SMTP URL (keys from planning, never invented; without one the feature is deferred and stubbed visibly).

Rules:
- One sender: `src/lib/email.ts` with `nodemailer.createTransport(process.env.SMTP_URL)`; plain-text + HTML bodies.
- Links in emails use `BETTER_AUTH_URL` as the base; tokens are random, single-use, stored hashed with an expiry.
- Sending never blocks a request on failure: log and surface a retry, or send from a background job (jobs kit).

```ts
// src/lib/email.ts
import nodemailer from "nodemailer";
const transport = nodemailer.createTransport(process.env.SMTP_URL);
export async function sendEmail(to: string, subject: string, text: string, html?: string) {
  await transport.sendMail({ from: process.env.EMAIL_FROM ?? "app@example.test", to, subject, text, html: html ?? text });
}
```

Verification recipe: trigger the email from the UI, then poll Mailpit's API from the runner (`GET http://mailpit:8025/api/v1/search?query=to:<address>`), assert one message to the right recipient, fetch it (`GET /api/v1/message/<ID>`), extract the link, open it with `page.goto`, and assert the expected outcome.
