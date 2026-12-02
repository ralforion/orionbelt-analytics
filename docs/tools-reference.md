[<- Back to README](../README.md)

# MCP Tools Reference

Complete reference for all OrionBelt® Analytics MCP tools. These tools are invoked by AI clients (Claude, etc.) through the Model Context Protocol -- they are not Python functions.

---

## Recommended Workflows

### Standard Analysis Workflow

1. **list_databases** -- see the configured databases, by name
2. **connect_database** -- connect to the one the user means
3. **list_schemas** -- discover available schemas
4. **discover_schema** -- extract schema structure with relationships (auto-generates R2RML)
5. **generate_ontology** -- create semantic ontology with `oba:` annotations
6. **suggest_semantic_names** -- identify cryptic/abbreviated names for review
7. **apply_semantic_names** -- apply LLM-suggested improvements
8. **execute_sql_query** -- run validated SQL with fan-trap protection
9. **generate_chart** -- visualize results, when the user asks for a chart

### Resuming a Previous Session

1. **connect_database** -- reconnect (auto-restores workspace if one exists)
2. Continue with **execute_sql_query**, **generate_chart**, etc.

### Quick Data Exploration

1. **connect_database** -- connect
2. **discover_schema** -- lightweight mode (default) for fast overview
3. **sample_table_data** -- preview actual data
4. **execute_sql_query** -- run queries

### GraphRAG-Assisted Analysis (large schemas)

1. **connect_database** -- connect
2. **discover_schema** -- auto-initializes GraphRAG in the background
3. **graphrag_query_context** -- narrow the schema to just the tables/columns relevant to the question (85-95% fewer tokens than the full schema)
4. *(optional)* **graphrag_find_join_path** -- resolve how two specific tables join, or **graphrag_search** to explore the schema by keyword
5. **execute_sql_query** -- run SQL informed by the focused context
6. **generate_chart** -- visualize results, when the user asks for a chart

### Semantic Exploration & Export (SPARQL / RDF)

1. **connect_database** -- connect
2. **discover_schema** -> **generate_ontology** -- generating the ontology auto-persists it to the Oxigraph RDF store (use **store_ontology_in_rdf** only if `auto_persist` was disabled)
3. **query_sparql** -- explore classes, properties, and relationships semantically
4. *(optional)* **add_rdf_knowledge** -- layer custom metadata triples onto the ontology
5. **download_artifact** -- export the ontology or R2RML mapping as a Turtle file for external tools (Protégé, Ontop, D2RQ)

---

## Next Steps in Results

