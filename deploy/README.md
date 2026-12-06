# academic-mcp network deployment — step-by-step guide

This document describes how to deploy academic-mcp as a long-lived service on
a Linux server, accessible from MacBook (Claude Desktop) and phone (Claude
mobile) over Tailscale.  Follow the phases in order; getting it wrong produces
confusing failures.

---

## Architecture overview

```
MacBook (Zotero source of truth)
  └─ rsync via launchd (event-driven + 30-min fallback) ───────┐
                                                          ↓
Linux server ─────────────────────────────────────────────
  Docker network: YOUR-DOCKER-NETWORK
  ├─ llama_embed       (already running — embeddings)
  ├─ scrapling_mcp     (stealth browser sidecar — optional)
  └─ academic_mcp      (this service — port 8765)
         │
         ├─ Tailscale ──► mcp.YOUR-TAILNET.ts.net/sse  (MacBook + phone)
         └─ Reverse proxy ──► mcp.YOUR-PUBLIC-DOMAIN.tld/sse  (optional public)
```

Three containers share a Docker network.  The MCP container reads from a
bind-mounted Zotero mirror and writes only to its own cache volume.

---

## Phase 1 — Linux server preparation

```bash
# SSH into the server
ssh YOURUSER@YOURSERVER.YOUR-TAILNET.ts.net

# Create directories
mkdir -p /home/YOURUSER/zotero-mirror          # receives zotero.sqlite from Mac
mkdir -p /home/YOURUSER/ft-cache              # receives .zotero-ft-cache files from Mac
mkdir -p /home/YOURUSER/academic-mcp-config
mkdir -p /home/YOURUSER/academic-mcp-cache

# Create the config env file (see deploy/docker-run-mcp.sh for full template)
cat > /home/YOURUSER/academic-mcp-config/.env << 'EOF'
# Embedding backend
SEMANTIC_PROVIDER=openai
SEMANTIC_MODEL=qwen3-embedding-0.6b
OPENAI_BASE_URL=http://llama_embed:8080/v1
OPENAI_API_KEY=sk-embed-key-from-llama-container

# Stealth sidecar
SCRAPLING_MCP_URL=http://scrapling-mcp:8000/mcp
SCRAPLING_MCP_AUTH_TOKEN=the-shared-backend-token

# Reranker
CROSS_RERANKER_MODEL=BAAI/bge-reranker-v2-m3
CROSS_RERANKER_FETCH=50

# MCP server auth — leave empty for Tailscale-only
MCP_API_KEY=

# Zotero paths inside the container
ZOTERO_SQLITE_PATH=/zotero/zotero.sqlite
ZOTERO_LOCAL_STORAGE=/zotero/storage
ZOTERO_LOCAL_ENABLED=false

# Search API keys
UNPAYWALL_EMAIL=you@example.com
SEMANTIC_SCHOLAR_API_KEY=
OPENALEX_API_KEY=
CORE_API_KEY=
SERPER_API_KEY=
BRAVE_SEARCH_API_KEY=

# Proxy
GOST_PROXY_URL=
EOF

# Verify llama_embed is reachable
docker exec llama_embed curl -s http://localhost:8080/health || \
  echo "Check that llama_embed is running"
```

---

## Phase 2 — MacBook SSH and rsync bootstrap

```bash
# On MacBook: install Homebrew rsync and sqlite3 (macOS ships with rsync 2.6.9 — too old)
brew install rsync sqlite

# Generate an SSH key if you don't have one
ssh-keygen -t ed25519 -C "zotero-sync"

# Push the key to the server
ssh-copy-id YOURUSER@YOURSERVER.YOUR-TAILNET.ts.net

# Verify passwordless login works
ssh YOURSERVER.YOUR-TAILNET.ts.net echo ok

# Install the sync script
cp deploy/macbook/zotero-sync.sh ~/Library/Scripts/zotero-sync.sh
chmod +x ~/Library/Scripts/zotero-sync.sh

# Copy the plist template and fill in your values:
#   YOURUSER          → your macOS username and server username
#   TAILSCALE_HOSTNAME → Tailscale MagicDNS name of the server
#   com.YOURNAME      → your own bundle prefix (not com.example)
# Then install and load:
cp deploy/macbook/com.example.zotero-sync.plist \
   ~/Library/LaunchAgents/com.YOURNAME.zotero-sync.plist
# (edit the copy — do NOT commit the filled-in version)
launchctl load ~/Library/LaunchAgents/com.YOURNAME.zotero-sync.plist

# Run an immediate first sync (backup will fail safely if Zotero holds an exclusive lock)
# This can take 15–60 min depending on library size — run in a terminal
REMOTE_HOST=YOURSERVER.YOUR-TAILNET.ts.net \
REMOTE_USER=YOURUSER \
REMOTE_DIR=/home/YOURUSER/zotero-mirror \
REMOTE_FT=/home/YOURUSER/ft-cache \
~/Library/Scripts/zotero-sync.sh

# Verify from the server
ssh YOURUSER@YOURSERVER.YOUR-TAILNET.ts.net \
  "ls -la /home/YOURUSER/zotero-mirror/zotero.sqlite && \
   find /home/YOURUSER/ft-cache -name .zotero-ft-cache | wc -l"

# Check the launchd agent is scheduled
launchctl list | grep zotero-sync
```

