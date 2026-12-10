# ── Frontend builder ─────────────────────────────────────────────────────────
FROM node:20-alpine AS frontend-builder
WORKDIR /frontend
COPY src/academic_mcp/webapp/package.json ./
COPY src/academic_mcp/webapp/package-lock.json ./
RUN npm ci
COPY src/academic_mcp/webapp/ ./
RUN npm run build
# outDir is '../webapp_dist' (vite.config.ts), so output lands at /webapp_dist

# ── Research report view (MCP App): one self-contained HTML file ─────────────
FROM node:22-alpine AS ledger-view-builder
WORKDIR /ledger_view
COPY src/academic_mcp/ledger_view/package.json src/academic_mcp/ledger_view/package-lock.json src/academic_mcp/ledger_view/.npmrc ./
RUN npm ci
COPY src/academic_mcp/ledger_view/ ./
RUN npm test && npm run build
# outDir is '../ledger_view_dist', so output lands at /ledger_view_dist

# Pin the OAuth gateway instead of downloading an architecture-specific binary
# in the build.  This stage works for both amd64 and arm64 builds.
FROM ghcr.io/sigbit/mcp-auth-proxy:2.9.1 AS oauth-gateway

# ── Runtime image ─────────────────────────────────────────────────────────────
# ARM64-native image for the academic-mcp server.
# No browser binaries: Scrapling runs as a separate sidecar container
# and is reached over HTTP via SCRAPLING_MCP_URL.
FROM python:3.12-slim-bookworm

COPY --from=oauth-gateway /usr/local/bin/mcp-auth-proxy /usr/local/bin/mcp-auth-proxy

# System deps:
#   - curl, ca-certificates: runtime HTTPS to llama-server, scrapling, etc.
#   - libmagic1: some pdf/text tooling uses libmagic via python-magic
#   - build-essential only during install; stripped after
#   - tini: proper PID 1 for clean shutdown on docker stop
ENV DEBIAN_FRONTEND=noninteractive
#   - tesseract-ocr (+ language data): OCR for scanned PDFs with no text
#     layer, run through PyMuPDF (OCR_LANGUAGES selects, default eng)
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates libmagic1 sqlite3 tini \
        tesseract-ocr tesseract-ocr-eng tesseract-ocr-deu tesseract-ocr-fra \
    && rm -rf /var/lib/apt/lists/*
ENV TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata

# uv (repo-standard package manager)
RUN curl -LsSf https://astral.sh/uv/install.sh | sh \
    && mv /root/.local/bin/uv /usr/local/bin/uv

WORKDIR /app

# Bring in lockfile + project metadata first to maximise layer cache.
COPY pyproject.toml uv.lock README.md ./

# Install deps into /app/.venv.
#
# Extras:
#   semantic        — chromadb + einops (needed for the index)
#   semantic-openai — openai client (used to talk to a local llama-server
#                     for embeddings via SEMANTIC_PROVIDER=openai)
#   fastembed       — lightweight ONNX bi-encoder for the search_papers
#                     reranker (~150 MB total). Activated by setting
#                     RERANKER_PRIMARY=fastembed (or as fallback). Skipped
#                     by the cross-encoder reranker (semantic_search_zotero).
#   documents       — markitdown with PDF/Word/PowerPoint/Excel converters,
#                     used by fetch_document for non-PDF office files.
#
# NOT installed (kept out to keep the image small):
#   local-models    — sentence-transformers + torch (~4 GB). Without it,
#                     the local cross-encoder, the search_papers bi-encoder
#                     reranker, and SEMANTIC_PROVIDER=local all gracefully
#                     degrade. Use a hosted reranker (RERANKER_PRIMARY=openrouter)
#                     and a hosted embedder instead.
#   stealth         — scrapling browser deps; the scrapling-mcp sidecar
#                     handles browser work.
RUN uv sync --frozen --no-install-project --extra semantic --extra semantic-openai --extra fastembed --extra documents

# Copy source and install the project itself.
COPY src/ ./src/
COPY --from=frontend-builder /webapp_dist/ ./src/academic_mcp/webapp_dist/
COPY --from=ledger-view-builder /ledger_view_dist/ ./src/academic_mcp/ledger_view_dist/
RUN uv sync --frozen --extra semantic --extra semantic-openai --extra fastembed --extra documents

# Runtime env defaults.  Every one of these is overridable at `docker run` time.
ENV PYTHONUNBUFFERED=1 \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8765 \
    PDF_CACHE_DIR=/var/cache/academic-mcp/pdfs \
    SEMANTIC_CACHE_DIR=/var/cache/academic-mcp/chroma \
    ZOTERO_SQLITE_PATH=/zotero/zotero.sqlite \
    ZOTERO_LOCAL_STORAGE=/zotero/storage \
    ZOTERO_LOCAL_ENABLED=false \
    HF_HOME=/var/cache/academic-mcp/hf \
    SENTENCE_TRANSFORMERS_HOME=/var/cache/academic-mcp/hf/sentence-transformers \
    RERANKER_PRIMARY=openrouter \
    RERANKER_FALLBACK=none \
    OAUTH_DATA_PATH=/var/cache/academic-mcp/oauth

# Cache and data directories.  All writable volumes.
RUN mkdir -p /var/cache/academic-mcp/pdfs \
             /var/cache/academic-mcp/chroma \
             /var/cache/academic-mcp/articles \
             /var/cache/academic-mcp/oauth \
             /var/cache/academic-mcp/hf \
             /config \
             /zotero

EXPOSE 8765

COPY docker/entrypoint.sh /entrypoint.sh
COPY docker/healthcheck.py /healthcheck.py
RUN chmod +x /entrypoint.sh

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python /healthcheck.py || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
