// Template self-test: proves the toolchain (auth, persistence, ownership, read-only DB role,
// runner) works end to end. It is NOT an acceptance check and counts toward no ledger entry.
import { expect, test, type Page } from "@playwright/test";
import { Client } from "pg";

const run = Date.now().toString(36);
const userA = { email: `a-${run}@example.test`, password: "password-a-123" };
const userB = { email: `b-${run}@example.test`, password: "password-b-123" };
const noteBody = `A's note ${run} — it's private`;

async function signUp(page: Page, u: { email: string; password: string }) {
  await page.goto("/sign-up");
  await page.getByTestId("email-input").fill(u.email);
  await page.getByTestId("password-input").fill(u.password);
  await page.getByTestId("sign-up-submit").click();
  await expect(page).toHaveURL(/\/notes$/);
  await expect(page.getByTestId("signed-in-as")).toContainText(u.email);
}

async function ro<T>(fn: (c: Client) => Promise<T>): Promise<T> {
  const c = new Client({ connectionString: process.env.DB_RO_URL });
  await c.connect();
  try {
    return await fn(c);
  } finally {
    await c.end();
  }
}

test.describe.configure({ mode: "serial" });

test("data round-trip: create in UI, row exists, survives reload", async ({ page }) => {
  await signUp(page, userA);
  await page.getByTestId("note-input").fill(noteBody);
  await page.getByTestId("note-submit").click();
  await expect(page.getByTestId("note-item").filter({ hasText: noteBody })).toBeVisible();

  const rows = await ro((c) =>
    c.query(
      `select n.body from note n join "user" u on u.id = n.owner_id where u.email = $1`,
      [userA.email],
    ),
  );
  expect(rows.rows.map((r) => r.body)).toContain(noteBody);

  await page.reload();
  await expect(page.getByTestId("note-item").filter({ hasText: noteBody })).toBeVisible();
});

test("negative: another user cannot see it, in the UI or over HTTP", async ({ browser }) => {
  const ctx = await browser.newContext();
  const page = await ctx.newPage();
  await signUp(page, userB);
  await expect(page.getByTestId("notes-empty")).toBeVisible();
  const api = await page.request.get("/api/notes");
  expect(api.status()).toBe(200);
  expect(JSON.stringify(await api.json())).not.toContain(noteBody);
  await ctx.close();
});

test("negative: unauthenticated reads and writes are rejected", async ({ request, page }) => {
  expect((await request.post("/api/notes", { data: { body: "anon" } })).status()).toBe(401);
  expect((await request.get("/api/notes")).status()).toBe(401);
  await page.goto("/notes");
  await expect(page).toHaveURL(/\/sign-in$/);
});

test("read-only role cannot write", async () => {
  await expect(ro((c) => c.query(`insert into note (owner_id, body) values ('x', 'y')`))).rejects.toThrow(
    /permission denied/,
  );
});

test("whitespace-only input is handled without a server error (found by the explorer)", async ({ page }) => {
  await signUp(page, { email: `c-${run}@example.test`, password: "password-c-123" });
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.getByTestId("note-input").fill("   ");
  // Wait for the server's answer before asserting that nothing went wrong; an absence check made
  // right after the click passes before the response arrives.
  const posted = page.waitForResponse((r) => r.request().method() === "POST");
  await page.getByTestId("note-submit").click();
  expect((await posted).status()).toBeLessThan(500);
  await expect(page.getByTestId("notes-empty")).toBeVisible();
  await expect(page.getByText("This page couldn")).toHaveCount(0);
  expect(errors).toEqual([]);
});