Successful results of the main tools name the most likely next call, read from the session's state (connected, working schema discovered, ontology active and enriched): a dict result carries `next_steps`, a list of `{"tool", "arguments", "why"}`, most likely first; a text result ends with a "Next step" section. Placeholders such as `<the user's question>` mark arguments the caller fills in. Error results carry no next steps -- they say how to recover.

| After | Most likely next |
|-------|------------------|
| `list_databases` | `connect_database` (with `database` when several are configured) |
| `connect_database`, `discover_schema` | `discover_schema` → `generate_ontology` → `graphrag_query_context`, whichever is not done yet |
| `generate_ontology`, `load_my_ontology`, `apply_semantic_names` | `graphrag_query_context` once GraphRAG is ready (otherwise `get_table_details`), then `execute_sql_query`; optionally `suggest_semantic_names` (generated ontology, not yet enriched) and `validate_relationship` |
| `suggest_semantic_names` | `apply_semantic_names` |
| `validate_relationship` | questions; or `graphrag_find_join_path` when refuted |
| `confirm_join`, `review_ontology` | questions |
| `graphrag_query_context`, `graphrag_find_join_path`, `plan_composite_query`, `reachable_from`, `measurable_from` | `execute_sql_query` |
| `execute_sql_query` | nothing -- the result is the answer; chart it only when the user asks, with `generate_chart(result_id=...)` |

## The `connection` Argument

Every tool accepts one optional argument that is not repeated in the tables below:

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `connection` | string | No | The connection handle returned by `connect_database`, e.g. `ob_k2m9qa` |

**Why it exists.** The server keeps state between calls: the connection, the current schema, and above all the ontology a user works with. Clients on MCP protocol versions up to 2025-11-25 are recognised by their transport session and never need the handle. The 2026-07-28 revision removed transport sessions, and its answer for servers with state is a server-minted handle passed as an ordinary tool argument. This is that handle.

**How a call finds its session**, in order:

1. The `connection` handle, if given. A handle that names no live session is an error (`unknown_connection`); it never falls back to somebody else's session.
2. The MCP transport session, if the client has one.
3. The only live session that was itself opened without a transport session, if there is exactly one. This forgives a model that drops its handle on a single-user server. A session that belongs to a transport session is never a candidate: its client identifies itself on every request, so a caller who does not cannot be that client. With several candidates it would be a guess, so the call fails with `session_required` and says to pass `connection`. The first time the rule places a caller, the server logs a warning. **If several people share the server, set `SESSIONLESS_FALLBACK=none`**: otherwise a client that calls a tool before `connect_database`, without a handle, lands in the one other user's session.

**What a handle separates.** Each handle is a user session of its own: current schema, active or custom-loaded ontology, applied semantic names and the OBQC validator are private to it. Sessions on the same database share what describes the database: the connection, the schema cache and the GraphRAG index. A handle is an address, not a secret -- it does not authenticate anyone.

**When it is echoed.** `connect_database` always states the handle. Other tools repeat it (`"connection"` in dict results, a trailing `[connection: ...]` in text results) only for a caller that has no transport session or passed a handle itself. Handles expire with their session after `SESSION_IDLE_TIMEOUT_SECONDS` of inactivity.

---

## Tool Reference

### 1. connect_database

Connect to one of the databases the server is configured for, by name. Credentials stay in the server's environment.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `database` | string | No | Name of a configured database (see [Named Databases](configuration.md#named-databases)), e.g. `finance-2025`. Case, spaces, dashes and underscores are ignored |
| `db_type` | string | No | Alternatively, a database type configured without a name: `postgresql`, `mysql`, `snowflake`, `clickhouse`, `dremio`, `bigquery`, `duckdb`, `databricks` |

With neither, the only configured database is used; with several configured, the call fails and lists their names.

**Returns:** Connection status message, naming the connection's **working schema** (see [Working schema](configuration.md#working-schema)) and ending with the connection handle of the session (see [The `connection` Argument](#the-connection-argument)). If a previous workspace exists for this connection, includes a workspace summary with available artifacts.

**Key Features:**
- Credentials are read from environment variables (e.g., `POSTGRES_HOST`, `SNOWFLAKE_ACCOUNT`), not passed as parameters
- Automatically detects existing workspaces from prior sessions
- Clears session state when switching to a different database connection
- Generates a connection fingerprint for workspace scoping
- A caller with neither a transport session nor a handle gets a new session; passing an existing handle reconnects that session instead

**Environment Variables by Database:**

| Database | Required Variables |
|----------|-------------------|
| PostgreSQL | `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DATABASE`, `POSTGRES_USERNAME`, `POSTGRES_PASSWORD` |
| MySQL | `MYSQL_HOST`, `MYSQL_DATABASE`, `MYSQL_USERNAME`, `MYSQL_PASSWORD` |
| Snowflake | `SNOWFLAKE_ACCOUNT`, `SNOWFLAKE_USERNAME`, `SNOWFLAKE_PASSWORD`, `SNOWFLAKE_WAREHOUSE`, `SNOWFLAKE_DATABASE` |
| ClickHouse | `CLICKHOUSE_HOST`, `CLICKHOUSE_DATABASE` |
| Dremio | `DREMIO_URI` + `DREMIO_PAT` (preferred), or `DREMIO_HOST` + `DREMIO_PORT` + `DREMIO_USERNAME` + `DREMIO_PASSWORD` |
| BigQuery | `BIGQUERY_PROJECT_ID` |
| DuckDB | None required (defaults to in-memory); optional: `DUCKDB_DATABASE_PATH`, `MOTHERDUCK_TOKEN` |
| Databricks | `DATABRICKS_SERVER_HOSTNAME`, `DATABRICKS_HTTP_PATH`, `DATABRICKS_ACCESS_TOKEN` |

---

### 2. list_databases

List the databases the server can connect to. Call it when the user names a database or does not say which one. Needs no connection.

**Parameters:** none.

**Returns:** `databases`: one entry per configured database with `name`, `type`, `description` (if set) and its target where the type has one (`catalog`, `schema`, `database`, `project_id`, `dataset`). Hosts, users, tokens and passwords are never included.

---

### 3. list_schemas

List available schemas from the connected database.

**Parameters:** None

**Returns:** Array of schema name strings.

**Key Features:**
- Requires `connect_database` to be called first
- Useful for multi-schema databases to identify which schema to analyze

---

### 4. reset_cache

Clear cached schema and/or ontology data to force re-analysis.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `cache_type` | string | No | `null` | Type of cache to reset: `"schema"`, `"ontology"`, or `"all"`. Omitting it (null) is treated as `"all"`. |

**Returns:** Dictionary with `status`, `cleared_caches` (list of cleared types), `message`, and `next_steps`.

**Key Features:**
- Resetting `schema` clears cached table metadata, schema file, and R2RML file references
- Resetting `ontology` clears the ontology file, loaded ontology content, and OBQC validator
- Use this when the database schema has changed and you need fresh analysis

---

### 5. discover_schema

Analyze database schema and return table metadata with relationships. Automatically generates W3C R2RML mappings and triggers GraphRAG initialization in the background.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `schema_name` | string | No | Default schema | Schema to analyze |
| `lightweight` | boolean | No | `true` | If true, return minimal data (table names, FK relationships, fan-trap warnings). If false, return full schema with all column details. |

**Returns:** Dictionary containing:
- `table_count` -- number of tables found
- `tables` -- table summaries (lightweight) or full details
- `relationships` -- foreign key relationships between tables
- `fan_trap_warnings` -- tables with multiple FK relationships (potential data multiplication risk)
- `near_copies` -- pairs of tables with nearly the same columns, such as a current table and its archive, with the columns only one side has and the row counts when known (see [Near-copies](#near-copies)); closest first, at most 25, with `near_copies_omitted` counting the rest
- `table_families` -- copies of the schema kept under table-name prefixes (`OLD_`/`NEW_`, `EU_`/`US_`): each family's tables and the names copied between them, at most 10 families per group with `more_families` counting the rest, and `table_families_note` (see [Table families](#table-families))
- `bridge_tables` -- tables that only link others, many to many (`student_courses` between `students` and `courses`), each with the tables it connects and whether each pair of linked rows appears at most once (`pairs_unique`: its primary key is exactly the columns of its two foreign keys); at most 25, with `more_bridge_tables` counting the rest, and `bridge_tables_note` (see [Bridge tables](#bridge-tables))
- `personal_data` -- the columns whose names say they hold personal data, by table, each with its kind (`{"customers": {"email": "email", "name": "name"}}`); at most 25 tables, with `more_personal_data_tables` counting the rest, and `personal_data_note` (see [Personal data](#personal-data))
- `schema_file` -- path to saved schema JSON (full mode)
- `r2rml_file` -- path to generated R2RML mapping (full mode)
- `next_step` -- recommended next tool to call

**Key Features:**
- Requires `connect_database` first
- Results are cached for the session -- calling again returns cached data immediately
- Lightweight mode (default) saves significant tokens by returning only table names and relationships
- Use `get_table_details` to drill into specific tables after lightweight analysis
- Automatically generates R2RML mappings in full mode
- Auto-initializes GraphRAG in the background (configurable via `AUTO_GRAPHRAG` env var)
- Detects fan-trap risks: tables connecting to multiple other tables via foreign keys
- Samples text and integer columns with date-like names (one small query per table that has one) and records how they write dates, as `date_format` -- see [Date formats](obqc.md#date-formats-warning). Set `OBA_INFER_DATE_FORMATS=false` to skip it
- Names near-copies among the tables it found and every table discovered earlier on the connection, so a copy in another schema (staging beside production) is found too
- Groups prefixed copies of the schema into table families (see [Table families](#table-families))
- Tags columns whose names say they hold personal data (see [Personal data](#personal-data))
- Names bridge tables (see [Bridge tables](#bridge-tables))

#### Near-copies

Warehouses keep several tables of one shape: a current table and its archive, yearly or backup copies, the same feed loaded into staging and production. A search returns whichever scores highest, and a query on the wrong copy runs and returns plausible rows that are not the answer. So `discover_schema`, `get_table_details` and `graphrag_query_context` name each table's near-copies, with the columns only one side has, for the model to check which one the question means.

Two tables are near-copies when, comparing column names without case and leaving out bookkeeping columns -- generic ids (`id`, `uuid`), audit and load stamps (`created_at`, `updated_by`, `last_modified`, `_loaded_at`, `etl_*`), versions and tenancy (`tenant_id`) -- they share at least 3 columns, and either half of all their columns or four fifths of the narrower table's while the wider has at most twice as many. Unrelated tables share bookkeeping columns as much as copies do, so they are no evidence; a table with fewer than 3 other columns is nobody's near-copy. Neither is a lookup table whose few columns were copied into a wide fact table. `shared_columns` counts every column both have. Names only: no query runs.

Closest first means the larger share of the compared columns, then more of them, then by name. A date-sharded export (`events_20240101`, `events_20240102`, ...) is thousands of tables of one shape and millions of pairs: `discover_schema` counts them all in `near_copies_omitted` but builds only the 25 it lists.

#### Bridge tables

`student_courses(student_id, course_id)` holds nothing of its own: it says which students take which courses. A table is a *bridge* when it has at least two foreign keys and every column belongs to one of them, apart from a surrogate key and bookkeeping columns (`id`, `created_at`, `etl_batch_id`). One linking a table to itself counts (`also_bought(product_id, also_product_id)`); one holding something of its own (`enrollments` with a `grade`) does not. `discover_schema` lists them by declared keys; the ontology records each one's linked tables as `oba:bridgeBetween`, by declared keys and those inferred from column names.

A join through a bridge repeats each row of either side once per row it is linked to, so a total over one side is right per key of the other side and inflated without it. OBQC allows the first (see [Grouped so that nothing repeats](obqc.md#fan-trap-detection-error--warning)) and, for the second, names the bridge's own column to group by (`GROUP BY student_courses.course_id`, right however `courses` is joined) -- or, when no grouping helps, says to aggregate first: when the bridge's key is not exactly the pair (no primary key, a surrogate `id`, a key longer than the pair such as `(student_id, course_id, version)`, or a third table's key beside it), or the join does not compare the measured table's key to it in full (another key to the same table, an `OR`). The idea follows NVIDIA Auto Ontology's bridge tables, which ask a model to write the join; here the join is the foreign keys.

#### Personal data

A column named for a kind of personal data -- `email`, `customer_phone`, `date_of_birth`, `billing_address` -- is tagged with that kind: `discover_schema` lists them, `get_table_details` marks each column with `personal_data`, the ontology records it as `oba:personalData`, and `execute_sql_query` warns when a result includes one (see [Personal data in the result](obqc.md#personal-data-in-the-result-warning)). The kinds are `email`, `phone`, `name`, `address`, `birth_date`, `government_id`, `payment_card`, `bank_account`, `credential`, `biometric`, `network_id`, `location`, `personal_attribute` and `financial`.

The whole column name has to be the field, after optional words saying whose or which it is (`customer_`, `billing_`, `primary_`): `email_verified`, `has_email` and `email_count` are about an email, not one, and a boolean is a flag. Some fields are personal in any table (`email`, `first_name`, `ssn`, `iban`, `password_hash`); others only where the column or its table names a person: `address` in `customers` or as `shipping_address`, not in `stores`; `salary` in `employees`, not in `job_postings`; and a bare `name` only in a table of people (`customers.name`, not `customer_segments.name`) or after a person (`guest_name`). Names and types only: no value is read, so a column whose name says nothing (`contact`, `c7`) is not tagged. To correct the tags, add or remove `oba:personalData` in an ontology and load it with `load_my_ontology`; `OBA_DETECT_PERSONAL_DATA=false` tags nothing and warns of nothing. The idea follows NVIDIA Auto Ontology's PII rules, which hand the columns they cannot decide to a model; these leave them untagged.

#### Table families

A database may keep its schema several times under table-name prefixes: a migration's `OLD_ROOMS` beside `NEW_ROOMS` and `OLD_BUILDING` beside `NEW_BUILDING`, regional `EU_ORDERS` beside `US_ORDERS`. Each prefix is a *family*. A join from one family into another's copy -- `OLD_ROOMS` to `NEW_BUILDING` on `building_id` -- runs, and pairs rows of two datasets: ids renumbered in the migration match the wrong building, or none.

Two prefixes are families of one schema when, in one schema, at least three tables of the same name under both have nearly the same columns (Jaccard >= 0.8, column names compared without the prefix), a foreign key declared under both prefixes counting as one more and lowering the bar for the tables at its ends to 0.5. History tables (`*_HIST`) are no copies. A confirmed family is every table of the schema with its prefix; prefixes confirmed with one another (`V1_`, `V2_`, `V3_`) are listed as one group. The prefix is the name's first word; a name of one word has none. Names, columns and declared keys only: no query runs. The idea follows NVIDIA Auto Ontology's term families.

What they change:

- Relationships inferred from column names never point into another family's copy: in `OLD_ROOMS`, `building_id` names `OLD_BUILDING`. A column naming a table behind a prefix finds it too (`customer_id` in `FACT_SALES` names `DIM_CUSTOMER`), unless it could be either of several copies, it is the table's own name (`customer_id` in a keyless `OLD_CUSTOMER` is its own key, not `NEW_CUSTOMER`'s), or the prefix is itself a table's name (`order_items` is no `items` table)
- `generate_ontology` records each member's family as `oba:tableFamily`
- OBQC warns when a join crosses into another family's copy of a table -- see [Joins into another copy](obqc.md#joins-into-another-copy-warning)

---

### 6. get_table_details

Get detailed metadata for a single table, including all columns, data types, keys, and constraints.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `table_name` | string | Yes | Name of the table to analyze |
| `schema_name` | string | No | Schema containing the table |

**Returns:** Dictionary containing:
- `columns` -- array of column details (name, data type, nullability, key status, comments, `personal_data` where its name says it holds personal data (see [Personal data](#personal-data)), and `date_format` where a text or integer column stores dates, e.g. `%Y%m%d` for `'20150601'`)
- `primary_keys` -- list of primary key columns
- `foreign_keys` -- list of foreign key relationships
- `row_count` -- approximate row count
- `comment` -- table-level comment if available
- `near_copies` -- up to three tables with nearly the same columns, closest first, with the columns only one side has (see [Near-copies](#near-copies))

**Key Features:**
- Requires `connect_database` first
- Ideal companion to lightweight `discover_schema` -- get full details for specific tables only
- Returns foreign key targets with referenced table and column names

---

### 7. generate_ontology

Generate an RDF/OWL ontology from the database schema with `oba:` (OrionBelt Analytics) namespace annotations that link ontology classes directly to SQL tables and columns.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `schema_name` | string | No | Last analyzed schema | Schema to generate ontology for |
| `schema_info` | string | No | None | Pre-analyzed schema JSON (usually not needed -- uses cached schema automatically) |
| `base_uri` | string | No | `"http://example.com/ontology/"` | Base URI for the ontology namespace |
| `auto_persist` | boolean | No | `true` | Automatically store in Oxigraph RDF database |
| `graph_uri` | string | No | Auto-generated | Custom named graph URI for RDF storage |

**Returns:** Status message with ontology file path, table count, and (if auto-persisted) triple count and graph URI.

**Key Features:**
- Automatically uses cached schema from `discover_schema` -- no need to pass schema data
- Returns cached result if ontology was already generated this session
- Generates OWL classes for tables with `oba:tableName`, `oba:primaryKey` annotations
- Generates OWL ObjectProperties for relationships with `oba:sqlJoinCondition`
- Generates OWL DatatypeProperties for columns with `oba:columnName`, `oba:sqlDataType`
- Auto-persists to Oxigraph RDF store for SPARQL querying (when `auto_persist` is true)
- Analyzes generated names and reports how many may need semantic review
- With `AUTO_VALIDATE_RELATIONSHIPS=true`, checks every relationship inferred from column names against the data, as `validate_relationship` does, and reports the verdicts; confirmed ones then block fan-traps like declared keys. Relationships that already have a verdict are not measured again. This also covers a cached ontology (it is returned with the verdicts added) and one generated in the background with `AUTO_ONTOLOGY`
- With `OBA_DISCOVER_JOINS_BY_DATA=true`, looks in the data for joins that column names do not say (see [Joins found in the data](#joins-found-in-the-data)), and reports what it found
- Saves ontology as `.ttl` (Turtle) file in connection-scoped output directory

#### Joins found in the data

Relationships are inferred from names: `customer_id` names `customers`. `orders.cust`, `tickets.owner_ref` or `purchases.vendor` name no table, and nothing linked them. With `OBA_DISCOVER_JOINS_BY_DATA=true`, `generate_ontology` checks each column that looks like a reference and is linked by no declared key or name against the one-column keys of the other tables (a primary key, or an `id` without one) of the same kind of type.

**Names choose what is checked, and rank; they never link.** A column is checked when it ends in a key word (`_id`, `_ref`, `_no`, `_code`, `_key`, ...) or a word of it names another table, in three steps:

1. *Abbreviations of the schema's own table words*: `cust` is the start of `customer`, and `cstmr` and `acct` keep the letters of `customer` and `account` in order (from four letters).
2. *Otherwise, the English words it may stand for*, from wordfreq's list of the 40,000 most frequent (shipped with OBA already): the word itself when it is one (`vendor`), then up to five words it abbreviates, most frequent first (`vndr`: vendor; `mgr`: manager; `pmt`: parliament, payment, ...). One that is a table's own word names that table, with no model: `mgr_id` names `managers`.
3. *Otherwise, what those words mean*, with the embedding model GraphRAG already runs: `vndr` read as vendor means `suppliers`, `cust` read as customer means `clients` -- the best table over the readings (a rarer reading counting 5% less per place) must reach a similarity of 0.5 and lead every other table by 0.15, so `buyer` (customers 0.48, products 0.46) stays unresolved. Only when GraphRAG has the model loaded and it is not the TF-IDF fallback; discovery never loads one. The model is asked about the English words, not the abbreviation: it knows meaning, not spelling. On a schema whose tables are named apart from the obvious words (`clients`, `staff`, `items`), all-MiniLM-L6-v2 placed 6 of 15 abbreviations asked directly and 11 asked through their expansions. With the thresholds, of 20 test columns 14 were named right, 2 left unnamed for want of a clear lead (`prod` for items, `emp` for staff), 4 rightly left unnamed (`txn`, `addr`, `buyer`, `parent_ref`), and none named wrong.

**The data links.** It samples up to 1,000 rows of each table with a candidate (up to 100 distinct values per column) and asks each candidate key how many of them it holds, one small lookup per key, at most 300 per run. A key that holds nine in ten of the values, if it is the only one, is checked on all rows as `validate_relationship` checks one, and the join is linked only when that confirms it: it carries the verdict, so OBQC treats it like a checked key (`oba:inferencePattern "data_containment"`). Values alone are weak evidence:

- a column whose values are all shorter than three characters is not checked, and a table's own key is never a match;
- numbers (digits stored as text too) link by themselves only when a word of the column names the table: from dense surrogate ids they coincide with every such key -- `parent_ref` 500..899 sits in any `id` running to 3,000, and all rows confirm it. Distinctive values (`C-0001`, a UUID) link alone;
- a column whose lookups the limit cut short is linked to nothing, and one with a lookup that failed is only offered to confirm: the key that failed may hold its values too.

Integer columns are sampled as text, cast in SQL, so a `DECIMAL(20,0)` key reaches the lookup whole rather than as the float a driver makes of it. Discovery holds the connection's query lock while it runs, as every other query does.

What the data cannot settle -- several keys holding the values, or numbers only an unnamed key holds -- is listed under **JOINS TO CONFIRM** with the keys, likeliest first (named by a word, an abbreviation, a synonym with its score, then by share), for the agent or the user to pick one with [`confirm_join`](#12-confirm_join). A sample one key held but all rows did not is reported, not linked. Discovery runs when an ontology is built, also in the background, not on one returned from cache; joins confirmed with `confirm_join` are added back to every regenerated ontology. On BigQuery the samples are billed for the columns scanned. The idea follows NVIDIA Auto Ontology, which asks a model inside its server to pick among the keys that hold a column's values; here the client's model does, or a person.

---

### 8. suggest_semantic_names

Extract and analyze names from a generated ontology to identify abbreviations, cryptic identifiers, and names that would benefit from human-readable alternatives.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `ontology_file` | string | No | Ontology filename (auto-detected from session if not provided) |

**Returns:** Dictionary containing:
- `classes_for_review` -- table-level names that appear cryptic
- `properties_for_review` -- column-level names needing improvement
- `relationships_for_review` -- relationship names to clarify
- `summary` -- counts of items needing review
- `instructions` -- guidance on how to provide better names

**Key Features:**
- Uses the cached ontology from `generate_ontology` automatically
- Identifies abbreviated names (e.g., `acctbal` -> `AccountBalance`)
- Provides the foundation for the `apply_semantic_names` step
- Does not modify the ontology -- only extracts names for review
- When the client advertises a model to sample from (and `SEMANTIC_NAMING_MODE` is not `review`), the response also pre-fills a `suggestions` dict via the host LLM, ready to pass straight to `apply_semantic_names`

---

### 9. apply_semantic_names

Apply LLM-suggested semantic name improvements to an existing ontology, replacing cryptic identifiers with business-friendly labels.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `suggestions` | string | Yes | -- | JSON object with `classes`, `properties`, and/or `relationships` arrays |
| `ontology_file` | string | No | Auto-detected | Ontology filename to update |
| `save_to_file` | boolean | No | `true` | Whether to save the updated ontology |

The `suggestions` parameter expects a JSON structure like:

```json
{
  "classes": [
    {
      "original_name": "acctbal",
      "suggested_name": "AccountBalance",
      "description": "Account balance records"
    }
  ],
  "properties": [
    {
      "original_name": "bankid",
      "table_name": "acctbal",
      "suggested_name": "Bank Identifier"
    }
  ],
  "relationships": [
    {
      "original_name": "acctbal_to_banks",
      "suggested_name": "Account Bank Relationship"
    }
  ]
}
```

**Returns:** Status message confirming applied changes.

**Key Features:**
- Updates `rdfs:label` annotations on OWL classes, properties, and relationships
- Optionally re-persists updated ontology to Oxigraph RDF store
- Saves updated `.ttl` file to the connection-scoped output directory

---

### 10. load_my_ontology

Load a custom `.ttl` (Turtle) ontology, either from inline content or from the import folder, bypassing the automated generation pipeline.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `import_folder` | string | No | `"./import"` | Path to the folder containing `.ttl` files (used only when `ontology_content` is not provided) |
| `auto_persist` | boolean | No | `true` | Store in Oxigraph RDF database |
| `graph_uri` | string | No | Auto-generated | Custom graph URI for RDF storage |
| `ontology_content` | string | No | None | TTL content passed directly (e.g. a `.ttl` file dropped into the chat) |
| `file_name` | string | No | None | Original file name to associate with `ontology_content` |

**Returns:** Dictionary with ontology information including class count, property count, storage status, `activated`, `oba_requirements` (counts of mapped tables, columns and joins, and the annotations expected) and, when available, `shacl` (conformance to the OBA shapes, advisory).

**Requirements:** the file must be valid Turtle. To become the active ontology for OBQC and join discovery it must also map tables and columns with `oba:` annotations (namespace `https://ralforion.com/ns/oba#`); see [OBQC requirements](obqc.md#requirements-for-obqc). Otherwise it is loaded for SPARQL only and the active ontology is left in place.