### What the sync script does

The script performs three jobs on each run:

1. **SQLite snapshot** — uses `sqlite3 .backup` (safe while Zotero is open, uses
   read locks only). If the backup API fails the script exits non-zero and ships
   nothing — it never falls back to `cp`, which would capture an inconsistent
   mid-transaction state.
2. **Ship the snapshot** as `zotero.sqlite.new` then atomically `mv` it into
   place server-side, so the container never reads a half-written file.
3. **Ship `.zotero-ft-cache` files** — rsyncs only the plain-text extracts
   that Zotero's full-text indexer generates in `~/Zotero/storage/<key>/`.
   No PDFs or other attachments are transferred. These files feed the MCP
   server's semantic index, enabling chunk-level full-text search instead of
   abstract-only.

### SQLite lock note

SQLite `.backup` respects file locking. It can run alongside ordinary writes,
but cannot bypass an exclusive lock. Locking varies with the Zotero version
and database journal mode. On failure, the script exits 3 and leaves the
previous good copy in place. Never copy the live database without its WAL.

The server mirror still serves a purpose even when concurrent reads work: it
keeps searches available while the Mac is asleep or offline. The local API
also avoids direct database reads while Zotero runs, but is local to the Mac.
Zotero 9 local reads work without a key; local writes in Zotero 10+ use a
separate authorization protocol. For this remote deployment, use a Zotero
Web API key with library **write** and **file** permissions.

---

## Phase 3 — Build the Docker image

On the Linux server (must be ARM64 — do NOT build on x86 Mac):

```bash
# Clone or pull the repo on the server
git clone https://github.com/you/academic-mcp /opt/academic-mcp
# or: cd /opt/academic-mcp && git pull

cd /opt/academic-mcp
docker build -f docker/Dockerfile -t academic-mcp:latest .
# Takes ~3–5 min; image ~800 MB–1.2 GB
```

---

## Phase 4 — Start the MCP container

The container requires three host bind mounts:

| Host path | Container path | Notes |
|---|---|---|
| `/home/YOURUSER/zotero-mirror` | `/zotero` | SQLite mirror; read-only |
| `/home/YOURUSER/ft-cache` | `/zotero/storage` | ft-cache extracts; read-only |
| `/home/YOURUSER/academic-mcp-cache` | `/var/cache/academic-mcp` | Chroma index + PDF cache; writable |

The ft-cache bind (`/zotero/storage`) is what `ZOTERO_LOCAL_STORAGE` points to
inside the container.  It must be populated by the Mac-side sync (Phase 2)
before a semantic index rebuild will include full-text chunks.

```bash
# Edit deploy/docker-run-mcp.sh: set ZOTERO_MIRROR, FT_CACHE_DIR, CONFIG_DIR,
# CACHE_DIR to your actual paths, then:
bash deploy/docker-run-mcp.sh

# Check it started
docker logs academic_mcp --tail 30
# Should show uvicorn startup lines

# Verify healthcheck
docker exec academic_mcp curl -s http://127.0.0.1:8765/healthz
# → ok

# After ~30s Docker's HEALTHCHECK should flip to healthy
docker inspect academic_mcp --format '{{.State.Health.Status}}'
# → healthy
```

---

## Phase 5 — Scrapling sidecar (optional)

The MCP server works without the sidecar.  OA fetches (Unpaywall, CORE,
Semantic Scholar, Zotero-local) continue to function.  Only anti-bot
stealth fetches require Scrapling.

```bash
# Build the pinned ARM64/AMD64 sidecar from this checkout
docker build -t local/scrapling-mcp:managed-0.5.1 deploy/scrapling

# Start the sidecar
SCRAPLING_ENV_FILE=/path/to/private/scrapling.env bash deploy/docker-run-scrapling.sh

# Verify reachability from the MCP container
docker exec academic_mcp curl -s http://scrapling-mcp:8000/healthz || \
  echo "Check sidecar — endpoint may differ"
```

