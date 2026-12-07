# Golden template app image: Node LTS + pinned pnpm + the template's dependencies preinstalled.
# Projects bind-mount their own app/ over /app; node_modules lives in a named volume that
# Docker seeds from this image on first use, so installs are fast and stay off the host.
FROM node:26-bookworm-slim
RUN npm install -g pnpm@12.26.0 && apt-get update && apt-get install -y --no-install-recommends procps && rm -rf /var/lib/apt/lists/*
ENV NEXT_TELEMETRY_DISABLED=1 CI=true
WORKDIR /app
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
EXPOSE 3000
CMD ["sh", "-c", "pnpm db:migrate && pnpm dev"]
