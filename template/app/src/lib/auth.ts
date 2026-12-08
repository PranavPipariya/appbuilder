import { betterAuth } from "better-auth";
import { drizzleAdapter } from "better-auth/adapters/drizzle";
import { nextCookies } from "better-auth/next-js";
import { db } from "@/db";
import * as schema from "@/db/schema";

// On Vercel the public URL comes from its system variables: the production domain for production,
// the deployment's own URL for previews. BETTER_AUTH_URL, when set (locally, Fly), always wins.
const https = (host?: string) => (host ? `https://${host}` : undefined);
const vercelURL =
  process.env.VERCEL_ENV === "production"
    ? https(process.env.VERCEL_PROJECT_PRODUCTION_URL)
    : https(process.env.VERCEL_BRANCH_URL ?? process.env.VERCEL_URL);

export const auth = betterAuth({
  // BETTER_AUTH_URL is the app's public URL. TRUSTED_ORIGINS adds other origins allowed to
  // call auth endpoints (locally: the verifier's browser at http://web:3000).
  baseURL: process.env.BETTER_AUTH_URL ?? vercelURL,
  trustedOrigins: [
    ...(process.env.TRUSTED_ORIGINS ?? "").split(",").filter(Boolean),
    ...[process.env.VERCEL_URL, process.env.VERCEL_BRANCH_URL, process.env.VERCEL_PROJECT_PRODUCTION_URL]
      .map(https)
      .filter((u): u is string => Boolean(u)),
  ],
  database: drizzleAdapter(db, { provider: "pg", schema }),
  emailAndPassword: { enabled: true, autoSignIn: true },
  // Production rate-limits sign-ups per IP (3 per 10s). The harness's clean test environment turns it
  // off (AUTH_RATE_LIMIT=off) because every check signs up fresh users from one runner IP.
  rateLimit: { enabled: process.env.AUTH_RATE_LIMIT === "off" ? false : undefined },
  plugins: [nextCookies()],
});

export type Session = typeof auth.$Infer.Session;