For lifecycle, health recovery and connector compatibility, see
`deploy/scrapling/README.md`. Keep the public OAuth connector URL unchanged;
the backend token is configured on Academic and on the gateway's upstream leg.

---

## Phase 6 — Reverse proxy

See `deploy/reverse-proxy.md` for the full routing configuration.

Summary:
- Route `mcp.YOUR-TAILNET.ts.net` → `http://academic_mcp:8765` (Tailscale, no auth)
- Route `mcp.YOUR-PUBLIC-DOMAIN.tld` → `http://academic_mcp:8765` (public, API key required)

---

## Phase 7 — Client configuration

### Claude Desktop (macOS)

Edit `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "academic": {
      "url": "https://mcp.YOUR-TAILNET.ts.net/sse",
      "transport": "sse"
    }
  }
}
```

For public access with API key:

```json
{
  "mcpServers": {
    "academic": {
      "url": "https://mcp.YOUR-PUBLIC-DOMAIN.tld/sse",
      "transport": "sse",
      "headers": {
        "Authorization": "Bearer sk-the-public-mcp-key"
      }
    }
  }
}
```

Remove the old `stdio`-based entry entirely. Claude Desktop will no longer
spawn local `uv run python -m academic_mcp` subprocesses.

### Claude mobile

Settings → MCP Connectors → Add remote server. Paste the URL. If using public
access, enter the Bearer token. Tailscale must be connected for the Tailscale
URL to resolve.

---

## Phase 8 — Initial semantic index sync

After the first Zotero sync and container start, rebuild the semantic index
against the mirrored data.

From Claude Desktop (after reconfiguring per Phase 7):
```
semantic_index_rebuild()
```

Use the MCP tool rather than starting another Python process against the
embedded Chroma directory. The running server owns that directory and rejects
another process to protect its HNSW index. The default tool call is incremental
and resumable; it does not wipe existing vectors.

Duration is roughly equivalent to the initial MacBook build, modulated by
the server's CPU.  Monitor progress:

```bash
docker exec academic_mcp watch -n 5 \
  'cat /var/cache/academic-mcp/chroma/status.json | python3 -m json.tool'
```

---

## Verification checklist

- [ ] `docker ps` shows `academic_mcp`, `scrapling_mcp`, `llama_embed` all healthy
- [ ] `docker exec academic_mcp curl -s http://127.0.0.1:8765/healthz` prints `ok`
- [ ] `curl -sH "Authorization: Bearer $MCP_API_KEY" https://mcp.YOUR-PUBLIC/sse` returns SSE stream (or 401 without header when auth is on)
- [ ] Claude Desktop on MacBook can run `list_zotero_libraries` and get a real response
- [ ] Claude Desktop can run `semantic_index_status` and see the expected provider/model/count
- [ ] launchd sync ran at least once: `.last-sync` timestamp in zotero-mirror is recent
- [ ] ft-cache files landed: `find /home/YOURUSER/ft-cache -name .zotero-ft-cache | wc -l` > 0
- [ ] `docker exec academic_mcp ls /zotero/storage/ | head` shows `<item_key>` directories
- [ ] `semantic_index_rebuild()` completes successfully
- [ ] Chroma index lives on the host: `du -sh /home/YOURUSER/academic-mcp-cache/chroma` is non-trivial
- [ ] `ps aux | grep academic_mcp` on MacBook shows **zero** local MCP processes

---

## Zotero mirror modes

### Recommended — built from the Zotero Web API (no desktop push)

The server builds and maintains its own copy of every library it can read
(personal and groups) from the Zotero Web API, in the same SQLite layout and
`storage/<key>/.zotero-ft-cache` files the rest of the server reads. Nothing
runs on a Mac, and Zotero desktop's exclusive database lock is irrelevant.

- Every 5 minutes it fetches what changed since the last synced library
  version (items, collections, deletions, extracted full text).
- Once a day per library it reconciles every key and version against the
  API and repairs any difference.
- `refresh_zotero_index` runs a sync; with `force_rebuild=true` it reconciles.
  `semantic_index_status` shows per-library versions, counts and errors.

Changes appear once Zotero desktop has synced them, normally within minutes.
Full text requires "Sync full-text content" in Zotero's sync settings.

