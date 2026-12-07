# Production image for the generated app (used by the Fly adapter; Vercel builds from source).
# Built locally from the verified commit, smoke-tested locally, then pushed as-is: the image that
# ships is the image that was checked (brief §7.3 parity).
FROM node:26-bookworm-slim AS deps
RUN npm install -g pnpm@12.26.0
WORKDIR /app
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN CI=true pnpm install --frozen-lockfile

FROM deps AS build
COPY . .
ENV NEXT_TELEMETRY_DISABLED=1
RUN pnpm build

FROM node:26-bookworm-slim AS runtime
RUN npm install -g pnpm@12.26.0
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 PORT=3000
COPY --from=build /app ./
EXPOSE 3000
# Migrations run as Fly's release_command (once per deploy), not at every boot.
CMD ["pnpm", "start", "-p", "3000", "-H", "0.0.0.0"]
