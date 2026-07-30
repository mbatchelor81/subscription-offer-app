# ============================================================
# demo-ui  —  multi-stage production Dockerfile
# ============================================================
# Runtime environment variables:
#   NEXT_PUBLIC_API_URL – Backend API URL (baked at build time)
# ============================================================

# ---------- Stage 1: install dependencies ----------
FROM node:22-alpine AS deps

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts

# ---------- Stage 2: build ----------
FROM node:22-alpine AS builder

WORKDIR /app

COPY --from=deps /app/node_modules ./node_modules
COPY . .

# Build the Next.js standalone application
RUN npm run build

# ---------- Stage 3: production ----------
FROM node:22-alpine AS production

LABEL maintainer="demo-ui"

# Pick up Alpine security patches, then drop npm — the standalone server runs
# on plain node, and npm's bundled dependencies carry HIGH/CRITICAL CVEs.
RUN apk --no-cache upgrade \
    && rm -rf /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx

# Create a non-root user
RUN addgroup --gid 1001 --system appuser \
    && adduser --uid 1001 --system --ingroup appuser appuser

WORKDIR /app

# Copy only the standalone output and static assets
COPY --from=builder --chown=appuser:appuser /app/.next/standalone ./
COPY --from=builder --chown=appuser:appuser /app/.next/static ./.next/static
# Copy public assets
COPY --from=builder --chown=appuser:appuser /app/public ./public

# Switch to non-root user
USER appuser

EXPOSE 3000

ENV PORT=3000 \
    HOSTNAME="0.0.0.0" \
    NODE_ENV=production

CMD ["node", "server.js"]

# ---------- Stage 4: development ----------
FROM node:22-alpine AS dev

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .

EXPOSE 3000

CMD ["npm", "run", "dev"]