Container settings:
```
-v /home/YOURUSER/docker-binds/academic-mcp/zotero-api:/zotero
-e ZOTERO_API_MIRROR=true
-e ZOTERO_SQLITE_PATH=/zotero/zotero.sqlite
-e ZOTERO_LOCAL_STORAGE=/zotero/storage
# Optional, first build only: start from a desktop snapshot so only later
# changes are downloaded and the search indexes need no re-embedding.
-v /path/to/old/zotero-mirror:/zotero-seed:ro
-e ZOTERO_API_MIRROR_SEED=/zotero-seed/zotero.sqlite
```
Without a seed, the first build downloads every item and full text (an hour
or so for a large library). Mode A below is the older desktop-push setup.

### Mode A — ft-cache only (desktop push; superseded)

The sync script ships `zotero.sqlite` (via SQLite `.backup`) and just the
`.zotero-ft-cache` plain-text extracts from `~/Zotero/storage/`. PDFs are not
transferred. The ft-cache files are mounted into the container at
`/zotero/storage` (separate bind from the sqlite mirror). This is the
default and recommended mode.

### Mode B — Nextcloud WebDAV for attachments

Attachments sync through Nextcloud on the server; only `zotero.sqlite`
needs rsync.

1. Zotero → Settings → Sync → File Syncing → select **WebDAV**
2. URL: `https://nextcloud.YOURDOMAIN/remote.php/dav/files/YOURUSER/Zotero/`
3. Username / app-password from Nextcloud
4. Click **Verify Server**

In the plist, add `SYNC_MODE=B` to `EnvironmentVariables` to skip `storage/`.

In `/config/.env` on the server, set:
```
ZOTERO_WEBDAV_LOCAL_PATH=/nextcloud/data/YOURUSER/files/Zotero
```

And add the corresponding bind-mount in `docker-run-mcp.sh`:
```
-v /home/YOURUSER/nextcloud-data/YOURUSER/files/Zotero:/nextcloud/data/YOURUSER/files/Zotero:ro
```

### Mode C — SSHFS direct mount (don't use this)

Mounting the MacBook's `~/Zotero/` over SSHFS directly into the container
fails whenever the MacBook is asleep or off-network.  That is exactly the
condition this whole setup is designed to handle.  Don't use SSHFS.

---

## Updating the image

```bash
# On the Linux server
cd /opt/academic-mcp
git pull
docker build -f docker/Dockerfile -t academic-mcp:latest .
docker stop academic_mcp && docker rm academic_mcp
bash deploy/docker-run-mcp.sh
```

The Chroma index and PDF cache survive updates (they are on the persistent
cache volume at `/var/cache/academic-mcp`). No index rebuild is required
unless the embedding model or provider changed.

> **Note:** The Chroma index is written to `SEMANTIC_CACHE_DIR`, which the
> Dockerfile sets to `/var/cache/academic-mcp/chroma`. Ensure that path is
> on the persistent volume bind (not the container overlay layer) or the
> index will be lost on every container recreate.


## Download and import reliability

With `GOST_PROXY_URL` configured, `INSTITUTIONAL_PROXY_AUTO=true` enables
institutional fallback without requiring every client to request it explicitly.
Direct PDF downloads run first. Browser calls receive the same route decision.
Set `INSTITUTIONAL_PROXY_AUTO=false` to require explicit `use_proxy=true`.
Institutional IP access still depends on the university's subscriptions; it
does not supply publisher login cookies or guarantee every PDF is accessible.

`AUTO_IMPORT_TO_ZOTERO=true` imports downloaded DOI-bearing PDFs through the
Zotero Web API when credentials are configured. The key must have library
write permission and file access. Personal libraries with `ZOTERO_WEBDAV_URL`
configured publish PDFs to that WebDAV directory as `<KEY>.zip` and `<KEY>.prop`,
then publish matching file metadata to Zotero. The URL must include the final
`zotero/` directory, as it does for existing WebDAV reads. Without WebDAV,
uploads use Zotero File Storage and its quota. Group libraries always use
Zotero File Storage. A failed WebDAV upload never silently falls back to
Zotero File Storage, which the desktop would not check. Incomplete attachment
records are reused, and actual WebDAV presence is checked before skipping a PDF.

The persistent queue retains failed jobs and protects their PDF bytes in
`PDF_CACHE_DIR/pending_imports/`, outside normal cache eviction. Retries slow
to hourly rather than deleting jobs after eight failures. Denied credentials
are checked every five minutes, so granting writes on the existing key can
recover without restarting. Replacing a key in the environment needs a restart.
`zotero_import_status` lists pending DOIs, attempts, next retry and last error
across restarts. Cached PDF reads can enqueue a missed import again.