**Key Features:**
- Accepts inline TTL via `ontology_content`, or reads the newest `.ttl` file in `import_folder` when no content is passed
- Enables OBQC (Ontology-Based Query Check) validation for subsequent SQL queries
- Its relationships extend GraphRAG join discovery for this session only
- Useful for loading externally curated or hand-crafted ontologies
- Supports the same auto-persist workflow as `generate_ontology`

---

### 11. validate_relationship

Check a relationship the ontology states -- declared, inferred from column names, or from an uploaded ontology -- against the data, and record the verdict.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `from_table` | string | Yes | Table holding the key column |
| `column` | string | Yes | The key column |
| `to_table` | string | No | The referenced table; needed only if the column references several |

**What it measures**, with two read-only queries: how many non-null values of the key column exist in the referenced column, and whether that column is unique. Both tables are scanned.

| Verdict | Meaning |
|---------|---------|
| `confirmed` | At least 99% of non-null keys match: treat it as a key |
| `partial` | At least 90% match; joins drop the rest |
| `refuted` | Fewer match: probably not a relationship |
| `target_not_unique` | The referenced column repeats values, so the join multiplies rows |
| `no_data` | The key column holds no values |

**Where it is recorded:** on the relationship in the active ontology (a new version, generated or uploaded), with `oba:validationStatus`, `oba:validationMatchRatio`, `oba:validationCheckedRows` and `oba:validationCheckedAt`; in the RDF store; and in the workspace, so a regenerated ontology gets it back. `graphrag_find_join_path` shows each join's verdict, and warns about refuted, partial or non-unique ones. With `AUTO_VALIDATE_RELATIONSHIPS=true`, `generate_ontology` runs this check on every inferred relationship itself.

