import "server-only";
import { desc, eq } from "drizzle-orm";
import { z } from "zod";
import { db } from "@/db";
import { note } from "@/db/schema";

// TEMPLATE EXAMPLE — scaffolding only. Remove or replace unless the ledger asks for notes.
// Pattern to keep: data functions take the owner id from the session (never from input)
// and every read and write is scoped to it.

export const NoteInput = z.object({ body: z.string().trim().min(1).max(2000) });

export async function listNotes(ownerId: string) {
  return db.select().from(note).where(eq(note.ownerId, ownerId)).orderBy(desc(note.createdAt));
}

export async function createNote(ownerId: string, input: unknown) {
  const { body } = NoteInput.parse(input);
  const [row] = await db.insert(note).values({ ownerId, body }).returning();
  return row;
}
