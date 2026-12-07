import { NextResponse } from "next/server";
import { ZodError } from "zod";
import { getSession } from "@/lib/session";
import { createNote, listNotes } from "@/server/notes";

// TEMPLATE EXAMPLE — scaffolding only. Remove or replace unless the ledger asks for notes.
// Pattern to keep: every data operation is reachable over HTTP with the session checked
// server-side, so negative authorization checks can test it directly.

export async function GET() {
  const session = await getSession();
  if (!session) return NextResponse.json({ error: "unauthorized" }, { status: 401 });
  return NextResponse.json(await listNotes(session.user.id));
}

export async function POST(req: Request) {
  const session = await getSession();
  if (!session) return NextResponse.json({ error: "unauthorized" }, { status: 401 });
  try {
    return NextResponse.json(await createNote(session.user.id, await req.json()), { status: 201 });
  } catch (e) {
    if (e instanceof ZodError)
      return NextResponse.json({ error: "invalid", issues: e.issues }, { status: 400 });
    throw e;
  }
}
