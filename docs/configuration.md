[<- Back to README](../README.md)

# Configuration Reference

This document provides the full configuration reference for OrionBelt® Analytics, covering all environment variables, transport modes, and per-database troubleshooting guidance.

## Environment Variables

OrionBelt Analytics is configured via a `.env` file in the project root. Copy the template to get started:

```bash
cp .env.template .env
```

Database credentials live only in the server's environment; `connect_database` never takes them as parameters.

### Working schema

Every connection has a working schema: the one tables are qualified with (`schema.table`) and the one `discover_schema()` analyzes when called without a schema. `connect_database` names it in its response, so the model can qualify tables from the start.

| Database | Configured by | Otherwise |
|---|---|---|
| PostgreSQL | `POSTGRES_SCHEMA` | the connection's `current_schema()`, usually `public` |
| Snowflake | `SNOWFLAKE_SCHEMA` | `PUBLIC` |
| Databricks | `DATABRICKS_SCHEMA` | `default` |
| BigQuery | `BIGQUERY_DATASET` | none |
| MySQL, ClickHouse | `MYSQL_DATABASE`, `CLICKHOUSE_DATABASE` | |
| DuckDB | -- | `current_schema()`, usually `main` |

Named databases take the same variables with their prefix, e.g. `DB_SALES_POSTGRES_SCHEMA`. For PostgreSQL the setting names the working schema without changing the connection's `search_path`, so an unqualified query behaves as before.

### Named Databases

A server can hold several databases, each under a name people use. A user can then say "analyse my finance-2025 database": the model calls `list_databases` to see the configured names with their descriptions, and `connect_database(database="finance-2025")`.

```bash
OBA_DATABASES=finance-2025,sales

DB_FINANCE_2025_TYPE=databricks
DB_FINANCE_2025_DESCRIPTION=Finance actuals 2025: GL, cost centres, budgets
DB_FINANCE_2025_DATABRICKS_CATALOG=finance
DB_FINANCE_2025_DATABRICKS_SCHEMA=gold

DB_SALES_TYPE=databricks
DB_SALES_DESCRIPTION=Orders, customers and returns
DB_SALES_DATABRICKS_CATALOG=sales
DB_SALES_DATABRICKS_SCHEMA=gold

# Shared by both connections
DATABRICKS_SERVER_HOSTNAME=adb-1234567890.12.azuredatabricks.net
DATABRICKS_HTTP_PATH=/sql/1.0/warehouses/abc123
DATABRICKS_ACCESS_TOKEN=dapi...
```

| Variable | Meaning |
|----------|---------|
| `OBA_DATABASES` | Comma-separated names, in the order `list_databases` shows them |
| `DB_<NAME>_TYPE` | Required: `postgresql`, `mysql`, `snowflake`, `clickhouse`, `dremio`, `bigquery`, `duckdb` or `databricks` |
| `DB_<NAME>_DESCRIPTION` | What it holds, in the users' words; the model matches requests against it |
| `DB_<NAME>_<VARIABLE>` | Any of the type's variables below, e.g. `DB_SALES_DATABRICKS_SCHEMA` |

