"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { authClient } from "@/lib/auth-client";

export function AuthForm({ mode }: { mode: "sign-in" | "sign-up" }) {
  const router = useRouter();
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function onSubmit(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    setPending(true);
    setError(null);
    const f = new FormData(e.currentTarget);
    const email = String(f.get("email"));
    const password = String(f.get("password"));
    const res =
      mode === "sign-up"
        ? await authClient.signUp.email({ email, password, name: String(f.get("name") || email) })
        : await authClient.signIn.email({ email, password });
    setPending(false);
    if (res.error) {
      setError(res.error.message ?? "Something went wrong");
      return;
    }
    router.push("/notes");
    router.refresh();
  }

  const title = mode === "sign-up" ? "Create an account" : "Sign in";
  return (
    <main className="mx-auto flex w-full max-w-sm flex-col gap-4 p-8">
      <h1 className="text-2xl font-semibold">{title}</h1>
      <form method="post" onSubmit={onSubmit} className="flex flex-col gap-3" data-testid={`${mode}-form`}>
        {mode === "sign-up" && (
          <label className="flex flex-col gap-1">
            Name
            <input name="name" data-testid="name-input" className="rounded border px-3 py-2" />
          </label>
        )}
        <label className="flex flex-col gap-1">
          Email
          <input
            name="email"
            type="email"
            required
            data-testid="email-input"
            className="rounded border px-3 py-2"
          />
        </label>
        <label className="flex flex-col gap-1">
          Password
          <input
            name="password"
            type="password"
            required
            minLength={8}
            data-testid="password-input"
            className="rounded border px-3 py-2"
          />
        </label>
        {error && (
          <p role="alert" data-testid="auth-error" className="text-red-600">
            {error}
          </p>
        )}
        <button
          type="submit"
          disabled={pending}
          data-testid={`${mode}-submit`}
          className="rounded bg-foreground px-4 py-2 text-background disabled:opacity-50"
        >
          {title}
        </button>
      </form>
      {mode === "sign-up" ? (
        <Link href="/sign-in">Already have an account? Sign in</Link>
      ) : (
        <Link href="/sign-up">New here? Create an account</Link>
      )}
    </main>
  );
}
