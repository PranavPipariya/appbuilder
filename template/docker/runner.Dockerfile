# Verifier runner: Playwright browsers + the test runner + a Postgres client.
# Nothing is mounted; the harness copies checks in per run and results out afterwards.
FROM mcr.microsoft.com/playwright:v1.65.2-noble
WORKDIR /runner
RUN npm init -y >/dev/null && npm install --no-audit --no-fund @playwright/test@1.65.2 pg@8.23.1 @types/pg@8.23.1 typescript@5
COPY playwright.config.ts ./
CMD ["sleep", "infinity"]
