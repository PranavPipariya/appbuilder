import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";
import { Suspense } from "react";
import { getSession, requireUserId } from "@/lib/session";
import { createNote, listNotes, NoteInput } from "@/server/notes";
import { SignOutButton } from "./sign-out-button";

// TEMPLATE EXAMPLE — scaffolding only. Remove or replace unless the ledger asks for notes.

async function addNote(formData: FormData) {
  "use server";
  const userId = await requireUserId();
  // Pattern to keep: validate with safeParse; bad input must never throw into a 500 page.
  const parsed = NoteInput.safeParse({ body: formData.get("body") });
  if (!parsed.success) return;
  await createNote(userId, parsed.data);
  revalidatePath("/notes");
}

async function Notes() {
  const session = await getSession();
  if (!session) redirect("/sign-in");
  const notes = await listNotes(session.user.id);
  return (
    <>
      <div className="flex items-center justify-between">
        <p data-testid="signed-in-as">Signed in as {session.user.email}</p>
        <SignOutButton />
      </div>
      <form action={addNote} className="flex gap-2">
        <label htmlFor="note-body" className="sr-only">
          New note
        </label>
        <input
          id="note-body"
          name="body"
          required
          data-testid="note-input"
          className="flex-1 rounded border px-3 py-2"
          placeholder="Write a note"
        />
        <button
          type="submit"
          data-testid="note-submit"
          className="rounded bg-foreground px-4 py-2 text-background"
        >
          Add note
        </button>
      </form>
      {notes.length === 0 ? (
        <p data-testid="notes-empty">No notes yet.</p>
      ) : (
        <ul data-testid="notes-list" className="space-y-2">
          {notes.map((n) => (
            <li key={n.id} data-testid="note-item" className="rounded border px-3 py-2">
              {n.body}
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

export default function NotesPage() {
  return (
    <main className="mx-auto flex w-full max-w-xl flex-col gap-4 p-8">
      <h1 className="text-2xl font-semibold">Notes</h1>
      <Suspense fallback={<p>Loading…</p>}>
        <Notes />
      </Suspense>
    </main>
  );
}
