FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# libatomic1 : requis par le node du pilote Playwright >= 1.66, absent de l'image slim.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY linkedin_mcp ./linkedin_mcp

RUN uv sync --frozen --no-dev
# Le pilote doit démarrer dans CETTE image : le build échoue plutôt que la production
# (2026-12-23, libatomic1 manquante : aucun outil navigateur ne marchait).
RUN .venv/bin/python -m playwright --version

# Pas de `playwright install chromium` : connexion CDP au Chromium partagé du
# homelab (LINKEDIN_CDP_URL) — aucun navigateur local dans ce pod (ADR-017 de
# linkedin_scraper, docs/plan/deploy-k3s-argocd.md étape 2).

RUN useradd -u 1000 -m mcp && chown -R mcp:mcp /app
USER mcp

ENV MCP_TRANSPORT=streamable-http UV_NO_SYNC=1 UV_CACHE_DIR=/tmp/uv-cache
EXPOSE 8000

CMD ["uv", "run", "linkedin-mcp"]
