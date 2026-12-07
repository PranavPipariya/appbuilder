import { headers } from "next/headers";
import { auth } from "./auth";

/** The current session, or null. Server-only. */
export async function getSession() {
  return auth.api.getSession({ headers: await headers() });
}

/** The current user's id; throws if signed out. Server-only. */
export async function requireUserId(): Promise<string> {
  const session = await getSession();
  if (!session) throw new UnauthorizedError();
  return session.user.id;
}

export class UnauthorizedError extends Error {
  constructor() {
    super("unauthorized");
  }
}
