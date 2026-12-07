import Link from "next/link";

// TEMPLATE PLACEHOLDER — replaced by the app the ledger describes.
export default function Home() {
  return (
    <main className="mx-auto flex w-full max-w-xl flex-col gap-4 p-8">
      <h1 className="text-2xl font-semibold" data-testid="home-title">
        Template app
      </h1>
      <nav className="flex gap-4">
        <Link href="/sign-up" data-testid="nav-sign-up">
          Create an account
        </Link>
        <Link href="/sign-in" data-testid="nav-sign-in">
          Sign in
        </Link>
        <Link href="/notes" data-testid="nav-notes">
          Notes
        </Link>
      </nav>
    </main>
  );
}