DOI-bearing HTML retrievals save citation metadata even when no PDF is
available. A later PDF download attaches to the same item. URL-only documents
without DOIs currently do not auto-import. For a PDF upload failure,
inspect `zotero_import_status`; receiving article text is not proof of a save.

## Zotero freshness, WAL, and indexing

The SQLite snapshot is now an optional baseline and source of historical
`.zotero-ft-cache` text. When Web API credentials are configured, a separate
server catalog follows incremental metadata updates and permanent deletions
for the personal library and all accessible groups. This catalog never writes
the private Zotero database schema. It records a library version only after
all changed-item pages and deletion records agree on that version. Failed
source reads retain existing indexes rather than pruning against an empty list.

`SEMANTIC_SYNC_INTERVAL_SECONDS=300` checks the library every five minutes,
and the nightly check also runs a genuine incremental sync. DOI retrieval
refreshes missing records sooner, without waiting for the Mac snapshot.
Zotero data sync must first send the record/attachment metadata to zotero.org;
WebDAV file sync must send the PDF separately. A file on WebDAV alone does
not tell the server which paper or DOI it belongs to.

For newly changed Zotero records, bounded background workers download and
extract their PDFs from the configured file backend. Personal libraries use
WebDAV when configured; groups use their own Zotero File Storage endpoint.
`ZOTERO_FULLTEXT_SYNC_LIMIT=20` bounds work per pass. Metadata can be indexed
while a file is still syncing; full text is picked up once available. The
Mac does not need to remain online after its metadata and PDF have synced.

WAL permits ordinary readers alongside writers **on the source Mac**. Keep
using SQLite's online backup API so committed WAL contents are included; do
not rsync just the live main file. The updated launch-agent template watches
`zotero.sqlite`, `zotero.sqlite-wal`, and the older journal file. Only the
backup is normalised to journal mode DELETE and validated before publication.
The original Zotero database is never checkpointed or reconfigured by this
script. Published snapshots are opened read-only and immutable on the server and
atomically replaced, avoiding redundant shadow copies and WAL sidecars.

Semantic indexing now maintains `index-state.sqlite` beside Chroma. On its
first run it streams hashes of the existing chunks into this progress ledger.
This adoption can take several minutes for a large library, but does not
re-embed unchanged text. Later passes skip unchanged sources; changed file
signatures are checked independently of Zotero's `dateModified`. Changed text
is embedded, unchanged text retains its vector, and metadata is updated as
needed. Items become complete only after every chunk is persisted. Interrupted
items resume their missing chunks, and previous searchable vectors remain
until replacement embeddings succeed. Trashed items and attachments are
excluded. Invalid/missing embedding vectors fail visibly and remain retryable.

`semantic_index_status` reports adoption/indexing phase, reused/upserted chunks,
pending work, source errors, live metadata-catalog freshness, and PDF-sync work.
The optional Mac mirror's separate age remains visible so a stale snapshot
cannot be mistaken for a fresh local copy.

`batch_sections` now returns available sections within
`BATCH_FETCH_WAIT_SECONDS` (default 20, maximum 25 seconds), with per-DOI
pending/error messages. Pending jobs continue and repeated calls coalesce.
`ARTICLE_FETCH_TIMEOUT_SECONDS=300` limits an individual active fetch. PDF
extraction uses two processes because PyMuPDF is not thread safe; it no longer
blocks MCP's event loop. Publisher metadata requests also run concurrently.


The embedded Chroma client has a lifetime ownership lock as well as a writer
lock. All vector reads/writes must run through the owning MCP server, including
manual repairs. Separate CLI processes must not open the same Chroma directory.
Use `semantic_index_rebuild()` through MCP to request an incremental repair,
and read `status.json` directly for shell monitoring. The initial adoption
ledger is a one-time operation; Chroma and the ledger are retained together.

Embedding requests retry overload/rate-limit responses with exponential
backoff and honor `Retry-After`. A failure leaves incomplete items resumable.
For a constrained cloud backend, reduce `BULK_OPENAI_EMBED_CONCURRENCY` and
`BULK_OPENAI_EMBED_BATCH`; do not change the model as an overload workaround,
since its vectors must remain compatible with the existing collection.

`PDF_PARSE_TIMEOUT_SECONDS=120` is a hard per-parser deadline. A timed-out or
cancelled parse terminates its worker process and releases its slot, so one
pathological document cannot leave the PDF worker pool permanently occupied.