- `<NAME>` is the name in upper case with every run of other characters an underscore: `finance-2025` → `DB_FINANCE_2025_`.
- A variable a connection does not set falls back to the unprefixed one, so connections can share a workspace and token and differ only in catalog or schema. Once a type has named connections, its unprefixed variables are their shared defaults and are not listed as a database of their own.
- Names are matched ignoring case, spaces, dashes and underscores: `Finance 2025` finds `finance-2025`.
- `list_databases` shows each database's name, type, description and target (catalog and schema, database, or project and dataset). Hosts, users, tokens and passwords are never shown.
- With exactly one database configured, `connect_database()` needs no argument.
- Each database keeps its own workspace (schema cache, ontologies, GraphRAG index), identified by where it points and **who it signs in as**, not by its name. Two connections to the same target with different credentials never share a connection, a schema cache or a workspace: each credential sees what it is allowed to. For drivers that sign in with a username, the username identifies it; for token- and key-based ones, the principal behind the credential (Databricks `current_user()`, a BigQuery service account's email), or a one-way digest of the token where there is none to look up (Dremio PAT, MotherDuck). A rotated Databricks token for the same user keeps its workspace.
- **Upgrading:** connections that sign in with a token or key (Databricks, Dremio with a PAT, BigQuery with a key, MotherDuck) get a new workspace identity, and their workspace is rebuilt on first use. The previous one is left in place, not adopted: nothing in it shows which credential built it.

Without `OBA_DATABASES`, each type configured with its own variables is one database, named after its type, and `connect_database(db_type=...)` works as before.

### Full `.env` Reference

```env
# =================================================================
# OrionBelt Analytics Configuration
# =================================================================

# Server Configuration
# -------------------
# Logging level (DEBUG, INFO, WARNING, ERROR)
LOG_LEVEL=INFO

# Automatic Infrastructure Management
# --------------------------------------
# Phase 1: Auto-initialize GraphRAG in background when schema is analyzed
# Set to false to disable automatic initialization
AUTO_GRAPHRAG=true

# Embedding backend for GraphRAG semantic schema search (minilm | multilingual | tfidf)
GRAPHRAG_EMBEDDING_MODEL=minilm

# Phase 2: Auto-generate ontology in background after GraphRAG completes
# Conservative default (false) - enable after testing
# When enabled: ontology is automatically generated and stored in Oxigraph RDF store
AUTO_ONTOLOGY=false

# Superseded artifact pruning
# Artifact filenames carry a timestamp, so every generate_ontology /
# discover_schema writes a NEW file while metadata records only the latest.
# This is how many generations of each artifact (per connection, per schema)
# to keep; older ones are deleted as soon as a new one is written. Minimum 1
# -- the file currently referenced is never a deletion candidate.
ARTIFACT_KEEP_VERSIONS=3

# Startup Workspace Cleanup
# -------------------------
# Runs on every startup regardless of the setting below:
#   - stale loose files directly under the output dir are deleted
#   - each workspace's charts/ directory is deleted (chart images are ephemeral)
#
# AUTO_CLEANUP_ON_STARTUP then controls whether whole workspaces are deleted.
# See "Startup workspace cleanup" below for the exact semantics.
AUTO_CLEANUP_ON_STARTUP=false

# Age threshold for AUTO_CLEANUP_ON_STARTUP=true, measured from the workspace's
# last update (not file mtime). Ignored for the false and all modes.
WORKSPACE_MAX_AGE_DAYS=30

# Semantic naming mode
# --------------------
# How suggest_semantic_names obtains rename suggestions for cryptic names:
#   auto            ask the client's model when it can be asked (default):
#                   the client must speak MCP 2026-07-28 and advertise
#                   sampling. Otherwise the review path.
#   input_required  the same, but warn in the log when the client cannot be
#                   asked.
#   review          never ask the client's model from the server. The client
#                   model reads the cryptic names and calls
#                   apply_semantic_names itself. Works with every client.
# ENABLE_SAMPLING is the deprecated predecessor: false maps to review.
SEMANTIC_NAMING_MODE=auto

# MCP Transport Configuration
# Options: http (streamable HTTP, endpoint /mcp)
# The legacy sse transport was removed; MCP_TRANSPORT=sse stops the server.
MCP_TRANSPORT=http

# MCP Server configuration
MCP_SERVER_HOST=localhost
MCP_SERVER_PORT=9000

# Session Idle Timeout
# Sessions idle longer than this are automatically evicted (resources freed).
# Set to 0 to disable idle eviction entirely.
SESSION_IDLE_TIMEOUT_SECONDS=1800
# How often to scan for idle sessions (seconds).
SESSION_SCAN_INTERVAL_SECONDS=60

# Master password for encrypting database credentials in memory
# This should be a strong, unique password for your deployment
# If not set, credentials will be stored in plain text (NOT recommended for production)
MCP_MASTER_PASSWORD=MySecurePassword123!@

# Ontology settings
ONTOLOGY_BASE_URI=http://example.com/ontology/

# R2RML Mapping settings
# Base IRI for R2RML subject templates (schema name will be appended).
# Classes and properties in the mapping use ONTOLOGY_BASE_URI.
R2RML_BASE_IRI=http://mycompany.com/

# Output directory for generated files (schema JSON, ontology TTL, R2RML, etc.)
# Relative to project root. Default: tmp
#
# PERSISTENCE NOTE:
# - Workspace data (schema, ontology, GraphRAG, semantic models) persists across server restarts
# - Chart images are cleaned on each restart (ephemeral)
# - GraphRAG vector stores: OUTPUT_DIR/chromadb/{connection_id}/
# - RDF ontology stores: OUTPUT_DIR/oxigraph/{connection_id}/store/
# - Semantic models: OUTPUT_DIR/{connection_id}/models/
# - The default tmp/ directory is NOT persistent across deployments or container rebuilds
#
# For production deployments:
# - Use a persistent directory (e.g., /var/lib/orionbelt, /data/orionbelt)
# - Mount as a volume in containerized environments
# - Ensure proper backup of OUTPUT_DIR
# - Consider AUTO_CLEANUP_ON_STARTUP / WORKSPACE_MAX_AGE_DAYS (see above)
#
OUTPUT_DIR=tmp

# Your own skills (optional)
# --------------------------
# Comma-separated directories of skills to serve next to the shipped ones.
# Each holds one folder per skill with a SKILL.md (YAML frontmatter with name
# and description, then markdown), the layout of .claude/skills. Served as
# skill://<name>/SKILL.md. Relative paths resolve against the project root;
# prefer absolute ones. Read at startup, so restart after a change. A skill
# named like a shipped one is ignored (logged as a warning).
# SKILLS_DIRS=/etc/orionbelt/skills,/opt/team-skills

# -----------------------------------------------------------------
# PostgreSQL Configuration
# -----------------------------------------------------------------
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DATABASE=mydb
POSTGRES_USERNAME=user
POSTGRES_PASSWORD=password
# Optional: the working schema tables are qualified with (default: the
# connection's current schema, usually public)
# POSTGRES_SCHEMA=public

# -----------------------------------------------------------------
# MySQL Configuration
# -----------------------------------------------------------------
MYSQL_HOST=localhost
MYSQL_PORT=3306
MYSQL_DATABASE=mydb
MYSQL_USERNAME=root
MYSQL_PASSWORD=your_password
# Optional: Character set (default: utf8mb4 for full Unicode support)
MYSQL_CHARSET=utf8mb4

# -----------------------------------------------------------------
# Snowflake Configuration
# -----------------------------------------------------------------
SNOWFLAKE_ACCOUNT=your-account         # e.g. CLYKFLK-KA74251
SNOWFLAKE_USERNAME=user
SNOWFLAKE_PASSWORD=password
SNOWFLAKE_WAREHOUSE=COMPUTE_WH
SNOWFLAKE_DATABASE=MYDB
SNOWFLAKE_SCHEMA=PUBLIC
SNOWFLAKE_ROLE=ANALYST                 # optional; unset uses the user's default role

# -----------------------------------------------------------------
# ClickHouse Configuration
# -----------------------------------------------------------------
# NOTE: ClickHouse has no foreign key constraints. PRIMARY KEY is a
# sparse index (not a uniqueness constraint) and ORDER BY defines the
# physical sort order on disk. OrionBelt Analytics handles these
# differences transparently via the ClickHouse driver.
CLICKHOUSE_HOST=localhost
CLICKHOUSE_PORT=8123
CLICKHOUSE_DATABASE=default
CLICKHOUSE_USERNAME=default
CLICKHOUSE_PASSWORD=
CLICKHOUSE_PROTOCOL=http
CLICKHOUSE_SECURE=false

# -----------------------------------------------------------------
# Dremio Configuration
# -----------------------------------------------------------------
DREMIO_HOST=localhost
DREMIO_PORT=31010
DREMIO_USERNAME=your_username
DREMIO_PASSWORD=your_password

# -----------------------------------------------------------------
# BigQuery Configuration
# -----------------------------------------------------------------
BIGQUERY_PROJECT_ID=your-gcp-project-id
BIGQUERY_DATASET=your_dataset
BIGQUERY_CREDENTIALS_PATH=/path/to/service-account-key.json
# Alternatively, use GOOGLE_APPLICATION_CREDENTIALS environment variable

# -----------------------------------------------------------------
# DuckDB/MotherDuck Configuration
# -----------------------------------------------------------------
DUCKDB_DATABASE_PATH=:memory:  # or /path/to/file.db
# For MotherDuck cloud:
# DUCKDB_DATABASE_PATH=md:your_database
# MOTHERDUCK_TOKEN=your_motherduck_token
# DUCKDB_ALLOWED_DIRECTORIES=/data/lake,/data/exports  # files views may read

# -----------------------------------------------------------------
# Databricks SQL Configuration
# -----------------------------------------------------------------
DATABRICKS_SERVER_HOSTNAME=your-workspace.cloud.databricks.com
DATABRICKS_HTTP_PATH=/sql/1.0/warehouses/your_warehouse_id
DATABRICKS_ACCESS_TOKEN=your_access_token
DATABRICKS_CATALOG=hive_metastore
DATABRICKS_SCHEMA=default
```

### Variable Reference Table

| Variable | Default | Description |
|----------|---------|-------------|
| `LOG_LEVEL` | `INFO` | Logging level: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `AUTO_GRAPHRAG` | `true` | Auto-initialize GraphRAG when schema is analyzed |
| `GRAPHRAG_EMBEDDING_MODEL` | `minilm` | Embedding backend for semantic schema search. `minilm` matches meaning (downloads ~79 MB on first use); `multilingual` also matches across languages (~118 MB); `tfidf` is a keyword-only offline fallback that cannot match synonyms. See [Embedding model](#embedding-model) |
| `AUTO_ONTOLOGY` | `false` | Auto-generate ontology after GraphRAG completes |
| `OBA_INFER_DATE_FORMATS` | `true` | During `discover_schema`, sample text and integer columns with date-like names (one query of up to 200 rows of just those columns per table) to learn how they write dates. Recorded as `date_format` and `oba:dateFormat`; OBQC warns when a query writes a date another way. On BigQuery the sample is billed for the scanned columns |
| `OBA_DETECT_PERSONAL_DATA` | `true` | Tag columns whose names say they hold personal data (`email`, `customer_phone`, `date_of_birth`), shown by `discover_schema` and `get_table_details` and recorded as `oba:personalData`, and warn when a query returns one. Names only: no value is read. `false` tags nothing and warns of nothing, including tags already in an ontology. See [Personal data](tools-reference.md#personal-data) |
| `OBA_DISCOVER_JOINS_BY_DATA` | `false` | During `generate_ontology`, look in the data for joins column names do not say (`orders.cust` -> `customers.id`): each column that looks like a reference, by a key word or a word naming a table (an abbreviation of a table word or of an English word, or a synonym by GraphRAG's loaded model), is checked against other tables' keys, from a sample of up to 1,000 rows per table and one small lookup per candidate key (at most 300 per run). A key that alone holds the values is checked on all rows and linked only when confirmed; numbers link alone only when the column names the table. What the data cannot settle is listed for `confirm_join`. On BigQuery the samples are billed for the scanned columns. See [Joins found in the data](tools-reference.md#joins-found-in-the-data) |
| `AUTO_VALIDATE_RELATIONSHIPS` | `false` | Check every relationship inferred from column names against the data when `generate_ontology` runs, as `validate_relationship` does for one, so a confirmed one blocks fan-traps like a declared foreign key. Also applies to an ontology generated in the background (`AUTO_ONTOLOGY`) and to one `generate_ontology` returns from cache, which gets the verdicts added as a new version. Each check scans both tables, so it is off by default; verdicts are kept across regenerations and not measured again |
| `ARTIFACT_KEEP_VERSIONS` | `3` | Generations of each ontology / schema / R2RML file to keep per schema. Older ones are pruned when a new one is written. Minimum 1 |
| `AUTO_CLEANUP_ON_STARTUP` | `false` | Delete whole workspaces at startup: `false` (keep all), `true` (orphaned, or older than `WORKSPACE_MAX_AGE_DAYS`), `all` (delete every workspace). See [Startup workspace cleanup](#startup-workspace-cleanup) |
| `WORKSPACE_MAX_AGE_DAYS` | `30` | Age threshold for `AUTO_CLEANUP_ON_STARTUP=true`, measured from the workspace's last update. Ignored in the other modes |
| `GRAPHRAG_KEEP_VERSIONS` | `3` | Archived GraphRAG snapshots kept per schema. See [Per-version retention](#per-version-retention) |
| `GRAPHRAG_MAX_AGE_DAYS` | `30` | Age past which an archived GraphRAG snapshot may be deleted |
| `ONTOLOGY_KEEP_VERSIONS` | `5` | Archived ontology versions kept per schema |
| `ONTOLOGY_MAX_AGE_DAYS` | `60` | Age past which an archived ontology version may be deleted |
| `ONTOLOGY_BASE_URI` | `http://example.com/ontology/` | Base URI for generated RDF ontologies |
| `R2RML_BASE_IRI` | `http://mycompany.com/` | Base IRI for R2RML subject templates (row resources); classes and properties use `ONTOLOGY_BASE_URI` |
| `OUTPUT_DIR` | `tmp` | Directory for generated files (relative to project root) |
| `SKILLS_DIRS` | *(unset)* | Comma-separated directories of your own `SKILL.md` skills, served next to the shipped ones. See [Skills](#skills) |
| `MCP_TRANSPORT` | `http` | MCP transport mode: `http` (streamable HTTP). `sse` was removed |
| `MCP_CACHE_TTL_SECONDS` | `300` | How long a client on MCP 2026-07-28 may cache the tool list, the resource list and resource reads. Sent as a `private` cache hint; `0` sends none. Raise it for fewer round trips, lower it while developing tools |
| `MCP_AUTH` | `none` | `jwt` requires a bearer token on every HTTP request; see [Authentication](#authentication). Unknown values stop the server |
| `MCP_AUTH_JWKS_URI` / `MCP_AUTH_PUBLIC_KEY` | -- | Exactly one: the issuer's JWKS URL, or a PEM public key (or the shared secret for HS256/384/512) |
| `MCP_AUTH_ISSUER` / `MCP_AUTH_AUDIENCE` | -- | Required with `jwt`: the `iss` tokens must come from, and this server's `aud` |
| `MCP_AUTH_ALGORITHM` | `RS256` | Signing algorithm to accept: HS256/384/512, RS256/384/512, ES256/384/512, PS256/384/512, Ed25519, Ed448 or EdDSA (case-insensitive). Others stop the server |
| `MCP_AUTH_REQUIRED_SCOPES` | -- | Comma- or space-separated scopes every token must carry |
| `MCP_AUTH_RESOURCE_URL` | -- | This server's public URL; advertises the issuer to MCP clients (RFC 9728) so they can log in |
| `SESSIONLESS_FALLBACK` | `sole_session` | What a call with neither an MCP session nor a `connection` handle resolves to: `sole_session` (the only live session opened without a transport session, if there is exactly one; logged as a warning on first use) or `none` (always an error). **Use `none` when several people share the server** |
| `MCP_SERVER_HOST` | `localhost` | Host address the server binds to |
| `MCP_SERVER_PORT` | `9000` | Port the server listens on |
| `SESSION_IDLE_TIMEOUT_SECONDS` | `1800` | Idle timeout before session eviction (0 to disable) |
| `METADATA_CACHE_TTL_SECONDS` | `300` | How long table lists, view lists and prefetched constraints may be reused before being read from the database again; `0` never reuses them. Independent of the session idle timeout, and `reset_cache` clears them immediately whatever it says |
| `DB_MAX_QUEUED_CALLS` | `32` | How many calls may wait for one database connection. Calls on a connection run one at a time; past this many waiting, a call is refused at once with `connection_busy` rather than queued without limit. `0` removes the bound |
| `SESSION_SCAN_INTERVAL_SECONDS` | `60` | How often to scan for idle sessions |
| `MCP_MASTER_PASSWORD` | *(unset)* | Master password for encrypting credentials in memory |

### Embedding model

`GRAPHRAG_EMBEDDING_MODEL` selects how GraphRAG turns schema elements into vectors for semantic search (`search_schema`). The backends behave very differently.

| | `minilm` (default) | `multilingual` | `tfidf` |
|---|---|---|---|
| Method | all-MiniLM-L6-v2 sentence embeddings via the ONNX runtime bundled with ChromaDB | paraphrase-multilingual-MiniLM-L12-v2, 8-bit ONNX export, same runtime | Bag-of-words term frequencies |
| Matches synonyms | Yes | Yes | **No** |
| Across languages | No: trained on English | **Yes**, 50+ languages in one space | No |
| First-use cost | Downloads ~79 MB to `~/.cache/chroma` (~168 MB unpacked), then fully local | Downloads ~118 MB from huggingface.co (pinned revision, each file SHA-256 checked), then fully local | None |
| Network required | Only on first use; never with the Docker image | Only on first use; never with the Docker image | Never |

**Choosing between `minilm` and `multilingual`.** Use `multilingual` when users ask in a different language than the schema is named in -- German questions over English column names is the common case. Measured with a column given the business name "Net revenue": `minilm` scores the question *"Umsatz"* at 0.06 against it (no match), `multilingual` at 0.40 (first). Within one language both rank alike; `minilm` is smaller and slightly sharper on English. If the multilingual model cannot be loaded, the server warns and uses `minilm`.

**Why the default matters.** TF-IDF only matches words that literally appear in your schema. Asking *"which products are most profitable and get returned the most"* against columns named `salesamount`, `unitcost` and `returnquantity` produces a query vector of all zeros -- `products` does not match `product` (no stemming), `returned` does not match `returns`, and `profitable` appears nowhere. Every element then scores 0.0, and the ranking degenerates to **index insertion order**: the results look like plausible schema elements but are simply the first rows in the index. `minilm` scores the same query on meaning and surfaces `productname`, `returnquantity` and `salesamount`.

Choose `tfidf` only for air-gapped installs or when the download is unacceptable, and expect intent-style questions to fail. If `minilm` cannot be loaded -- no network on first use, restricted cache directory -- the server logs a warning and falls back to `tfidf` rather than failing to start.

**Switching backends re-indexes.** Both backends emit 384-dimension vectors, so a stored index built by one loads without error into the other while being numerically meaningless. Vector stores therefore record which backend wrote them; on mismatch the index is discarded (JSON store) or the collection is dropped and recreated (ChromaDB), with a warning. Re-run `discover_schema()` to repopulate. Only the derived index is affected -- no ontology, RDF or user data is touched.

### Startup workspace cleanup

`AUTO_CLEANUP_ON_STARTUP` controls how much of the output directory survives a restart. It operates on **whole workspaces** -- one per database connection, under `OUTPUT_DIR/{connection_id}/` -- and honours a custom `OUTPUT_DIR`.

**Always runs, whatever the setting is:**

- stale loose files sitting directly in `OUTPUT_DIR` (not inside a connection directory) are deleted
- every workspace's `charts/` directory is deleted -- chart images are ephemeral and are regenerated on demand

Workspace data itself is only touched by the modes below.

| Mode | What is deleted |
|------|-----------------|
| `false` *(default)* | Nothing beyond the two steps above. Every workspace is kept, so auto-restore works after a restart. |
| `true` | A workspace is deleted if it has **no `metadata.json`** (orphaned directory), or if its recorded `workspace.updated_at` is older than `WORKSPACE_MAX_AGE_DAYS`. A workspace whose metadata exists but has no `updated_at` is **kept**. |
| `all` | Every workspace directory, unconditionally -- a full fresh start. |

**Deletion is all-or-nothing per connection.** Removing a workspace removes its schema cache, ontology TTL, R2RML mapping, saved semantic models, *and* the satellite stores held outside the workspace directory:

```
OUTPUT_DIR/{connection_id}/            # workspace: metadata.json, schema, ontology, models/
OUTPUT_DIR/chromadb/{connection_id}/   # GraphRAG vectors
OUTPUT_DIR/oxigraph/{connection_id}/   # RDF / SPARQL store
```

There is no partial or per-artifact cleanup. The `chromadb/` and `oxigraph/` parent directories are shared across connections and are never themselves treated as workspaces.

**Age comes from metadata, not the filesystem.** The `true` mode reads `workspace.updated_at` out of `metadata.json` rather than looking at file modification times, so touching files on disk does not keep a workspace alive.

### Per-version retention

Startup cleanup deletes whole workspaces; this deletes individual **versions** inside a workspace that is still in use.

Every `discover_schema` call opens a version for that schema, and `generate_ontology` and GraphRAG initialization fill in their halves as they complete. The result is a history under `schemas.{name}.versions` in `metadata.json` recording, per generation: the schema fingerprint and table/column counts, the ontology TTL file, its named graph and triple count, and the GraphRAG vector count and snapshot files. Opening a new version archives the one before it -- only the newest is `active`.

Retention applies to **archived** versions only, so the current generation is never a candidate:

| Variable | Default | Description |
|----------|---------|-------------|
| `GRAPHRAG_KEEP_VERSIONS` | `3` | Archived GraphRAG snapshots to keep per schema |
| `GRAPHRAG_MAX_AGE_DAYS` | `30` | Age past which an archived GraphRAG snapshot is eligible for deletion |
| `ONTOLOGY_KEEP_VERSIONS` | `5` | Archived ontology versions to keep per schema |
| `ONTOLOGY_MAX_AGE_DAYS` | `60` | Age past which an archived ontology version is eligible for deletion |

A version must exceed **both** the count and the age threshold to be deleted, and at least `min_versions` (2) are always kept regardless. These are read at cleanup time and override the copy recorded in `metadata.json`, so changing them takes effect on workspaces that already exist. Invalid or sub-1 values are logged and ignored rather than failing startup.

Cleanup is **manual**: call the `cleanup_old_versions` tool, which defaults to `dry_run=true` so you can see what would go before anything does. It reports the effective policy, what was (or would be) deleted, and the schema's remaining history.

Two deletions are deliberately guarded rather than unconditional:

- **Named graphs.** Successive generations of a schema reuse the same graph URI, so the graph is only dropped from Oxigraph when no surviving version still references it.
- **ChromaDB collections.** GraphRAG is connection-scoped and accumulative by design -- one collection holds every schema's vectors so cross-schema search and join discovery work -- so versions share a collection rather than each owning one. The collection is deleted only when no surviving version references it, which in practice means it stays as long as the schema has a live version. Per-version GraphRAG *files* are pruned normally.

Ontology, schema and R2RML **files** are additionally pruned by count as they are written, independently of this, via `ARTIFACT_KEEP_VERSIONS`.

### Security Notes

- **Master password**: Used to encrypt database credentials in memory via AES-128-CBC with HMAC. Creates a persistent salt file at `~/.mcp_credential_salt`. Without this setting, credentials are stored in plain text.
- **Database role**: Connect with a role that can only read the schemas you analyze (`SELECT` and `USAGE`, nothing else). The server refuses writes and side-effecting functions before a query runs, and runs PostgreSQL and MySQL queries in a read-only transaction, but a role without write rights is the boundary the database itself enforces.
- **File permissions**: Restrict `.env` to owner-only access: `chmod 600 .env`
- **Version control**: Never commit `.env` -- add it to `.gitignore`.
- **Production**: Consider using environment variables directly, or a secrets management service (AWS Secrets Manager, Azure Key Vault, HashiCorp Vault).
- **Credential rotation**: Implement rotation policies for database passwords and API tokens.

---

## Semantic Naming Mode

`SEMANTIC_NAMING_MODE` (default `auto`) controls how `suggest_semantic_names` obtains rename suggestions for cryptic identifiers.

| Mode | Behaviour |
|---|---|
| `auto` | Ask the client's model when it can be asked, otherwise the review path. |
| `input_required` | The same, but the server logs a warning when the client cannot be asked, so a deployment that expects pre-filled suggestions notices. |
| `review` | The server never asks the client's model. The host LLM inspects the cryptic lists and calls `apply_semantic_names` with its own suggestions. Works with every client in every protocol era. |

**How the client's model is asked.** By the era of the request, not by the mode:

- **MCP 2026-07-28** — a multi round-trip request (SEP-2322): `suggest_semantic_names` returns the sampling request instead of a result, the client fulfils it with its own model and calls the tool again, and the second round returns the usual response with a `suggestions` field. This replaced `ctx.sample`, which FastMCP 4 removed.
- **2025-11-25 and earlier** — over the connection the handshake era still has. `ctx.sample` is gone, but the session call beneath it is deprecated rather than removed, so these clients keep the same one-call flow. The SDK's per-call deprecation warning is filtered, since it names a decision an operator cannot act on.

Either way the response is identical, and the server logs which path a request took.

**Which clients can be asked.** One thing only: the client has to advertise the **sampling capability**, i.e. offer a model. A modern client without one would fail after the first round, on its own side, where the server can no longer fall back; a handshake-era client without one refuses the request outright. Both get the review path instead, with an unchanged response shape.

**This path is on borrowed time.** MCP deprecated Sampling itself in the 2026-07-28 revision, with removal no sooner than twelve months out. When it goes, the handshake half of this goes with it and the review path is what remains.

**Why a mode and not a switch.** MCP deprecated Sampling in its 2026-07-28 revision, also when carried by a multi round-trip request. The paths sit behind one seam in the handler so the path can change with the protocol while the tool's response shape stays the same. The review path is the durable one.

**`ENABLE_SAMPLING` is deprecated.** It is still honoured when `SEMANTIC_NAMING_MODE` is unset: `false` maps to `review`, and the server logs a deprecation warning at startup.

**Client compatibility:**

| Client | Can be asked | Behaviour |
|---|---|---|
| A client on MCP 2026-07-28 with a sampling handler | Yes | Asked through a multi round-trip request; `suggestions` is populated |
| OrionBelt Chat on MCP SDK 1.x (protocol 2025-11-25) | Yes | Asked over its connection; `suggestions` is populated, no upgrade needed |
| Claude Desktop, Claude Code | No | They advertise no model; review path |
| Generic pydantic-ai clients | With `sampling_model=` / `sampling_handler=` on the toolset | Otherwise review path |

**Disabling:** set `SEMANTIC_NAMING_MODE=review` to force the review path even when the client supports sampling. Useful for cost control, deterministic regression testing, or when a particular host LLM produces poor rename suggestions.

**Logging:** look for lines starting with `MCP sampling:` in the server log to verify the path a request took: one when the request is handed to the client (with the item count) and one when the answer is parsed (with the suggestion counts and the model name). The two rounds are separate requests, so no elapsed time is logged. When the review path is chosen instead, a line says why: `Client cannot answer a sampling request; using the review path`, or a warning if `SEMANTIC_NAMING_MODE=input_required` asked for more than the client can do.

---

## Skills

The server serves skills as MCP resources: guides a model reads before the work they cover. Each is a folder holding a `SKILL.md`, the [Agent Skills](https://agentskills.io) layout that Claude Code and other agents also read from their own skills directories:

```
glossary/
|-- SKILL.md          # frontmatter (name, description), then markdown
+-- terms.md          # optional supporting files, linked from SKILL.md
```

```markdown
---
name: glossary
description: What our metric names mean. Use before answering a question about revenue, churn or ARR.
---

# Glossary
...
```

Every skill is served at three kinds of URI:

| URI | Content |
|-----|---------|
| `skill://<name>/SKILL.md` | The skill. Its `description` is the resource description in `resources/list` |
| `skill://<name>/_manifest` | JSON listing the skill's files with sizes and SHA-256 hashes |
| `skill://<name>/<path>` | A supporting file. Not listed; found through the manifest |

**Shipped skills** (in `.claude/skills/`): `fan-trap-prevention`, `sql-best-practices`, `chart-examples` and `analytical-workflow`. They were served at `skill://<name>` before they became `SKILL.md` folders, and those URIs still return the same content.

**Your own skills:** set `SKILLS_DIRS` to one or more comma-separated directories, each holding skill folders as above -- the parent folder, not a skill folder itself. Useful for what only you know: a glossary of business terms, KPI definitions, house rules for one database. In Docker, mount the directory and point `SKILLS_DIRS` at the mount point.

- Skills are read at startup; restart the server after adding or changing one.
- Names are unique. A skill named like a shipped one, or like one in an earlier `SKILLS_DIRS` entry, is ignored, and the log says which.
- An entry that is missing, or holds no skill folders, is skipped with a warning naming it.
- The startup log lists every skill served: `Serving 5 skill(s): ...`.

---

## Authentication

Off by default, which suits a single user on stdio or a private network.
With `MCP_AUTH=jwt`, the HTTP transport accepts only requests that carry a
JSON Web Token (`Authorization: Bearer ...`) signed by the configured issuer
for this server's audience; anything else gets HTTP 401 before any tool runs.
FastMCP's `JWTVerifier` checks the signature (against the issuer's JWKS, with
key rotation, or a fixed key), expiry, issuer, audience and any required
scopes.

```env
MCP_AUTH=jwt
MCP_AUTH_JWKS_URI=https://login.example.com/.well-known/jwks.json
MCP_AUTH_ISSUER=https://login.example.com/
MCP_AUTH_AUDIENCE=orionbelt-analytics
# Optional
MCP_AUTH_REQUIRED_SCOPES=oba:use
MCP_AUTH_RESOURCE_URL=https://analytics.example.com
MCP_AUTH_SCOPES=oba:use offline_access   # what clients ask for; see below
```

The token's issuer and subject (`iss` + `sub`) identify the user; a token
without a subject is rejected, even when its signature is valid. Each
session -- whether reached by an MCP session or a `connection` handle --
belongs to the user who opened it: another user's handle is treated as
unknown, and the sole-session fallback only considers the caller's own
sessions. Ontology state in memory is per session, so it is per user too.

What authentication does **not** separate yet:

- **Database credentials**, except where a database logs in as the user. By
  default every user queries with the server's configured credentials; a
  token decides who may use the server, not which database rows they see. A
  named Databricks, Snowflake or BigQuery connection with `DB_<NAME>_AUTH=user` runs each user's
  queries as that user instead, with their own runtime, caches and workspace:
  see [Warehouse single sign-on](warehouse-sso.md).
- **The workspace on disk.** Generated ontology versions, saved semantic
  models and RDF graphs are kept per database connection, so users of the
  same database share them (planned: per-user workspaces).

Setting `MCP_AUTH` to an unknown value, or `jwt` without an issuer or
audience, stops the server at startup rather than run it unauthenticated.
stdio has no tokens and is unaffected.

### Discovery

With neither `MCP_AUTH_JWKS_URI` nor `MCP_AUTH_PUBLIC_KEY`, the server reads
the key set (`jwks_uri`) and the token endpoint from the issuer's
`{MCP_AUTH_ISSUER}/.well-known/openid-configuration` at startup. The document
must name exactly the same issuer -- a trailing slash counts, since tokens are
checked against `MCP_AUTH_ISSUER` character for character -- and a key set; if
it cannot be read or does not, the server does not start. Set the key set or key explicitly for air-gapped
installs; `MCP_AUTH_TOKEN_ENDPOINT` wins over the document's.

### Connecting MCP clients (Entra ID, Okta)

With `MCP_AUTH_RESOURCE_URL` set, the server publishes protected resource
metadata (RFC 9728) at `/.well-known/oauth-protected-resource/mcp`, naming
`MCP_AUTH_ISSUER` as where to sign in, and answers a request without a valid
token with HTTP 401 and a `WWW-Authenticate` challenge pointing there. An MCP
client, such as a Claude connector, reads it, signs the user in at the
identity provider and sends the token it gets. The server only checks tokens;
it issues none and keeps no sign-in state.

| Setting | Meaning |
| --- | --- |
| `MCP_AUTH_RESOURCE_URL` | This server's public base URL; the metadata names `<it>/mcp` as the resource |
| `MCP_AUTH_SCOPES` | What clients are told to ask the identity provider for: the metadata's `scopes_supported` and the challenge's `scope`. Default: `MCP_AUTH_REQUIRED_SCOPES`. Needs `MCP_AUTH_RESOURCE_URL`, or the server does not start |

`MCP_AUTH_SCOPES` is for identity providers that want a scope asked for in
another form than the one tokens carry, and for scopes worth asking for that
a token need not hold: `offline_access`, so the client can renew the user's
token without a new sign-in. `MCP_AUTH_REQUIRED_SCOPES` stays what tokens must
carry.

**Client registration.** An identity provider that lets a client register
itself (dynamic client registration) needs nothing more. Entra ID and Okta
generally do not: register the MCP client there by hand, with the redirect URI
the MCP client documents for its connectors, and enter its client ID (and
secret, for a confidential client) in the client's connector settings.

**Entra ID:**

- `MCP_AUTH_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0`, and
  this server's app registration on v2 access tokens
  (`requestedAccessTokenVersion: 2` in its manifest; otherwise the tokens'
  issuer is `https://sts.windows.net/<tenant-id>/`).
- `MCP_AUTH_AUDIENCE=<the app's client ID>`: v2 tokens carry it as `aud`.
- Expose a scope on the app's API, `api://<app>/mcp.access`, and set
  `MCP_AUTH_SCOPES=api://<app>/mcp.access offline_access`. Tokens carry it as
  `scp: mcp.access`, so `MCP_AUTH_REQUIRED_SCOPES`, if set, says `mcp.access`.
- The MCP client is this app (with the redirect URI added) or another app
  registration with a delegated permission on its API, consented by an admin
  where the tenant requires it. Either way the tokens are issued for this
  server's app -- what Entra's on-behalf-of flow needs when a Snowflake
  connection logs in as the user, with that app as `MCP_AUTH_CLIENT_ID`
  ([Warehouse single sign-on](warehouse-sso.md#snowflake)).
- OrionBelt's tiers come from app roles, in the `roles` claim:
  `MCP_AUTH_SCOPE_MAP=Analysts=oba:read,Modelers=oba:write`.

**Okta:**

- A custom authorization server, such as `default`:
  `MCP_AUTH_ISSUER=https://<org>.okta.com/oauth2/default`, and its audience as
  `MCP_AUTH_AUDIENCE`. Access tokens of the org authorization server are meant
  for Okta's own APIs, not for this server to check.
- A scope on that authorization server (`mcp.access`) and an access policy
  rule granting it to the MCP client; `MCP_AUTH_SCOPES=mcp.access
  offline_access`, with the refresh token grant allowed for the client.

### Scopes

Identity providers carry scopes and roles in different claims and name them
in their own terms, so which claims to read and what their values grant are
settings:

| Setting | Default | Meaning |
| --- | --- | --- |
| `MCP_AUTH_SCOPE_CLAIMS` | `scope,scp,roles` | Claims that carry scopes or roles, merged. A claim of exactly that name is read first (`https://example.com/roles`, Auth0's namespaced claims); otherwise a dot reaches into an object: `realm_access.roles` (Keycloak). Auth0 RBAC: `permissions` |
| `MCP_AUTH_SCOPE_MAP` | -- | Values that grant OrionBelt scopes: `analysts=oba:read,modelers=oba:write` |

A value that is itself an OrionBelt scope counts as such, and each scope
includes the ones below it: `oba:admin` grants `oba:write`, which grants
`oba:read`. The claims' own values are kept too, so `MCP_AUTH_REQUIRED_SCOPES`
may name an identity provider's scope or an OrionBelt one. A malformed map, or
one granting a scope OrionBelt does not know, stops the server.

### Scopes per tool

With `MCP_AUTH_TOOL_SCOPES=true` (and `MCP_AUTH=jwt`), each tool needs its
tier's scope. A caller sees only the tools their scopes allow, and a call
beyond them is refused with `insufficient scope (required: oba:admin)`. Off by
default, since tokens issued before the tiers existed carry none of these
scopes; setting it without `MCP_AUTH=jwt` stops the server.

| Scope | Tools |
| --- | --- |
| `oba:read` | `list_databases`, `list_schemas`, `connect_database`, `discover_schema`, `get_table_details`, `sample_table_data`, `execute_sql_query`, `generate_chart`, `download_artifact`, `suggest_semantic_names`, `get_semantic_model`, `list_semantic_models`, `graphrag_search`, `graphrag_query_context`, `graphrag_find_join_path`, `reachable_from`, `measurable_from`, `plan_composite_query`, `query_sparql` |
| `oba:write` | `generate_ontology`, `apply_semantic_names`, `validate_relationship`, `review_ontology`, `confirm_join`, `load_my_ontology`, `save_semantic_model`, `add_semantic_context`, `store_ontology_in_rdf`, `add_rdf_knowledge` |
| `oba:admin` | `reset_cache`, `cleanup_workspace`, `cleanup_old_versions` |

`connect_database` and `discover_schema` rewrite the connection's cache, but
a user who may query must be able to connect, so they are reading tools.

## Transport Configuration

The server supports two MCP transport modes, configured via `MCP_TRANSPORT`:

### `http` (default, recommended)

Streamable HTTP transport for modern MCP clients. This is the standard transport for FastMCP servers and provides better performance and reliability.

```env
MCP_TRANSPORT=http
MCP_SERVER_HOST=localhost
MCP_SERVER_PORT=9000
```

**Claude Desktop** configuration (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "OrionBelt-Analytics": {
      "command": "npx",
      "args": [
        "mcp-remote",
        "http://localhost:9000/mcp",
        "--transport",
        "http-only"
      ]
    }
  }
}
```

### `sse` (removed)

The HTTP+SSE transport was deprecated by the MCP specification, warned about
at startup in v2.1.x, and has been removed. `MCP_TRANSPORT=sse` now stops the
server at startup with a message to use `http`. Clients connect to the
streamable HTTP endpoint, `http://<host>:9000/mcp`, instead of `/sse`.

**LibreChat** configuration (`librechat.yaml`):

```yaml
mcpServers:
  OrionBelt-Analytics:
    type: streamable-http
    url: "http://host.docker.internal:9000/mcp"
    timeout: 60000
    startup: true
```

### Transport Validation

The server validates `MCP_TRANSPORT` on startup. `sse` stops it with an error, since the transport was removed; any other unknown value defaults to `http` with a warning.

---

## How OrionBelt Analytics names itself to your database

Each connection OrionBelt Analytics opens carries the name
`orionbelt-analytics/<version>`, for example `orionbelt-analytics/2.6.0`. Your
database shows it next to the queries the server runs, so you can tell them
apart from other tools' queries. OrionBelt Semantic Layer names itself the same
way, as `orionbelt-semantic-layer/<version>`.

| Database | Sent as | Where you see it |
| --- | --- | --- |
| BigQuery | The start of the User-Agent | Cloud Audit Logs: `protoPayload.requestMetadata.callerSuppliedUserAgent` |
| ClickHouse (HTTP) | The User-Agent | `http_user_agent` in `system.query_log` and `system.processes` |
| ClickHouse (native) | The client name, as `ClickHouse orionbelt-analytics/<version>` | `client_name` in `system.query_log` and `system.processes` |
| Databricks | Inside the User-Agent | The Source column of Query History, and `user_agent` in `system.access.audit` |
| DuckDB, MotherDuck | DuckDB's `custom_user_agent`, after `duckdb_engine`'s own name | MotherDuck: `USER_AGENT` in `MD_INFORMATION_SCHEMA.QUERY_HISTORY` (Business plan). Files read over HTTP: the User-Agent of each request |
| MySQL | The `program_name` connection attribute | `performance_schema.session_connect_attrs` |
| PostgreSQL | `application_name` | `pg_stat_activity` |
| Snowflake | Nothing | Snowflake's `application` setting is for its registered partners |
| Dremio | Nothing | |

---

## Troubleshooting

### PostgreSQL

- **Connection refused**: Verify the PostgreSQL server is running and accepting connections on the configured host and port.
- **Authentication failure**: Check that `POSTGRES_USERNAME` and `POSTGRES_PASSWORD` are correct and the user has `CONNECT` privilege on the target database.
- **Database does not exist**: Ensure `POSTGRES_DATABASE` refers to an existing database. Create it with `CREATE DATABASE mydb;` if needed.
- **SSL issues**: If the server requires SSL, make sure your connection string or driver configuration includes the appropriate SSL mode.
- **Firewall / network**: Confirm that the PostgreSQL port (default 5432) is open and reachable from the machine running OrionBelt Analytics.

### Snowflake

- **Account format**: The `SNOWFLAKE_ACCOUNT` value must match the account identifier shown in your Snowflake web UI URL. Common formats include:
  - `CLYKFLK-KA74251` (org-account)
  - `account.region` (e.g., `xy12345.us-east-1`)
  - `account.region.cloud` (e.g., `xy12345.us-east-1.aws`)
- **Role permissions**: Ensure your user has access to the specified `SNOWFLAKE_ROLE`. The role must have the necessary grants on the warehouse, database, and schema.
- **Warehouse**: The warehouse specified by `SNOWFLAKE_WAREHOUSE` must be running (not suspended) and accessible to the configured role.
- **Case sensitivity**: Snowflake uses UPPERCASE identifiers by default. Database, schema, and table names in `SNOWFLAKE_DATABASE` and `SNOWFLAKE_SCHEMA` should typically be uppercase unless they were created with double-quoted lowercase names.

### BigQuery

- **Authentication**: BigQuery requires a service account JSON key file. Set `BIGQUERY_CREDENTIALS_PATH` to the absolute path of the key file, or set the standard `GOOGLE_APPLICATION_CREDENTIALS` environment variable instead.
- **Project ID**: Find your project ID in the GCP Console under project settings. Set it via `BIGQUERY_PROJECT_ID`.
- **Dataset access**: The `BIGQUERY_DATASET` is optional and can be specified per query. When set, it limits schema analysis to that dataset.
- **Permissions**: Ensure the service account has at least the `BigQuery Data Viewer` role (`roles/bigquery.dataViewer`) for read access, and `BigQuery Job User` (`roles/bigquery.jobUser`) to run queries.
- **Billing**: BigQuery queries incur costs. Verify that billing is enabled on the GCP project.

### DuckDB / MotherDuck

- **Local file**: Use an absolute path for `DUCKDB_DATABASE_PATH` (e.g., `/data/analytics.db`). Use `:memory:` for a transient in-memory database.
- **MotherDuck cloud**: Prefix the database name with `md:` (e.g., `DUCKDB_DATABASE_PATH=md:my_database`) and provide your token via `MOTHERDUCK_TOKEN`.
- **Token**: Obtain your MotherDuck access token from the MotherDuck web UI under Settings > Access Tokens.
- **File locking**: DuckDB uses file-level locking. Only one process can write to a database file at a time. If you see lock errors, close other connections first.
- **Read-only mode**: Pass `read_only=true` when connecting if you only need to query data and want to avoid lock contention.
- **File access**: A local DuckDB connection reads only its own database. DuckDB itself refuses every other file and network access (`read_csv`, a file named in `FROM`, `COPY`, `ATTACH`, installing extensions), whatever the query says. If your views read CSV or Parquet files, list their directories in `DUCKDB_ALLOWED_DIRECTORIES`, comma-separated (e.g. `/data/lake,/data/exports`); a directory allows everything below it, and symlinks are resolved. Don't list the directory holding the server's `.env`. Views over remote files (S3, HTTP) and extensions loaded on demand don't work this way. MotherDuck connections need the network and are not restricted. The allowed directories are part of the connection's identity: changing them starts a new workspace, so run `discover_schema` again. Within one server, a DuckDB file has one file-access policy at a time: while one connection to it is open, a connection configured with other allowed directories is refused rather than given the first one's.

### Databricks SQL

- **Server hostname**: Use the workspace URL without the `https://` prefix (e.g., `your-workspace.cloud.databricks.com`). Find this in the Databricks workspace settings.
- **HTTP path**: Copy from the SQL Warehouse connection details page in the Databricks UI (e.g., `/sql/1.0/warehouses/your_warehouse_id`).
- **Access token**: Generate a personal access token in User Settings > Developer > Access Tokens. Tokens can be scoped to specific permissions.
- **Unity Catalog**: Set `DATABRICKS_CATALOG` to the Unity Catalog name (e.g., `main`). For legacy Hive metastore, use `hive_metastore`.
- **Schema**: Set `DATABRICKS_SCHEMA` to the target schema (default: `default`).
- **Warehouse state**: The SQL Warehouse must be running. Serverless warehouses start automatically; classic warehouses may need manual start.

### MySQL

- **Connection refused**: Verify that MySQL is running (`sudo systemctl status mysql` or `brew services list`).
- **Access denied**: Check username, password, and user privileges. Grant access with `GRANT ALL ON mydb.* TO 'user'@'%';` and `FLUSH PRIVILEGES;`.
- **Unknown database**: Ensure the database specified in `MYSQL_DATABASE` exists. Create it with `CREATE DATABASE mydb;`.
- **Character encoding**: Use `MYSQL_CHARSET=utf8mb4` (the default) for full Unicode support, including supplementary characters and emoji.
- **Connection timeouts**: Check firewall rules and network connectivity. For remote servers, confirm the MySQL `bind-address` allows external connections.
- **Too many connections**: Increase `max_connections` in the MySQL configuration or reduce the connection pool size.

### ClickHouse

- **No foreign keys**: ClickHouse does not support foreign key constraints. OrionBelt Analytics uses the ClickHouse driver, which queries `system.*` tables for schema metadata and handles the absence of FKs gracefully.
- **PRIMARY KEY vs ORDER BY**: In ClickHouse, `PRIMARY KEY` defines a sparse index (not a uniqueness constraint) and `ORDER BY` defines the physical sort order on disk. These are fundamentally different from RDBMS semantics.
- **Protocol**: Set `CLICKHOUSE_PROTOCOL` to `http` (default, port 8123) or `native` (port 9000). The HTTP interface is recommended for most use cases.
- **Secure connections**: Set `CLICKHOUSE_SECURE=true` when connecting to ClickHouse Cloud or any TLS-enabled instance.
- **Default credentials**: ClickHouse ships with `CLICKHOUSE_USERNAME=default` and an empty password. For production, create a dedicated user with appropriate permissions.

### Dremio

- **Host**: Use the Dremio coordinator node hostname or IP address.
- **Port**: The default PostgreSQL wire protocol port for Dremio is `31010`.
- **Protocol**: Dremio uses the PostgreSQL wire protocol; no additional drivers are needed beyond the standard PostgreSQL connector.
- **SSL**: SSL is enabled by default. Disable with `ssl=False` in the `connect_database` call if your Dremio instance does not use TLS.
- **Permissions**: Ensure your Dremio user has access to the target spaces, folders, and datasets.
