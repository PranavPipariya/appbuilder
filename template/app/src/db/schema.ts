import { pgTable, text, timestamp, uuid } from "drizzle-orm/pg-core";
import { user } from "./auth-schema";

export * from "./auth-schema";

// TEMPLATE EXAMPLE — scaffolding only. Remove or replace unless the ledger asks for notes.
// Pattern to keep: every user-owned row has an owner_id, and every query filters on it.
export const note = pgTable("note", {
  id: uuid("id").primaryKey().defaultRandom(),
  ownerId: text("owner_id")
    .notNull()
    .references(() => user.id, { onDelete: "cascade" }),
  body: text("body").notNull(),
  createdAt: timestamp("created_at").notNull().defaultNow(),
});
