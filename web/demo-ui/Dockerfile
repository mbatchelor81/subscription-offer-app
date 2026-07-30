# ============================================================
# demo-ui  —  multi-stage production Dockerfile
# ============================================================
# Build arguments:
#   NEXT_PUBLIC_API_URL – Backend API origin, inlined into the browser bundle by
#                         Next.js. Defaults to empty so the UI issues same-origin
#                         relative requests (e.g. /api/v1/offer) that an ingress
#                         routes to the backend. Only set it when the API is
#                         served from a different origin, e.g.
#                         `docker build --build-arg NEXT_PUBLIC_API_URL=https://api.example.com`
# ============================================================

# ---------- Stage 1: install dependencies ----------
FROM node:20-alpine AS deps

WORKDIR /app

COPY package.json package-lock.json* ./
RUN npm ci --ignore-scripts || npm install --ignore-scripts

# ---------- Stage 2: build ----------
FROM node:20-alpine AS builder

WORKDIR /app

COPY --from=deps /app/node_modules ./node_modules
COPY . .

ARG NEXT_PUBLIC_API_URL=""
ENV NEXT_PUBLIC_API_URL=${NEXT_PUBLIC_API_URL}

# Build the Next.js standalone application
RUN npm run build

# ---------- Stage 3: production ----------
FROM node:20-alpine AS production

LABEL maintainer="demo-ui"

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
FROM node:20-alpine AS dev

WORKDIR /app

COPY package.json package-lock.json* ./
RUN npm ci || npm install

COPY . .

EXPOSE 3000

CMD ["npm", "run", "dev"]
