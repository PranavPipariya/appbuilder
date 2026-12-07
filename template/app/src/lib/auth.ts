import { betterAuth } from "better-auth";
import { drizzleAdapter } from "better-auth/adapters/drizzle";
import { nextCookies } from "better-auth/next-js";
import { db } from "@/db";
import * as schema from "@/db/schema";

export const auth = betterAuth({
  // BETTER_AUTH_URL is the app's public URL. TRUSTED_ORIGINS adds other origins allowed to
  // call auth endpoints (locally: the verifier's browser at http://web:3000).
  baseURL: process.env.BETTER_AUTH_URL,
  trustedOrigins: (process.env.TRUSTED_ORIGINS ?? "").split(",").filter(Boolean),
  database: drizzleAdapter(db, { provider: "pg", schema }),
  emailAndPassword: { enabled: true, autoSignIn: true },
  plugins: [nextCookies()],
});

export type Session = typeof auth.$Infer.Session;
