## Kit: third-party APIs

- Keys come from planning (the user pastes them, they're stored in the project's private secrets) and are never invented, hardcoded, or logged.
- Call providers only from the server (route handlers, server actions, steps), never from the browser.
- Use the provider's sandbox or test mode when it has one; the checks run against it.
- If there's no key, the ledger entry is deferred: build an honest, visible stub ("Weather: connect an API key to enable") and no fake data.
- Wrap provider calls with a timeout and a clear user-facing error; never let a provider failure 500 the page.

Verification recipe: with a sandbox key, exercise the feature end to end and assert the server made the call (the response is reflected in the UI or database). Without a key, assert the stub is visible and labelled, and that no request goes to the provider.