**Returns:** the verdict with its counts, the two queries run, and where it was recorded.

---

### 12. confirm_join

Link a column to another table's key in the ontology, once the data confirms it. For a column `generate_ontology` lists under JOINS TO CONFIRM (see [Joins found in the data](#joins-found-in-the-data)) -- several keys hold its values, or numbers only one unnamed key holds, so the data cannot choose -- or for any reference the ontology misses.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `table` | string | Yes | Table holding the column |
| `column` | string | Yes | The column |
| `target_table` | string | Yes | The table it references |
| `target_column` | string | No | The referenced column; by default the target's one-column primary key, or its `id` |
| `schema_name` | string | No | The tables' schema, when two schemas hold them |

**What it does:** checks the join on all rows, with the two queries `validate_relationship` runs. Only a `confirmed` join is added: an inferred relationship (`oba:inferencePattern "confirmed_join"`) carrying its verdict, so `execute_sql_query` treats it like a checked key. The ontology is saved as a new version and refreshed in the RDF store, and the join is kept in the workspace, so every regenerated ontology has it again -- ahead of any guess names make for the same column (`buyer_id` naming a `buyers` table, while holding products' ids), behind only a key the database declares. A join the data does not confirm is reported with its verdict and not added. A column that already references a table is refused (`validate_relationship` checks it), and so is a column joined to its own table's key. The relationship links the classes as the active ontology names them, so it works on an uploaded ontology whose class names follow its own scheme.

**Returns:** `linked`, the verdict (`status`, `meaning`, `match_ratio`, `checked_rows`, `matched_rows`), and the new ontology file when linked.

---

### 13. review_ontology

Record what a person checked. A generated ontology is a draft: its tables, columns and relationships come from the catalog and from inference. Mark an element `reviewed` (checked and kept) or `rejected` (wrong), or `draft` to take a review back.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `items` | list | No | Each `{table, column?, to_table?, to_column?, schema_name?, to_schema?, status?, note?}`: a table is `{table}`, a column `{table, column}`, a relationship `{table, column, to_table}`. A composite key names all its columns, comma-separated, and `to_column` the columns they reference in the same order; `to_column`, `schema_name` and `to_schema` choose when several elements match. `status` is `reviewed` (default), `rejected` or `draft`. Up to 500 |
| `reviewer` | string | No | Who reviewed them, stored as given |

Without `items` it lists what there is to review: every relationship (`schema_name`, `table`, `column`, `to_schema`, `to_table`, `to_column`, ready to pass back as an item) with where it comes from (declared, or inferred and how), its latest check on the data (`validate_relationship`) and its review status, unreviewed ones first, and how many tables, columns and relationships are reviewed, rejected or still drafts.

**What it changes:**
- `execute_sql_query` treats a reviewed relationship as a firm key, like a declared one: a fan-trap across it blocks rather than warns (see [OBQC](obqc.md#declared-checked-or-guessed-relationships)). A rejected relationship is no join, as a refuted one is.
- `suggest_semantic_names` no longer flags a reviewed element's name, and `apply_semantic_names` leaves it as it is, saying so.
- Reviews are recorded in the ontology as `oba:reviewStatus`, `oba:reviewedAt`, `oba:reviewNote` and `oba:reviewedBy` (a new version, refreshed in the RDF store), and kept in the workspace, so a regenerated ontology gets them back -- each on the element it was given for. A relationship is its schema-qualified tables and each pair of key column and referenced column: reviewing `orders.customer_id -> main.customers.id` says nothing about `customer_id` guessed onto `customers.legacy_id`, a key moved to `archive.customers`, or a composite key whose columns are paired the other way round.
- A reviewed element keeps the name and description it had when reviewed, also when regenerated: a name applied with `apply_semantic_names` and then reviewed comes back with the review. Set it to `draft` to rename it.

**Returns:** `marked` (each element, its kind and status), `not_found`, `ambiguous` (an item matching several elements, with them -- nothing is marked for it), `invalid`, the counts per status, and the new ontology file.

The idea follows NVIDIA Auto Ontology's certification, where experts mark elements as reviewed.

---

### 14. download_artifact

Download a generated artifact -- the ontology or the R2RML mapping -- as a Turtle (`.ttl`) file with its full content.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `artifact_type` | string | Yes | -- | `"ontology"` or `"r2rml"` |
| `schema_name` | string | No | Last analyzed schema | Schema the artifact belongs to |
| `source` | string | No | `"rdf"` | Where to read the ontology from: `"rdf"` (Oxigraph store) or `"file"` (tmp folder). Applies to ontologies only; R2RML is always read from file. |

**Returns:** Dictionary containing:
- `success` -- boolean result
- `content` -- the artifact's full TTL text
- `file_path` / `file_name` / `file_size` -- saved file location and size
- `source` -- where the ontology was read from (`"rdf"` or `"file"`; ontology only)
- `triple_count`, `graph_uri` -- included when exporting an ontology from the RDF store
- `base_iri`, `schema_name`, `usage_examples` -- included for R2RML downloads
- On failure: `error`, `error_type`, and (often) a `hint`

**Key Features:**
- Use `artifact_type="ontology"` to retrieve the generated/loaded ontology (replaces the older standalone download tool)
- Use `artifact_type="r2rml"` to retrieve the W3C R2RML mapping generated by `discover_schema`
- Ontology source defaults to the RDF store; fall back to `source="file"` if the store export fails
- Intended for backups, version control, and importing into external RDF tooling (Protégé, Ontop, D2RQ)

---

### 15. sample_table_data

Safely sample rows from a specific table for data exploration and quality assessment.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `table_name` | string | Yes | -- | Name of the table to sample |
| `schema_name` | string | No | Default schema | Schema containing the table |
| `limit` | integer | No | `10` | Maximum rows to return (max: 100) |

**Returns:** Array of row dictionaries.

**Key Features:**
- Requires `connect_database` first
- Enforces a maximum of 100 rows for safety
- Invalid or out-of-range limits are silently corrected to 10
- Useful for understanding data format before writing queries

---

### 16. execute_sql_query

Execute a SQL query with built-in validation, fan-trap protection, and automatic GraphRAG context enrichment.

> **Note:** There is no separate validation tool. `execute_sql_query` runs structural validation, SQL-injection checks, and ontology-aware semantic checks (OBQC, including fan-trap detection) automatically before executing. Queries that fail validation are rejected with `error`, `error_type`, `warnings`, and `suggestions` fields rather than being run.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `sql_query` | string | Yes | -- | SQL SELECT statement with fully qualified identifiers (`schema.table.column`) |
| `limit` | integer | No | `1000` | Maximum rows to return (max: 5,000) |
| `checklist_completed` | boolean | No | `false` | Confirmation that the pre-execution checklist has been completed |
| `query_intent` | string | No | Auto-extracted | Natural language description of what the query aims to retrieve |
| `allow_fan_out` | boolean | No | `false` | Execute even when OBQC detects a fan-trap. The finding is still reported, as a warning rather than a blocking error. |

**Returns:** Dictionary containing:
- `success` -- boolean execution result
- `columns` -- array of column names
- `data` -- array of result rows, one object per row
- `row_count` -- number of rows returned
- `result_id` -- present when the query returned rows, e.g. `qr_3fa91c0e`. The session keeps the rows under it, so `generate_chart(result_id=...)` charts them without the rows being sent back
- `execution_time_ms` -- query execution time in milliseconds
- `obqc_fan_trap` -- `{evaluated, detected, blocking, findings}`, present on every response. `evaluated: false` means the rules never ran (no ontology loaded, or the request failed before validation) -- treat that as unknown, not as clean. A finding may carry `example`, a sketch of the query to write instead (see [Sketches of the fix](obqc.md#sketches-of-the-fix)).

**Key Features:**
- Requires `connect_database` first
- **Pre-execution checklist must be confirmed** (`checklist_completed: true`) or the query is rejected
- Read-only enforcement -- only SELECT statements and schema introspection queries are allowed. A SELECT is refused if it locks rows (`FOR UPDATE`), writes with `SELECT ... INTO`, or calls a function that changes state, waits, or reads files or other systems (`setval`, `pg_sleep`, `read_csv`, `dblink`, ClickHouse's `url()` ...), and on Snowflake if it takes a sequence's `NEXTVAL`. On DuckDB a query may name only tables and views in the catalog (`FROM 'data.csv'` or `FROM data.csv` are refused). `EXPLAIN` is allowed for such a read, `EXPLAIN ANALYZE` is not: it runs the statement. A query the SQL parser cannot read is refused, since none of these checks could run on it. On PostgreSQL and MySQL the query also runs in a read-only transaction
- SQL injection prevention
- Query timeout protection
- Result size capped at 5,000 rows
- Automatically retrieves GraphRAG context for relevant tables when available
- Fan-trap detection **blocks** queries whose aggregates read across a 1:many join (a single such join is enough); `allow_fan_out: true` runs one anyway
- `query_intent` enables better GraphRAG context retrieval; if omitted, intent is auto-extracted from the SQL

---

### 17. generate_chart

Generate interactive Plotly charts rendered via MCP Apps, or export as static PNG images.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `chart_type` | string | Yes | -- | Chart type: `bar`, `line`, `scatter`, or `heatmap` |
| `x_column` | string | Yes | -- | Column name for the X-axis |
| `result_id` | string | One of these two | None | The `result_id` of an `execute_sql_query` result in this session. The server reads its rows, so they are not copied into the call. |
| `data_source` | array | One of these two | None | Rows to chart instead, for rows that did not come from a query: a JSON array of objects, e.g., `[{"name": "A", "value": 10}]`. Pass as an array, not a string. |
| `y_column` | string or array | No | None | Column name(s) for the Y-axis. Pass an array for multi-series charts. |
| `color_column` | string | No | None | Column for grouping/coloring. For heatmaps: the numeric value column for color intensity. |
| `title` | string | No | None | Chart title |
| `chart_style` | string | No | `"grouped"` | Layout style for bar charts: `stacked` or `grouped` |
| `sort_by` | string | No | None | Column to sort by (auto-sorted per chart type if omitted) |
| `sort_order` | string | No | None | Sort direction: `ascending` or `descending` |
| `output_format` | string | No | `"interactive"` | `"interactive"` (renders via MCP Apps) or `"image"` (saves PNG file) |

**Returns:**
- Interactive mode: `"Chart generated: ui://orionbelt/chart/<uuid>"` -- the chart is registered as a dynamic MCP Apps resource
- Image mode: `"Chart saved to: <file_path>"` -- path to the saved PNG file

Pass `result_id` or `data_source`, not both. A session keeps up to ten recent query results, fewer when they are large; an ID it no longer holds is refused with a message to run the query again. Results belong to the session that ran the query and are kept across a change of connection.

**Key Features:**
- Interactive charts are rendered via FastMCP Apps as self-contained HTML with Plotly.js; they are responsive and size to their container (no width/height parameters)
- PNG export uses Kaleido for server-side rendering at a fixed 800x600
- Supports multi-series Y-axis by passing an array of column names
- Heatmap charts use `x_column` for X-axis, `y_column` for Y-axis, and `color_column` for cell values
- Heatmap axes are sorted by ordinal order for weekdays and time-of-day categories
- Charts are saved to the connection-scoped output directory

---

### 18. cleanup_workspace

Delete all workspace files for the current database connection and clear session state. The database connection remains active.

**Parameters:** None

**Returns:** Markdown-formatted summary of what was removed, or a note that the cleanup was cancelled and nothing was deleted.

**Key Features:**
- Removes the workspace directory (`tmp/{connection_id}/`), Oxigraph RDF store, and ChromaDB vector store
- Clears all in-memory session state (schema cache, ontology, GraphRAG, RDF store)
- Database connection stays active -- call `discover_schema()` to start fresh
- Scoped to the current connection's workspace. That workspace is shared: every session on the same database loses the schema cache, GraphRAG index and RDF store too, and restores nothing on its next connect. Other connections are untouched

**Confirmation.** A client that can render an elicitation *form* is asked to confirm first, with a checkbox the user has to tick. A client offering only URL elicitation is not asked, because it cannot render the form. The approval names one connection: if the session connects to a different database while the question is open, or while the cleanup waits its turn for that connection's writer lock, nothing is deleted and the response says so. Declining, dismissing the question, or accepting without ticking the box all cancel the cleanup. On MCP 2026-07-28 the question travels as a multi round-trip request (the tool returns it and is called again with the answer); on earlier revisions the tool waits for the answer. The question is asked before the connection's writer lock is taken, so a slow answer holds nobody up. A client that cannot be asked is not asked, and the cleanup proceeds as it always did.

---

### 19. save_semantic_model

Save a semantic model definition (e.g., OBML YAML) to the workspace for reuse across sessions.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `model_yaml` | string | Yes | -- | The model definition in YAML format |
| `model_name` | string | Yes | -- | Name to identify this model (e.g., "sales_analytics") |
| `schema_name` | string | No | Auto-detected | Database schema this model is based on |

**Returns:** Dictionary with `success`, `model_name`, `schema_name`, `file`, and `message`.

**Key Features:**
- Stores model YAML in `tmp/{connection_id}/models/{name}.yaml`
- Tracks models in workspace metadata for auto-restore discovery
- Model content is treated as opaque -- no parsing or validation of the YAML structure
- Enables cross-session model persistence for use with external Semantic Layer tools

---

### 20. get_semantic_model

Retrieve a stored semantic model YAML by name.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `model_name` | string | Yes | -- | Name of the model to retrieve |

**Returns:** Dictionary with `success`, `model_name`, `schema_name`, `saved_at`, and `model_yaml`.

**Key Features:**
- Returns the full YAML content of a previously saved model
- Use this to pass model content to a Semantic Layer's `load_model` tool

---

### 21. list_semantic_models

List all stored semantic models for the current database connection.

**Parameters:** None

**Returns:** Dictionary with `models` array (each entry has `model_name`, `schema_name`, `saved_at`) and `count`.

---

### 22. graphrag_search

Search the schema using natural language via GraphRAG semantic search, or return a schema overview. GraphRAG is auto-initialized by `discover_schema`.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `query` | string | Conditional | None | Natural language search query. Required unless `overview=true`. |
| `top_k` | integer | No | `5` | Number of results to return |
| `element_type` | string | No | None | Filter results by type: `"table"`, `"column"`, or `"relationship"` |
| `overview` | boolean | No | `false` | If true, return schema statistics and community clustering instead of search results |

**Returns:**
- Search mode: `success`, `query`, `result_count`, `results`
- Overview mode (`overview=true`): `success`, `overview` (schema statistics and communities)

**Key Features:**
- Requires GraphRAG to be initialized -- call `discover_schema` first
- Returns a `graphrag_not_initialized` error if GraphRAG is unavailable
- `query` is required when `overview=false`; otherwise a `parameter_error` is returned

---

### 23. graphrag_query_context

Get an optimized, minimal schema context for SQL generation, selecting only the tables and columns relevant to a natural-language query.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `query` | string | Yes | -- | Natural language description of what you want to query |
| `max_tables` | integer | No | `5` | Maximum tables to include in the context |
| `max_columns` | integer | No | `20` | Maximum columns to include in the context |

**Returns:** Dictionary containing:
- `success` -- boolean result
- `query` -- the original query
- `context` -- relevant tables, columns, relationships, and a `token_estimate`; a relevant table with near-copies lists them as `near_copies` (see [Near-copies](#near-copies))
- `usage_guidance` -- note on how to apply the context

**Key Features:**
- Requires GraphRAG initialization (`discover_schema` first)
- Reduces SQL-generation token usage by an estimated 85-95% versus passing the full schema
- Ideal precursor to `execute_sql_query` for large schemas

---

### 24. graphrag_find_join_path

Discover a join path between two tables using GraphRAG graph traversal.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `from_table` | string | Yes | -- | Source table name |
| `to_table` | string | Yes | -- | Target table name |
| `max_hops` | integer | No | `3` | Maximum number of joins allowed in the path |

**Returns:**
- On success: `success`, `from`, `to`, `hops`, `path` (ordered table list), `joins` (per-hop join specifications), and `ambiguous`
- When `ambiguous` is `true`: also `alternatives` (each with its own `path` and `joins`) and an `ambiguity_note`
- When no path is found: `success: false`, `from`, `to`, and a `message`

**Key Features:**
- Requires GraphRAG initialization (`discover_schema` first)
- Helps construct multi-table joins without manually reasoning over foreign keys
- Returns the concrete join conditions for each hop
- **Says when the path is not the only one.** The tool returns *a* shortest path. When other routes are exactly as short -- an order reaching a region through its customer or through its warehouse -- they are listed as `alternatives`, because they generally answer different questions. `ambiguous` is always present, so `false` is a definite answer. Longer detours are not reported, and two foreign keys between the *same* pair of tables are not distinguished (the graph keeps one edge per table pair)
- The choice is left to the conversation on purpose: explaining why two routes differ takes words, so the model should say which route the question implies or ask the user, rather than the tool forcing a pick-one form

---

### 25. store_ontology_in_rdf

Persist the current session's ontology in the Oxigraph RDF store so it can be queried with SPARQL. Usually unnecessary -- `generate_ontology` auto-persists by default -- but useful after loading or editing an ontology with auto-persist disabled.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `schema_name` | string | No | Last analyzed schema | Schema whose ontology to store |
| `graph_uri` | string | No | Auto-generated | Named graph URI for the triples |

**Returns:** Status message string with the schema, graph URI, and triple count.

**Key Features:**
- Requires an ontology to have been generated (`generate_ontology`) first
- Requires `pyoxigraph` to be installed
- After storing, query the graph with `query_sparql`

---

### 26. query_sparql

Execute a SPARQL query against the RDF ontology store to explore classes, properties, relationships, and semantic metadata.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `sparql_query` | string | Yes | -- | A complete SPARQL query (`SELECT`, `ASK`, or `CONSTRUCT` -- auto-detected) |
| `timeout_seconds` | integer | No | `30` | Best-effort query timeout in seconds (applies to `SELECT`). Unblocks the caller after the timeout with an error; the underlying query may keep running in the background, since pyoxigraph exposes no native query cancellation. |

**Returns:** Dictionary containing `success`, `query_type`, the echoed `query`, and:
- `SELECT`: `result_count` and `results` (variable bindings)
- `ASK`: `result` (boolean)
- `CONSTRUCT`: `result` (Turtle string)

**Key Features:**
- Requires an ontology to be loaded (`generate_ontology` or `load_my_ontology`) and `pyoxigraph` installed
- Prefixes `rdf`, `rdfs`, `owl`, `xsd` and `oba` (`https://ralforion.com/ns/oba#`) are predeclared, so a query may use them without `PREFIX` lines; a `PREFIX` the query declares itself takes precedence
- Query type is auto-detected from the query string -- no separate parameter
- Federated queries are refused: a `SERVICE` clause would make the server request the endpoint it names, from the server's network. Two independent checks must both pass -- a lexical scan and a parse with rdflib's SPARQL 1.1 grammar -- so a query must be standard SPARQL 1.1; one the grammar cannot read is refused as well

---

### 27. add_rdf_knowledge

Add a custom triple (subject-predicate-object) to the RDF store to enrich the ontology with bespoke metadata.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `subject` | string | Yes | Subject URI |
| `predicate` | string | Yes | Predicate URI |
| `object` | string | Yes | Object value (literal or URI) |
| `metadata` | object | No | Optional metadata dictionary |

**Returns:** Confirmation message string echoing the added triple.

**Key Features:**
- Requires the Oxigraph store to be initialized and `pyoxigraph` installed
- Useful for layering business annotations onto a generated ontology
- Added triples are queryable via `query_sparql`

---

### 28. cleanup_old_versions

Prune old ontology and GraphRAG versions for one schema according to the retention policy. Unlike `cleanup_workspace`, this keeps the current generation and recent history -- it deletes only *archived* versions that have aged out.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `schema_name` | string | No | Last analyzed | Schema whose version history to prune |
| `dry_run` | boolean | No | `true` | Report what would be deleted without deleting it |

**Returns:** Dictionary with `schema`, `dry_run`, `retention_policy`, per-area `graphrag` and `ontology` reports, and `versions` -- the schema's remaining history.

**Key Features:**
- Defaults to a dry run, so the first call is always safe to make
- A version must exceed both the keep-count and the age threshold; at least 2 are always kept
- Retention comes from `GRAPHRAG_KEEP_VERSIONS`, `GRAPHRAG_MAX_AGE_DAYS`, `ONTOLOGY_KEEP_VERSIONS`, `ONTOLOGY_MAX_AGE_DAYS` -- see [Configuration](configuration.md#per-version-retention)
- Named graphs and ChromaDB collections are only deleted when no surviving version still references them, since generations share both

---

> **Note:** Server metadata (name, version, supported databases, capabilities) is provided
> automatically via the MCP `initialize` handshake and the server `instructions`, and the live
> tool list via `tools/list` -- so no dedicated `get_server_info` tool is needed.

---

## Tool Annotations

Every tool carries the standard MCP [tool annotations](https://modelcontextprotocol.io/specification/server/tools#tool-annotations), so a client -- or an approval layer in front of it -- can treat tools by what they do without a rule written for this server:

| Annotation | Tools |
|------------|-------|
| `readOnlyHint: true` | `list_databases`, `list_schemas`, `get_table_details`, `sample_table_data`, `execute_sql_query`, `suggest_semantic_names`, `get_semantic_model`, `list_semantic_models`, `graphrag_search`, `graphrag_query_context`, `graphrag_find_join_path`, `reachable_from`, `measurable_from`, `plan_composite_query`, `query_sparql` |
| `destructiveHint: true` | `reset_cache`, `cleanup_workspace`, `cleanup_old_versions`, `save_semantic_model` and `load_my_ontology` (overwrite a saved model or uploaded file of the same name), `store_ontology_in_rdf` (replaces the ontology's named graph), `add_semantic_context` (replaces a table's context) |
| writes, not destructive | every other tool: they add files, versions, index entries or triples and keep what was there |

No tool is open-world (`openWorldHint: false`): each acts only on the configured database and this server's workspace. For `query_sparql` this holds because federated queries are refused: a `SERVICE` clause would have the server fetch from whatever endpoint the query names. Annotations are hints; `cleanup_workspace` still asks the user to confirm.

## Security Model

All tools operate within these security constraints:

- **Read-only SQL** -- only SELECT statements and schema introspection queries are permitted, and only SELECTs that read: no row locks, no `SELECT ... INTO`, no `EXPLAIN ANALYZE`, and no functions that change state, wait, or reach files, other databases or the network. PostgreSQL and MySQL queries also run in a read-only transaction, and a local DuckDB connection cannot read files outside `DUCKDB_ALLOWED_DIRECTORIES`: DuckDB itself refuses. These checks know names, not intent: a user-defined function can still do anything its owner allowed, so connect with a database role that can only read (see [Security Notes](configuration.md#security-notes))
- **SQL injection prevention** -- queries are scanned for injection patterns before execution
- **Query timeout protection** -- queries honor a configurable timeout. For SPARQL this is best-effort: the caller is released when the timeout elapses, but the underlying query may keep running in the background (pyoxigraph exposes no native query cancellation), so a timeout bounds caller latency, not server CPU
- **Result size limits** -- maximum 5,000 rows per query
- **Credential isolation** -- database credentials are read from environment variables, never passed as tool parameters
- **Session isolation** -- each user session keeps its own current schema and ontology state (active or custom-loaded ontology, applied names, OBQC validator). Sessions on the same database share what describes that database: the connection, the schema cache, the GraphRAG index, the RDF store and the on-disk workspace. This is workflow isolation, not access control: all clients use the server's database credentials
- **Idle session eviction** -- sessions are automatically cleaned up after a configurable idle timeout
