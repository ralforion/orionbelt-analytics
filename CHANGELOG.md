# Changelog

All notable changes to OrionBelt Analytics will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **OBQC warns when DISTINCT values are added up across a fan-out.**
  `SUM(DISTINCT o.total)` over a join that repeats orders undoes the repeat
  by value, not by row: a customer with two orders of the same total gets
  one of them. A new finding, `distinct_measure_across_fan_out`, reports it
  without blocking, since the distinct values can be the question. A
  table's key, and a table of which each group holds one row, are left
  alone.
- **OBQC warns when `COUNT(*)` counts rows a join repeats.** `COUNT(*)` of
  orders per customer through their items counts items. A new finding,
  `row_count_across_fan_out`, says how often each row is counted whenever a
  join repeats the `FROM` table's rows, directly or past a lookup; it never
  blocks, since counting the joined rows is as often the point (orders per
  customer through `customers JOIN orders`). `COUNT(*)` from a table to its
  lookups is left alone, and so are a join pinned to one row per key, `SEMI`,
  `ANTI`, `ASOF` and ClickHouse `ANY` joins, and CTEs.
- **The fan-trap benchmark has 46 cases, up from 38**: a total hidden in
  `HAVING`, grouped by the order's own key, or inside a derived table; joins
  narrowed to one row per key; a `DISTINCT` average; and two `COUNT(*)`
  queries, one wrong and one right. With declared keys OBQC blocks 17 of the
  21 wrong answers and warns on the other 4 (two `DISTINCT` totals, two
  `COUNT(*)`), and passes 24 of the 25 right ones.
- **Live database tests.** `tests/live/` runs the server's path through a
  real database -- connect, list, read keys, sample, run, refuse a write,
  build the ontology, and have OBQC stop a fan-trap -- for the databases
  named in `OBA_LIVE`. PostgreSQL, MySQL, ClickHouse and Dremio run locally
  in Docker (`tests/live/compose.yml`, `scripts/live-tests.sh`); Snowflake
  and Databricks run against an account you name. A plain test run skips
  them.

### Fixed
- **OBQC sees rows repeated by a CTE or derived table that groups, limits or
  de-duplicates.** `orders o JOIN (SELECT order_id, product_id ... GROUP BY
  order_id, product_id) i ON i.order_id = o.order_id` meets an order once per
  product, but any `GROUP BY`, `DISTINCT`, `UNION`, `LIMIT` or window
  function in the relation hid it. Now the join has to fix one row of the
  relation: its grouping keys, or what follows from them by primary keys and
  equalities. One row per key still passes, by `GROUP BY`, `DISTINCT ON`,
  `ROW_NUMBER() ... = 1`, `LIMIT 1` or an aggregate alone. Where only a
  column that is part of no key is left open (`DISTINCT customer_id,
  customer_name`), it warns instead of blocking.
  So does a relation that is measured itself and repeated by a table joined
  to it, a windowed total (`SUM(o.total) OVER ()`), and ClickHouse's `LIMIT 1
  BY`, which leaves a row per key.
- **A row generator in a query's output no longer blocks its total.**
  `SELECT SUM(o.total), UNNEST([1, 2]) ...` was blocked as if every row
  were repeated before the sum; PostgreSQL, DuckDB and ClickHouse compute
  the aggregate first and repeat the result. A generator the aggregate
  reads -- ClickHouse's `arrayJoin` inside an aggregate, in `WHERE` or in
  the `GROUP BY`, or an `UNNEST` joined as a relation -- still counts, and
  so does one whose alias something before the aggregate reads, directly
  or through another alias: `GROUP BY (a)`, `GROUP BY a + 0`, `WHERE a =
  1`, `SUM(o.total * a)`, where ClickHouse expands the rows first -- or
  by its position, as ClickHouse reads one: in parentheses, signed, in hex
  or binary (`GROUP BY +1`, `0x1`), negative from the end, and behind a
  star by the star's columns (`SELECT *, arrayJoin(...) AS a ... GROUP BY
  ..., 7`), any position the generator could have where their number is
  not known.
- **OBQC judges joins by `USING` and `NATURAL`.** They name no table in an
  `ON`, so no fan-trap rule saw what they compare: `SUM(o.total)` across
  `JOIN order_items USING (order_id)` passed where the `ON` spelling is
  blocked. Each named column is now compared with that of the one table
  before the join that has it, as the database reads it -- for a column
  an earlier `USING` folded into one, the table that column is read from
  and every table folded into it, so a chain of such joins is followed
  whichever table comes first. A key compared that way fixes a row as its
  `ON` spelling does: `USING (order_id) WHERE i.item_id = 1` sums one
  order, and is no longer blocked. An `ON` or `WHERE` comparing a folded
  column, by a bare name or any table's, ties the join to every table
  folded into it as well, after a `FULL` join too. A bare name of a folded column is read
  from where the database reads it, in an aggregate too: `COUNT(order_id)`
  over `orders LEFT JOIN order_items USING (order_id)` counts the orders'
  key, which the join repeats, and is judged like `COUNT(o.order_id)`.
- **OBQC reads an unqualified column in a join's condition as the
  database does.** `FROM order_items i JOIN orders o ON o.id = order_id`
  adds each order once per line, as `i.order_id` would, but the column
  named no table, so the join went unjudged and the inflated total
  passed. It is now read as the column of the one table that has it among
  those the condition can see, in an `ON` and in a comma join's `WHERE`.
- **OBQC reads a column among the tables it can see.** `SEMI JOIN users x
  ... JOIN order_items x ON x.order_id = o.id` reported `order_id` as no
  column of `users`, and a table a `SEMI` join tested for, or one joined
  after the `ON` that names the column, made it ambiguous. The column
  check, a qualifier's table and the fan-trap rules now read a name as the
  database does: a join's `ON` sees the tables before it, a `SEMI` or
  `ANTI` join's table is seen in its own `ON` only -- so a measure is not
  taken from it either: `SUM(total)` past `SEMI JOIN shipments` sums the
  orders' totals, and is judged like `SUM(o.total)`. ClickHouse shows the
  tested table's columns after the join, and is read so; it also reads an
  unqualified name two tables of a one-join query have from the `FROM`
  table, so `SUM(total)` over `orders JOIN shipments` there is judged as
  the orders' total. A ClickHouse CTE narrowed by a `SEMI` join is still
  written into its reader, as in the other dialects, so long as the reader
  reads none of its outputs that may be the tested table's.
- **A column `SELECT *` leaves out has no place in the ontology.**
  ClickHouse's `MATERIALIZED`, `ALIAS` and `EPHEMERAL` columns, and MySQL's
  and MariaDB's `INVISIBLE` ones, got an `oba:columnOrdinal` like any
  other, though `*` does not return them, so each column after one was
  taken to stand a place later than it does -- in a `UNION` or a column
  alias list read by place, and now in a `GROUP BY` position behind a
  star. Discovery asks `system.columns` and `information_schema.COLUMNS`;
  a table's class now says how many columns `*` returns
  (`oba:starColumnCount`), and star places are read only where it does.
  An ontology generated before has no count, and its places are taken as
  unknown: regenerate it to have them read. Whether `*` returns a column
  is kept in the saved schema a workspace is restored from, and read from
  a `schema_info` given to `generate_ontology`; where neither says, it is
  not known. ClickHouse's `asterisk_include_materialized_columns` and
  `asterisk_include_alias_columns` are read as the discovering connection
  has them, and a query setting either for itself has no star's places
  known. A star inside a CTE or derived table is written out for the
  fan-trap rules the same way, so a `GROUP BY` position behind it names
  the column it does in the database -- or, where the places are unknown,
  any output. `GROUP BY ALL` over a star no longer groups by a left-out
  column -- a ClickHouse sorting key may be one -- nor, where it is not
  known which columns the star returns, by any of them; the plain columns
  and known stars beside it and what `WHERE` fixes still count, so do the
  columns each relation surely returns -- all of a table whose star is
  known, and of a CTE or derived table those it names and those its own
  stars surely return (`SELECT item_id, * EXCLUDE (item_id)`), less what
  `EXCEPT` leaves out, a ClickHouse string there read as the pattern it is,
  case and all -- and a `USING` join keeps them known, a `NATURAL` join
  those no other relation may have. A column a `USING` or `NATURAL` join
  folds, which `*` returns once, is a key only where the tables folded
  into it hold one kind of value: a float and an integer compare equal
  across two keys -- a relation outside the fold keeps its own column of
  that name, and where which relations a join folds is not known (another
  relation of the name stands beside an earlier fold), none is a key. A
  star with `EXCLUDE`, `REPLACE` or `RENAME` in the query's own output
  groups by what it surely returns. A CTE made by `COLUMNS('...')` -- also
  of one so made -- or one that returns a name twice was never written
  into its reader, and an order's total summed across its lines passed:
  it is now read like any other, as the database names its outputs.
  DuckDB reads the second as `order_id_1`, also where the reader names
  it so or joins it by `NATURAL` or `USING`, which still return the
  folded column once. ClickHouse returns both, reads a name as an alias
  of the same `SELECT` wherever an output reads it (`item_id` and
  `item_id AS k` beside `qty AS item_id` are `qty`; within an alias read
  through, the name is the column), and returns a column beside an alias
  of its name -- qualified, of a star or of `COLUMNS(...)` -- as
  `s.item_id`, the alias as `item_id`; under `prefer_column_name_to_alias`,
  which a session may set, it reads the column instead, so both readings
  are judged. A relation reading one that returns a name twice
  (`SELECT * EXCLUDE (item_id) FROM x`, joined `USING (order_id)`) is read
  too, the repeat named apart before anything reads it, and a `USING` or
  `NATURAL` join inside a relation returns the column it folds once -- read
  as the one column it is (the left one; the right one of a `RIGHT` join),
  so joining such a relation by it -- each line beside its order, joined
  to `orders` again by `order_id` -- no longer looks like a fan-out; where
  the database keeps the left column's values (DuckDB, ClickHouse) or both
  columns hold one kind of value -- PostgreSQL folds a `BIGINT` and a
  `DOUBLE PRECISION` key into one double -- and never for a `COALESCE`
  the query writes. Such a relation joined by an outer join (`orders o
  LEFT JOIN x i`) was never judged, and each order's total summed once per
  line passed: it is now judged with the outer join made inner, which
  repeats a matched row as often, unless `WHERE` keeps only the rows it
  did not match (`WHERE i.order_id IS NULL`) and those are no relation of
  joins' own; every choice of a union's branches is judged so, also of one
  in parentheses, and a branch narrowed to one line no longer proves the
  union holds one: the other branches may repeat its order -- unless the
  query groups by a constant that tells them apart (`'web' AS source`,
  `'store'`), as it is or as text, or `WHERE` compares it with one; a branch
  whose join column is NULL is left out, as no join matches it. A key is
  taken for none where another branch, that one too, may return another type:
  beside a `FLOAT`, two integers may be one, and a decimal is rounded beside
  another where 38 digits do not hold both. `UNION ALL BY NAME` is read by its names, and a relation
  beside or of an `ASOF` join like any other. A relation
  that joins tables and generates rows (`UNNEST` in its output), one made
  by `COLUMNS(* ...)`, and one whose constant output the query groups by are
  written into their reader too. Tests run such queries on DuckDB itself.
  A name two columns of one table share but for case
  (ClickHouse's `Item_ID` and `item_id`) proves no key, and a primary key
  over it is none. And a left-out column no longer comes back from a star in the
  personal-data check, while a query naming it, or ClickHouse's
  `COLUMNS(...)` matching it, is still warned; `c.COLUMNS(...)` is now
  read as matching `c`'s columns, a `COLUMNS(...)` inside a function as
  ClickHouse reads it (the function's arguments, under the output's
  alias) or DuckDB does (the output repeated for each column, under a
  name its alias's `\0` or `\1` makes, which `RENAME` may rename, two of
  one name read apart as `x` and `x_1`, a column a `USING` or `NATURAL`
  join folds once, as `*` returns it, and another relation's of the name
  apart; `COLUMNS(* EXCLUDE (...) REPLACE (...))` as what its star
  returns, a replaced column holding the replacement's value, and named
  as DuckDB names it inside a function), its
  pattern matched as RE2 matches it -- case and all, each output holding
  its own column -- where Python reads it alike and the catalog spells
  the table's columns (elsewhere any column may match), and `* APPLY(f)`
  as the star's columns through `f`, named `f(column)`, none of whose
  values a count returns. A column two relations of a ClickHouse query
  have is named as ClickHouse names it, `d.email` (of the second of two,
  of each of more), through `*`, `COLUMNS(...)`, `APPLY` or by name, and
  ClickHouse names are told apart by case (`Email`, `email`), also of two
  columns of one table.
- **A workspace whose schema has a personal-data column is restored
  again.** The saved schema reports what a column's name says it holds
  (`personal_data`), which restoring passed on to a column that has no
  such field, so the whole schema failed to restore.
- **sqlglot 30.32.0 or later is required**, up from 28.10.1, which the
  package declared but never ran: before 30.0 `src/result_lineage.py` does
  not import (`exp.Expr`), and older 30.x releases fail parts of the test
  suite -- on 30.0, the read-only SQL gate's refusal of ClickHouse's
  `file()` among them. The lock and the Docker image already used 30.40.
- **OBQC no longer blocks a total across a join that repeats no row.**
  `SUM(o.total)` across a `SEMI` or `ANTI` join was blocked as if each order
  were repeated once per line; so were `ASOF`, `POSITIONAL` and ClickHouse
  `ANY` joins, which match one row at most. These are now judged only in the
  direction they can repeat rows: the joined table's rows may still repeat
  (`SUM(o.total) FROM order_items i ASOF JOIN orders o ...` is blocked), and
  `RIGHT` turns that round. The `DISTINCT` and conditional-count warnings,
  two fan-out joins and disjoint facts judge joins the same way. An `ASOF`
  join to a derived table is no longer rewritten as an ordinary join when
  OBQC writes the relation into its reader. Nor does an outer join repeat a
  row where `WHERE` keeps only those it did not match (`orders o LEFT JOIN
  order_items i ... WHERE i.order_id IS NULL`), to a table or a relation
  filtering one, by `ON`, `USING` or `NATURAL`; the column tested may also be
  in the joined table's primary key, bare or cast. A declared key counts for
  the table of its own schema only, not for `legacy.order_items` beside a
  described `main.order_items`, nor for `archive.main.order_items` in another
  database than the one connected to. A `SEMI`, `ANTI` or `ASOF`
  join no longer keeps OBQC from proving that a grouping holds each row
  once.
- **OBQC reads a join's `WHERE` beside its `ON`.** `orders o JOIN order_items
  i ON i.qty > 0 WHERE i.order_id = o.id` repeats each order per line, but
  only the `ON` was read, which ties the lines to nothing, and the inflated
  total passed. So do a cast, `IS NOT DISTINCT FROM` and, where nothing else
  ties the two tables, any test of both. A condition that NULL keys meet (`IS NOT
  DISTINCT FROM`, `COALESCE(c.code, '') = COALESCE(o.code, '')`,
  `c.code = o.code OR c.code IS NULL`) repeats rows on a nullable key, unless
  `c.code IS NOT NULL`, a join by that column or another filter rules them
  out, and a suggested `EXISTS` keeps it. In ClickHouse `NOT IN` does not,
  since `transform_null_in` may be on. An equality in `WHERE` ties the later of the two relations it
  compares, so an earlier one-to-one join is no longer blocked for it, and
  the columns it compares say which relationship a comma join uses.
- **OBQC judges a CTE by what it reads, not by its name.** A CTE named after
  a table of the schema (`WITH order_items AS (SELECT DISTINCT order_id
  ...)`) was taken for that table, and a total joined to it was blocked. A
  CTE that keeps a table's rows is judged once written into the query that
  reads it, and a table beside a CTE of its name as before.
- **OBQC judges a relation that only filters a table across any join.** A
  CTE or derived table joined by an outer, `ASOF`, `SEMI` or `ANTI` join was
  never written into its reader, so `LEFT JOIN (SELECT * FROM order_items
  WHERE amount > 0) i` repeated each order once per line unseen. One that
  does no more than filter one table is now written in where it stands, the
  join keeping its method and the filter going to its condition -- in
  `FROM` before a `RIGHT` or `FULL` join too, with renamed or computed
  outputs read as what they stand for, and through nested relations. A scalar
  subquery's aggregate in a relation's filter no longer counts as the
  relation's own.
- **OBQC no longer blocks a join narrowed to one row per key.** The latest
  payment of each order (`p.id = (SELECT MAX(p2.id) ... WHERE p2.order_id =
  o.id)`), or one order line by its key (`WHERE oi.id = 5`), repeats no
  order, but a total over the orders was blocked as a fan-trap. A column
  equal to a scalar subquery that reads at most one outer column is now
  fixed once that column is, and an aggregate without `GROUP BY` is judged
  as one group. Only a value of the key's own kind fixes it -- exact and
  approximate numbers apart (a text key compared with a number is cast, and
  `'1'` and `'01'` both equal `1`; a double rounds two `BIGINT` keys to
  one), read from the column's SQL type before its XSD type, and a decimal
  literal counted exact only where the dialect reads it so; a timestamp,
  which a time zone can merge with another, fixes nothing, and neither
  does text on DuckDB, whose collations can make two keys equal one value,
  nor a 128-bit integer (a `HUGEINT` and a `UHUGEINT` meet as doubles)
  -- and a join carries something only between columns known to hold the
  same kind. A grouping key counts only for a column of known kind, and a
  subquery only for an outer column of known kind that is not text. Names inside the subquery resolve scope by scope, a
  renamed table's columns are not read by name, and a `RIGHT JOIN` is
  judged like the `LEFT JOIN` it mirrors.
- **`validate_relationship` works on Dremio.** Its check queries counted
  matches with `IF(...)`, which Dremio does not parse, and quoted a Dremio
  schema such as `space.folder` as one name. They now count with `CASE WHEN`
  in every dialect, and split a Dremio schema into its path as the Dremio
  driver does. Found by the new live tests.
- **DuckDB `HUGEINT` and `UHUGEINT` columns keep their names.** Schema
  discovery reported them as `INTEGER`, the type duckdb_engine falls back
  to, though they do not compare like one: DuckDB meets a `HUGEINT` and a
  `UHUGEINT` as a `DOUBLE`. They now read as DuckDB names them, from
  `duckdb_columns()`, in `discover_schema`, the ontology and OBQC. An
  ontology from before that still says `INTEGER` -- one restored from a
  workspace -- is corrected by the database before OBQC first judges a
  query; when the database cannot tell, no `INTEGER` column proves a key.
- **Databricks lists the tables of a Unity Catalog schema.** The listing
  asked `information_schema.tables` for `BASE TABLE`, a type Unity Catalog
  never reports (it says `MANAGED`, `EXTERNAL`, `STREAMING_TABLE`, ...), so
  a schema showed no tables -- and without an error, the `SHOW TABLES`
  fallback never ran. Every kind but views now counts as a table.
- **OBQC no longer blocks `t.*`.** `SELECT o.* FROM orders o` was read as a
  column named `*` and blocked with "Column '*' not found in table
  'orders'", in every dialect and for views too; beside an aggregate it
  was also reported as ungrouped. `t.*` is now judged as a bare `*` is:
  its qualifier must name a table of the query, and its columns are left
  to the database.
- **OBQC reports a table name its alias hides.** `SELECT orders.total FROM
  orders AS o` passed, and the database rejected it. ClickHouse runs it, so
  it still passes there. So is a column of a table that a `SEMI` or `ANTI`
  join only tests for.
- **OBQC no longer takes a derived table for the table it is named after.**
  `SELECT users.quantity FROM (SELECT 1 AS quantity) AS users` was blocked
  for a column the table `users` does not have.
- **OBQC reads an alias that is the name of another table as the alias.**
  In `FROM users u JOIN orders users`, `users.total` is a column of
  `orders`. The joins, types and measures were judged by the table `users`
  or not, depending on the order of the joins.
- **OBQC reads the columns an alias names as the table's own.** `SELECT
  u.uname FROM users AS u(uid, uname)` was blocked. Such a column is now
  judged as the one it renames: `SUM(amount)` of `orders AS o(id, buyer,
  amount)` is a sum of `orders.total`, and a fan-trap across their items --
  also joined `USING` a listed name, or read through `COLUMNS(*)`.
- **A bare column has the type of the table it is read from.** It was given
  the type of any table of the ontology with a column of that name, and
  `total = 'u'` reported as a mismatch where `total` was another's.
- **A star in parentheses is a star.** `SUM(d.total)` over `(SELECT (*)
  FROM orders) d` joined to the items passed; DuckDB adds up each order
  once per item.

## [2.7.0] - 2026-12-07

### Upgrade notes
- **2.7.0 is the first release under the new licence terms.** It carries the
  Additional Use Grant that defines a Commercial Offering (#254, #256) and
  converts to the Apache License 2.0 four years after its release (#255).
  Versions 1.0.0 to 2.6.1 keep the terms they were released under. Nothing
  changes in how the server runs; if you provide OrionBelt Analytics as part
  of a product or service for others, read the grant before upgrading.

### Changed
- **The README links the licensing FAQ and the trademark policy.** The FAQ
  on ralforion.com explains with examples what needs a commercial license;
  the policy says how the OrionBelt and RALFORION names and logos may be
  used. `LICENSES/LicenseRef-RALFORION-Logo.txt` is the text every OrionBelt
  repository carries, which also names the logos in the packages and images
  built from the repository. (#258)
- **Licensing is stated per part of the repository.** The LICENSE now
  carries the complete BUSL-1.1 text, including the "Covenants of Licensor"
  its last paragraph already referred to, and names "OrionBelt Analytics,
  version 1.0.0 and later" as the Licensed Work: versions up to 0.7.0 were
  released under Apache-2.0 and stay under it, as does the source of the
  `v1.0.0` GitHub release, whose tag points at the 0.7.0 commit. The README
  says so. Copyright years read 2025-2026 throughout. The Change Date
  and the Additional Use Grant change in #255 and #254.
  The OBA vocabulary and SHACL shapes in
  `ontology/` are CC-BY-4.0, as `oba.ttl` already declared; the examples in
  `integrations/` are Apache-2.0; the logos are all rights reserved. Each has
  its licence text, and the new CONTRIBUTING.md lists them.
- **The wheel declares `BUSL-1.1 AND CC-BY-4.0`** and ships the CC-BY-4.0
  text, since it force-includes the vocabulary. The sdist, which shares that
  expression, and the Docker image leave out the Apache-2.0 examples and the
  logos, so the expression covers everything they carry.
- **The Docker image states its licence.** Images carried
  `org.opencontainers.image.licenses=NOASSERTION`, copied from GitHub's
  licence detection, which does not recognise BUSL-1.1. The label now reads
  `BUSL-1.1 AND CC-BY-4.0`, set in the publish workflow and the Dockerfile,
  and the PR image build checks it.
- **Every file states its copyright and licence (REUSE 3.3).** Code files
  carry SPDX headers, `REUSE.toml` covers data, docs and config, and
  `LICENSES/` holds each licence text. The new `reuse` CI job runs
  `reuse lint` and checks that the licence copies kept in two places are
  identical; a pre-commit hook runs the same lint. reuse is locked in its
  own `license` dependency group, which `dev` includes.
- **The Additional Use Grant says what needs a commercial licence.** It
  said only that OrionBelt may not be embedded in a commercial product or
  provided as part of a commercial service. It now defines a Commercial
  Offering: a product or service provided to third parties as part of a
  commercial activity, paid for or free, that includes OrionBelt
  Analytics, needs it to operate, or runs on it, even behind the scenes.
  It also lists what is not one: internal use, affiliates and contractors
  included; deliverables made with it, when OrionBelt is not part of the
  delivery, the recipients do not use OrionBelt themselves, and the
  delivery is not made as part of an ongoing service, such as a
  subscription or data feed, that runs OrionBelt (#256); professional
  services for a client's own use; products that only connect to a copy
  the customer runs; and infrastructure. The grant is phrased as a limit
  on the grant of production use, and what needs a commercial licence is
  production use in a Commercial Offering, so it no longer restricts what
  the licence itself grants (copying, modifying, redistributing,
  non-production use),
  as the BUSL's Covenants of Licensor require. The README says the same
  in three sentences. Versions already released keep the grant they were
  released with. (#254)
- **Each version converts to the Apache License 2.0 four years after its
  release.** The LICENSE's Change Date was a fixed 2030-03-16 for all
  versions, so every release converted on that day, however late it was
  made. It now reads "Four years from the date the Licensed Work version
  is first publicly released", the longest the Business Source License
  allows. Versions 1.0.0 to 2.6.1 keep the terms they were released under
  and convert on 2030-03-16 at the latest; the README says so. (#255)
- **One Contributor License Agreement for every OrionBelt repository, signed
  through CLA Assistant.** CLA.md no longer names OrionBelt Analytics: it is
  the text CLA Assistant shows for the whole `ralforion` organization, and
  once you have agreed to it, it applies to each contribution you make to
  any of these repositories. Pull requests are signed explicitly: the bot
  comments with the contributors who have not signed yet, each signs once
  with their GitHub account, and that signature covers later pull requests
  to all OrionBelt repositories until the text changes. A pull request is
  merged only when the CLA check passes, and a contribution made outside
  one, such as a patch in an issue or by email, is taken only after its
  author has signed or confirmed the CLA in writing. The terms also define
  "Project" and "Licensed Work", let you accept on behalf of your employer,
  cover communicating a contribution to the public in any manner and medium,
  add a consent to changes and to use without naming the author where moral
  rights cannot be waived, say that the licenses are granted without
  remuneration, and are governed by Croatian law. CONTRIBUTING.md describes
  the signing. (#257)

### Fixed
- **The trademark notice says where OrionBelt is registered and who owns
  it.** The README called OrionBelt "a registered trademark of RALFORION
  d.o.o.", but the mark is registered in the European Union only (EUTM
  019338987), and the register lists two owners. The notice now says both,
  and it is the only place that shows the registration mark: the README
  heading and the docs drop it. (#253)

### Security
- **Dependency advisories cleared in the shipped tree**: `filelock` 4.2.4 →
  4.3.0 fixes the advisories reported against 4.2.4, one of them rated high.
  filelock arrives through `huggingface-hub`, which locks the embedding model
  cache GraphRAG downloads into. The Docker image installs from `uv.lock`, so
  the 2.6.1 image still carries 4.2.4. (#259)

### Dependencies
- `cryptography` 51.0.1, `sqlglot` 30.37.0, `pandas` 3.1.2,
  `sqlalchemy-bigquery` 1.19.0. (#261, #262)

## [2.6.1] - 2026-12-02

### Removed
- **The `next_steps` chart hint after `execute_sql_query`.** The server
  instructions ask the model to follow `next_steps`, so even an "optional"
  chart hint charted every result. A query result now carries no next step;
  charting stays one call away, by `result_id`, when the user asks for it.
  The server instructions' recommended workflow, the analytical-workflow
  skill and the integration prompts likewise chart only on request. (#249)

## [2.6.0] - 2026-12-02

### Added
- **`generate_chart(result_id=...)` charts a query result without copying
  its rows.** `execute_sql_query` keeps each result that has rows in the
  session and returns a `result_id` (e.g. `qr_3fa91c0e`); `generate_chart`
  reads the rows on the server. A model used to send every row back as
  `data_source` -- up to 5,000 rows paid for again in tokens, and open to
  transcription errors. `data_source` still works, for rows from anywhere
  else; pass one of the two. A session keeps up to ten recent results (fewer
  when they hold more than 20,000 rows together), least recently used dropped
  first; an ID no longer held is refused with a message to run the query
  again. Results stay with the session that ran the query. (#247)

### Removed
- **`next_tool: "generate_chart"` on `execute_sql_query` results**, and the
  progress message that asked for a chart after every query. The result's
  `next_steps` still offers a chart as optional, now with its `result_id`
  instead of a placeholder asking for the rows. (#247)

### Dependencies
- `databricks-sql-connector` 4.10.0, `plotly` 7.2.0, `sqlglot` 30.35.0,
  `huggingface-hub` 2.5.0. (#246)

## [2.5.0] - 2026-11-28

### Added
- **Warehouse single sign-on for Databricks.** A named connection with
  `DB_<NAME>_AUTH=user` runs each user's queries as that user: their
  `MCP_AUTH=jwt` token is exchanged at the workspace (OAuth token
  federation, RFC 8693) for a Databricks token, so the warehouse applies
  their own grants and row-level security and its query history names them.
  Such a connection is the user's own -- runtime, schema cache, GraphRAG and
  workspace -- since the schema itself differs between users. The warehouse
  token is renewed before every tool call, ahead of its expiry, and read as
  each connection opens; it is never logged or stored. A caller without a
  token, or one the warehouse refuses, gets a sign-in error with a code
  (`SIGN_IN_REQUIRED`, `DATA_SOURCE_SIGN_IN_REFUSED`, ...). Startup refuses
  a connection that cannot log in as the user. Setting names and codes are
  those of OrionBelt Semantic Layer. See docs/warehouse-sso.md.
- **Warehouse single sign-on for Snowflake** (External OAuth): the identity
  provider issues the Snowflake token, asked by this server's own client
  there (`MCP_AUTH_CLIENT_ID`, `MCP_AUTH_CLIENT_SECRET` or
  `_SECRET_FILE`) through Entra ID's on-behalf-of flow or the standard
  token exchange of Okta and Keycloak (`DB_<NAME>_OAUTH_EXCHANGE`,
  `_OAUTH_SCOPE`, `_OAUTH_AUDIENCE`). The token says who connects; each
  connection the pool opens reads the current one. The token endpoint is
  read from the issuer's discovery document when a login needs it.
- **Warehouse single sign-on for BigQuery** (workforce identity
  federation): Google's security token service exchanges the user's token,
  checked against the workforce pool provider
  (`DB_<NAME>_WORKFORCE_PROVIDER`), for a Google access token; each
  connection gets a BigQuery client made from the current one, with no
  service account key. The exchange is billed to
  `DB_<NAME>_WORKFORCE_USER_PROJECT`, else the connection's project.
- **Scopes from any claim, scopes per tool, and OIDC discovery** for
  `MCP_AUTH=jwt`. `MCP_AUTH_SCOPE_CLAIMS` names the claims that carry scopes
  or roles (default `scope,scp,roles`; a dot reaches into an object, as
  Keycloak's `realm_access.roles`), and `MCP_AUTH_SCOPE_MAP` which of their
  values grant `oba:read`, `oba:write` or `oba:admin`, each including the ones
  below it. With `MCP_AUTH_TOOL_SCOPES=true` every tool needs its tier's
  scope: a caller sees only the tools they may use, and a call beyond them is
  refused naming the scope. Off by default, so tokens issued before the tiers
  keep working. Without `MCP_AUTH_JWKS_URI` or `MCP_AUTH_PUBLIC_KEY`, the key
  set (and the token endpoint, for warehouse sign-in) comes from the
  issuer's discovery document at startup. See docs/configuration.md.
- **MCP connectors through Entra ID and Okta.** `MCP_AUTH_SCOPES` says what
  MCP clients ask the identity provider for, in the protected resource
  metadata and the 401 challenge, apart from what tokens must carry: Entra
  ID wants `api://<app>/mcp.access` asked for and puts `mcp.access` in
  `scp`, so advertising the required scopes made a client ask for no scope
  of this server's and get a token it refused. `offline_access` can be asked
  for too. The metadata names the resource `OrionBelt Analytics`. The guide
  covers registering the connector by hand, as neither offers dynamic client
  registration, and both providers' setup; the server still issues no
  tokens and keeps no sign-in state, as OrionBelt Semantic Layer's MCP
  server does.
- **Sketches of the fix**: a fan-trap finding carries `example` when the
  query's shape says how to write it instead -- `union_all_legs`, one leg
  per fact combined by `UNION ALL`, when both tables are summed (sales lines
  and their returns, an order's items and payments), or `semi_join`, an
  `EXISTS`, when the table that fans out only filters ("orders that contain
  a book"). Written with the query's tables and join columns, and `<...>`
  placeholders for what only the question decides, so it is adapted rather
  than run: sent back unchanged, it fails to parse. Filled in, it passes the
  check and returns the right numbers. Offered only where it can answer the
  query: every leg reaches the group keys through many-to-one joins, and an
  `EXISTS` only takes out a table nothing else reads (not a `MAX`,
  `COUNT(DISTINCT ...)` or `COUNT(*)` of it, nor a named window), keeping
  the join's own `ON` where it is more than the key. The suggestion says
  which fix it is. See docs/obqc.md.
- **Fan-trap benchmark: one fact pointing at another.** A `returns` table,
  each return of one order line, and five cases: sold and refunded per
  category, the value of returned lines, refunds per customer through the
  line. The benchmark records each case's sketch shape.
- **Fan-trap benchmark: rows repeated inside a CTE.** Four cases: order
  totals repeated per item in a CTE and summed outside, a `UNION ALL` leg
  joining payments back to the items (both wrong, both blocked), and the
  same CTE deduplicated with `ROW_NUMBER()`, and one of lookups only (both
  right, both passed). 38 cases, 16 wrong; OBQC blocks 14 with declared or
  checked keys, 12 of them with a sketch of the fix, and lets 21 of the 22
  right answers through.

### Changed
- **`connect_database(db_type=...)` with named connections of that type**
  connects to the named connection, or, when there are several, asks which
  (`database=<name>`). It used to connect with the type's unprefixed
  variables, which for named connections are only their shared defaults --
  and so could step around a named connection's `DB_<NAME>_AUTH=user` with
  the service login. A type without named connections connects as before.

### Fixed
- **Indexing GraphRAG held up every other session.** The embedding already
  ran in a worker, but writing the vectors into ChromaDB and building the
  manager did not: at 300 tables of 12 columns the server answered no one
  for 2.8 s, and under warehouse sign-in every user indexes their own. Both
  run in workers now, the vectors in writes small enough to let the event
  loop in between: the longest wait is about 0.07 s. A search of the
  database being indexed waits until its schema is in the index and the
  graph together, as before.
- **Restoring a wide GraphRAG index failed**: a schema of more elements than
  ChromaDB takes in one write (5,461 tables, columns and relationships
  together: 400 tables of 12 columns are past it) was
  written back in one, so it indexed fine and never came back from its
  workspace. It is written in chunks now, as indexing does.
- **BigQuery project IDs with hyphens** -- nearly all of them, Google's IDs
  being like `my-project-123` -- were refused as invalid identifiers, so most
  projects could not be connected to at all. They are accepted now, hyphens
  not at either end; a legacy domain-scoped ID (`example.com:project`) is
  still refused.
- **Databricks connections**: databricks-sql-connector 4.0 moved its
  SQLAlchemy dialect into a package of its own, so with the 4.x connector the
  dependency resolves to, `create_engine("databricks://")` had no dialect to
  load and every Databricks connection failed. `databricks-sqlalchemy` is now
  a dependency (Apache-2.0; it brings `pyarrow`), and a test checks that every
  driver's dialect is installed.
- **A fan-out inside a CTE or derived table** was not judged where its rows
  are added up: `WITH x AS (SELECT o.total FROM orders o JOIN order_items
  oi ...) SELECT SUM(total) FROM x` sums each order once per item, but the
  CTE aggregates nothing and the outer query joins nothing, so it passed.
  The fan-trap rules now also judge the query with every CTE and derived
  table that keeps its rows written into its reader -- a CTE read twice in
  both places, an inner-joined derived table like one in `FROM`, a `UNION
  ALL` one branch at a time. Pre-aggregation, `DISTINCT` and `ROW_NUMBER()
  ... = 1` still pass. See docs/obqc.md.
- **A column qualified by a table the query does not read** passed:
  `SELECT products.category FROM orders` was judged as a column of
  `products`, found, and let through, though no database runs it. A
  qualifier that names no table or alias the reference can see is now an
  error, which offers what in sight has the column. Dotted names that are
  not table columns are let be: structs, UNNEST elements, lambda parameters,
  relations whose columns are not known. See docs/obqc.md.

## [2.4.0] - 2026-11-25

### Added
- **Did you mean**: an OBQC error about a table or column that does not
  exist names the ones the query most likely meant, best first -- in the
  suggestion and as `did_you_mean` -- instead of the first ten names the
  ontology happened to store, which often left out the right one. Names
  are matched on spelling, word forms, word-by-word abbreviations and the
  business names from `apply_semantic_names`; a column is also found in
  another table the query could see (`o.status` offers `s.status`). Each
  is written as the query can use it: under the table's alias, or its
  schema too where the name alone would be ambiguous, quoted for the
  dialect where it must be. Deterministic, no synonyms. See
  docs/obqc.md.
- **Fan-trap benchmark** (`scripts/bench_fan_traps.py`): 29 queries that
  run and name only real tables and columns, 12 of which return a wrong
  number -- decided by running each against a correct query on the same
  data, not by hand. A check of names lets all 12 through; OBQC blocks 10
  with declared keys or inferred keys checked on the data, warns on 10 with
  keys only inferred, and refuses one right answer the schema makes
  fragile. The misses are documented in docs/fan-trap-prevention.md.
- **Reviewed by a person**: the new `review_ontology` tool marks tables,
  columns and relationships `reviewed` or `rejected`
  (`oba:reviewStatus`, with when, who and why). OBQC treats a reviewed
  relationship as a firm key -- a fan-trap across it blocks -- and a
  rejected one as no join; semantic-name suggestions leave reviewed
  elements alone, which keep the name and description they were reviewed
  with. Reviews are kept in the workspace and come back with every
  regenerated ontology, a relationship's only while it joins the same
  columns between the same schema-qualified tables. Called without items, it lists each relationship with where it comes
  from and its latest check on the data.
  The idea follows NVIDIA Auto Ontology's certification.
- **Joins found in the data** (opt-in, `OBA_DISCOVER_JOINS_BY_DATA`):
  `generate_ontology` checks columns that look like references but name no
  table -- `orders.cust`, `purchases.vendor` -- against other tables' keys,
  from a sample of their values. Names choose what is checked: key words,
  abbreviations of the schema's own table words (`cust`, `cstmr`), else of
  English words from wordfreq (`vndr`: vendor, `mgr`: manager), whose
  meaning GraphRAG's loaded embedding model then reads (`vendor` means
  `suppliers`); they never link. A key that alone holds the values is checked on all rows and
  linked only when confirmed (numbers only when the column also names the
  table). What the data cannot settle is listed with its keys, likeliest
  first, for the new `confirm_join` tool, which links a join once all rows
  confirm it and keeps it across regenerations. The idea follows NVIDIA Auto
  Ontology, which asks a model inside its server to choose.
- **Bridge tables**: tables that only link others, many to many --
  `student_courses(student_id, course_id)` -- are named by `discover_schema`
  and recorded in the ontology as `oba:bridgeBetween`. The fan-trap
  suggestion for a total across one names the bridge's column to group by.
  The idea follows NVIDIA Auto Ontology's bridge tables.
- **Personal data**: columns whose names say they hold personal data --
  `email`, `customer_phone`, `date_of_birth`, `billing_address`, a `name` in
  a table of people -- are tagged with their kind. `discover_schema` lists
  them, `get_table_details` marks each column, the ontology records
  `oba:personalData`, and OBQC warns when a query's result includes one,
  followed back through derived tables, CTEs (also recursive), column alias
  lists, set operations and stars; `COUNT(DISTINCT email)` or a filter on
  one returns none of it. The ontology now also records each column's place
  in its table as `oba:columnOrdinal`, which says where a star puts it.
  Names only, no value is read; `OBA_DETECT_PERSONAL_DATA=false` turns it
  off. The idea follows NVIDIA Auto Ontology's PII rules.
- **Named to your database, with its version**: every connection carries
  `orionbelt-analytics/<version>`, which the database shows next to the
  server's queries, as OrionBelt Semantic Layer does with its own name: as the
  User-Agent on BigQuery, ClickHouse over HTTP, Databricks and DuckDB
  (MotherDuck, and DuckDB's HTTP reads), as the client name on ClickHouse's
  native protocol, as `application_name` on PostgreSQL (which used to get
  `orionbelt-analytics` without a version), and as the `program_name`
  connection attribute on MySQL. The configuration guide lists where each
  database shows it.
- **Table families**: a schema kept several times in one database under
  table-name prefixes -- a migration's `OLD_` and `NEW_` tables, regional
  `EU_` and `US_` ones -- is recognised from names, columns and declared
  keys: at least three tables of one name under two prefixes with nearly the
  same columns, keys declared in both copies counting too. `discover_schema`
  lists the families, the ontology records each member's `oba:tableFamily`,
  and OBQC warns when a join crosses into another family's copy of a table:
  `OLD_ROOMS JOIN NEW_BUILDING ON building_id` runs and pairs rows of two
  datasets. The idea follows NVIDIA Auto Ontology's term families.
- **Near-copies of tables**: `discover_schema`, `get_table_details` and
  `graphrag_query_context` name the tables that have nearly the same columns
  as each table -- a current table and its archive, yearly or backup copies,
  staging beside production -- with the columns only one side has. A query
  on the wrong copy runs and returns plausible rows that are not the answer;
  this lets the model check which one the question means. Decided from
  column names alone, leaving out bookkeeping columns such as `id`,
  `created_at` or `tenant_id` (at least three shared, and half of all
  columns or four fifths of the narrower table's), across every schema
  discovered on the connection.
- **Date formats of text and integer columns**: `discover_schema` samples
  date-like text and integer columns and records how they write dates (e.g.
  `%Y%m%d` for `'20150601'`) as `date_format` in table details and
  `oba:dateFormat` in the ontology, and GraphRAG shows it with the column.
  A format is recorded only when every sampled value reads in it
  unambiguously and is written exactly as stored. OBQC warns when a query
  compares such a column with a date written another way --
  `order_day >= '2015-06-01'` runs, compares text and silently returns the
  wrong rows -- and suggests the value in the column's form; for a range on a
  form that does not sort as dates (`%d.%m.%Y`), it suggests converting the
  column to a date in the query's dialect instead.
  `OBA_INFER_DATE_FORMATS=false` skips the sampling.
- **`AUTO_VALIDATE_RELATIONSHIPS`** (opt-in): `generate_ontology` checks
  every relationship inferred from column names against the data, as
  `validate_relationship` does for one, records the verdicts and reports them.
  A confirmed relationship then blocks fan-traps in `execute_sql_query` like
  a declared foreign key, instead of only warning, so warehouses without
  declared keys get the same protection. Ontologies generated in the
  background (`AUTO_ONTOLOGY`) are checked too, and so is one returned from
  cache, which gets the verdicts added. Verdicts are kept across
  regenerations and not measured again. Off by default, since each check
  scans both tables.

### Changed
- **A total grouped so that nothing repeats is no fan-trap**: OBQC blocked
  every measure taken across a one-to-many join, including credits summed
  per student across a bridge to courses, which counts each course once per
  student. A measured table's rows now count as kept once per group when its
  key and the grouping keys fix one row of every joined table, by declared
  primary keys and join equalities -- also under `GROUP BY ALL`, whose plain
  columns and stars are its keys; `GROUP BY s.full_name`, `ROLLUP`,
  `WITH TOTALS`, a name read as an alias that groups otherwise (also a
  scalar `WITH` alias, and in `WHERE`), ClickHouse's `arrayJoin`, and
  ungrouped totals are still blocked.
- **Relationships are inferred for columns of a composite key**: inference
  skipped every primary-key column, so a link table keyed by its two foreign
  keys (`student_courses`) got no inferred joins. Only a lone key column is
  skipped now.
- **Snowflake gets no application name**: the driver no longer sends
  `application=orionbelt-analytics`, since Snowflake keeps that setting for its
  registered partners; the connector's own default goes instead, as in
  OrionBelt Semantic Layer.
- **Relationships are inferred for prefixed tables**: inference from column
  names now finds a table behind a prefix: `customer_id` in `FACT_SALES`
  names `DIM_CUSTOMER`, and `building_id` in `OLD_ROOMS` names
  `OLD_BUILDING`, never `NEW_BUILDING`. A warehouse whose tables all carry a
  prefix got no inferred relationships before. Between copies it cannot
  choose, for a table's own key (`customer_id` in a keyless `OLD_CUSTOMER`),
  and for a compound name (`order_items` is no `items` table), it infers
  none.
- **Driver SQL is built with sqlglot, not string templates**: every driver's
  own metadata and sample queries (schema lists, BigQuery and Dremio
  `INFORMATION_SCHEMA` lookups, Snowflake and Databricks `SHOW` statements,
  `sample_table_data`) are built in `src/sql_build.py`, with names as quoted
  identifiers and values as escaped literals in each dialect's own syntax. A
  schema or table name containing a quote now stays a name. The user's own
  query, which drivers wrap for their syntax check, is still text, guarded by
  the read-only check.

### Fixed
- A second inferred relationship between the same two tables was dropped:
  `orders.billing_customer_id` and `orders.shipping_customer_id` were both
  named `orders_has_customers`, and only the first was kept. The second is
  now named after its column, as declared keys are.
- OBQC blocked every query grouped by position or with `GROUP BY ALL`:
  `SELECT user_id, COUNT(*) FROM orders GROUP BY 1` was rejected because
  `user_id` was "not in GROUP BY clause". A position now groups by the output
  it names, and `GROUP BY ALL` by every output outside an aggregate.
- DuckDB tables had no primary keys: duckdb_engine reflects none, so no
  DuckDB ontology carried `oba:primaryKey`. They are now read from DuckDB's
  own catalog.
- **BigQuery connects again**: the driver passed a `timeout` that
  google-cloud-bigquery's DB-API does not take, so every BigQuery
  connection failed with a `TypeError` before running a query.
- An inferred relationship to a table without a declared primary key pointed
  at an `id` column whether the table had one or not. It now points at the
  table's column of the foreign key's name (`customer_id`), else its `id`,
  and is not inferred when the table has neither.
- OBQC took a table qualified by its schema (`public.users`) for a CTE of
  the same bare name in scope, and checked none of its columns. A CTE is
  only ever named bare, so the qualified name is now checked as the table.

### Security
- **DuckDB reads files only where allowed**: a local DuckDB connection now
  has DuckDB's own external access switched off, so files and network
  locations outside `DUCKDB_ALLOWED_DIRECTORIES` are refused by the database,
  whatever the query looks like. Views that read CSV or Parquet files need
  their directories listed there; MotherDuck connections are not affected.
- **Tighter read-only SQL check**: `execute_sql_query` now also refuses
  SELECTs that call functions which change state, wait, or reach files, other
  databases or the network; row locks (`FOR UPDATE`/`FOR SHARE`);
  `SELECT ... INTO`; and on DuckDB, a file named in `FROM`. `EXPLAIN` must
  explain a read that would pass on its own, and `EXPLAIN ANALYZE` is refused
  because it runs the statement. A query the SQL parser cannot read is now
  refused rather than passed on unchecked, and so is one it can only keep as a
  raw command, unless that is `SHOW` or `DESCRIBE`. On DuckDB a query may name
  only tables and views in the database's catalog; on Snowflake, a sequence's
  `NEXTVAL` is refused.
- **Schema names in metadata queries**: BigQuery dataset names are checked and
  Databricks schema names quoted before they are written into SQL.
- **Read-only transactions**: PostgreSQL and MySQL queries now run in a
  read-only transaction, so the database itself refuses a write the checks
  cannot see.

## [2.3.1] - 2026-11-16

Patch release for the Docker image. PyPI installs already pick up the fixed
versions on upgrade, since the wheel does not pin its dependencies.

### Security
- **Dependency advisories cleared in the shipped tree**: `dnspython` 2.9.1 →
  2.9.2 (CVE-2026-128089) and `opentelemetry-api` 1.45.1 → 1.45.2
  (CVE-2026-126360), with `opentelemetry-sdk` 1.45.2 and
  `opentelemetry-semantic-conventions` 0.66b2 moving in step. Targeted
  upgrades, not a re-resolve. (#209)
  - The opentelemetry-api advisory reached the server: FastMCP parses the
    `traceparent` in every MCP request's `_meta` by default, and a crafted
    value took quadratic time, so any client that could reach the port could
    tie up the server. The v2.3.0 image shipped the affected version.
  - The dnspython advisory did not: its only path in is `email-validator`
    through pydantic, which never performs a DNS lookup here.

### Dependencies
- `sqlalchemy-bigquery` 1.18.0, `pymysql` 1.2.4, `kaleido` 1.5.1, `sqlglot`
  30.31.0. (#211)

### Internal
- Dev tooling: `ruff` 0.17.5, `pytest-asyncio` 1.5.0. (#211)

## [2.3.0] - 2026-11-12

### Added
- **Skills are `SKILL.md` folders, and you can serve your own.** The four
  shipped guides moved from `.claude/skills/<name>.md` to
  `.claude/skills/<name>/SKILL.md` with `name` and `description` frontmatter,
  the Agent Skills layout, and are served by FastMCP's
  `SkillsDirectoryProvider` at `skill://<name>/SKILL.md`, with a
  `skill://<name>/_manifest` and any supporting files beside them. The new
  `SKILLS_DIRS` setting names directories of your own skills to serve next to
  them, for example a glossary of business terms. A name clash keeps the
  shipped skill and logs a warning. The older `skill://<name>` URIs still
  return the same content. The server instructions and the fan-trap error
  now point at the new URIs, and list `analytical-workflow`, which they had
  left out. (#205)

### Fixed
- **The PyPI package and the Docker image now include the skills.** The
  wheel never shipped `.claude/skills/`, and `.dockerignore` left out all of
  `.claude/`, so both answered every skill read with "Skill not found". Only
  a source checkout served them. The release workflow now fails if a wheel
  is missing a shipped skill. (#205)

### Dependencies
- `snowflake-connector-python` 5.2.0, `databricks-sql-connector` 4.9.0,
  `pydantic` 2.14.3, `pandas` 3.1.1, `sqlglot` 30.29.0. (#203)

### Internal
- The README's FastMCP badge shows the `>=4.0.5` floor the project requires
  and links to `PrefectHQ/fastmcp`. (#201)
- Dev and CI tooling: `ruff` 0.17.4, `pytest-benchmark` 5.3.1,
  `pytest-asyncio` 1.4.1.post1, `docker/login-action` 4.8.0. (#202, #203,
  #204)

## [2.2.2] - 2026-11-02

### Fixed
- **Snowflake names reach the connector unchanged on snowflake-sqlalchemy
  2.1.** 2.1 no longer decodes `+` in the URL path and reads an encoded `/` as
  the database/schema separator, so the URL encoding added in 2.2.1 would
  have sent `MY DB` as `MY+DB` and failed on a schema containing `/`.
  Database, schema, warehouse and role now go to the connector as connection
  arguments, bypassing the URL. This also fixes **passwords containing a
  space**, which reached Snowflake with `+` in its place on every version.
  (#197)

### Security
- **Dependency advisories cleared in the shipped tree**: `authlib` 1.8.0 →
  1.9.2, `joserfc` 1.7.5 → 1.7.7, `dnspython` 2.8.0 → 2.9.1, `msgpack` 1.2.2 →
  1.2.4, `pyasn1` 0.6.4 → 0.6.5 and `oauthlib` 3.3.1 → 4.0.1. oauthlib 4 is
  reachable now that `databricks-sql-connector` 4.8.0 allows it, so the two
  oauthlib advisories the audit used to ignore are fixed rather than
  accepted. Targeted upgrades, not a re-resolve. (#196)

### Dependencies
- `snowflake-sqlalchemy` 2.0.0 → 2.1.0 (adds SQLAlchemy 2.1 support; this
  release still locks SQLAlchemy 2.0), `databricks-sql-connector` 4.8.0,
  `pydantic` 2.14.2, `sqlglot` 30.27.0, `onnxruntime` 1.31.1,
  `huggingface-hub` 2.4.0, `pyshacl` 0.40.2. (#196, #198)

### Internal
- Pre-commit hooks for black, isort, ruff, mypy and bandit run the versions
  locked in `uv.lock` (`uv run`), as CI does, so they can no longer drift.
  Three of them had stopped working on their own pinned versions. ruff
  replaces flake8, which is gone from the dev group. (#199)

## [2.2.1] - 2026-10-27

### Upgrade notes
- **Snowflake connects with the user's default role when `SNOWFLAKE_ROLE` is
  unset**, instead of always as `PUBLIC`. Every role inherits `PUBLIC`, so no
  access is lost; set `SNOWFLAKE_ROLE=PUBLIC` to keep the old behaviour.

### Fixed
- **`SNOWFLAKE_ROLE` is honoured.** It was read but never reached the
  connection, so every Snowflake connection ran as `PUBLIC` and tables granted
  to another role were invisible. Automatic reconnection keeps the role too.
  Database, schema, warehouse and role are now URL-encoded, so names with
  spaces, `/` or `&` reach Snowflake unchanged.

### Security
- **Dependency advisories cleared in the shipped tree**: `pillow` 12.3.0 →
  13.0.0, `fastmcp` 4.0.10 → 4.1.3, `certifi`, `opentelemetry-*` 1.44 → 1.45.1,
  and `filelock` 3.32.4 → 4.2.4. filelock 4 needs the Snowflake connector 5
  line, so `snowflake-connector-python` moves 4.8.0 → 5.1.0 and
  `snowflake-sqlalchemy` 1.11.1 → 2.0.0 (which drops `boto3`, `pyOpenSSL` and
  their dependencies, and pulls `protobuf` back to 6.33). Targeted upgrades,
  not a re-resolve. Supersedes #185 and #186.

### Changed
- **DuckDB 2.0.0** (from 1.5.6), plus minor and patch updates to
  `databricks-sql-connector`, `pandas`, `pyoxigraph`, `sqlglot` and `brotli`.

## [2.2.0] - 2026-10-19

### Upgrade notes
- **`MCP_TRANSPORT=sse` no longer starts the server.** Set `MCP_TRANSPORT=http`
  (or leave it unset) and point clients at `http://<host>:9000/mcp`. v2.1.0 has
  warned about this at every start.
- **Regenerate R2RML mappings used outside OBA.** Classes and properties in the
  mapping are now the ontology's own IRIs, and foreign-key properties may be
  named apart, so engines such as Ontop and queries over the old IRIs need the
  new mapping.
- **Authentication is opt-in.** Nothing changes until `MCP_AUTH=jwt` is set;
  see `docs/configuration.md#authentication`.

### Added
- **Bearer-token authentication (`MCP_AUTH=jwt`).** The HTTP transport can
  require a JSON Web Token on every request, verified by FastMCP's
  `JWTVerifier` against the issuer's JWKS or a key, with issuer, audience,
  expiry and optional scopes checked; other requests get HTTP 401. The token's
  issuer and subject identify the user, and sessions belong to theirs: another
  user's connection handle or MCP session is refused, and the sole-session
  fallback only sees the caller's own. `MCP_AUTH_RESOURCE_URL` advertises the
  issuer to MCP clients (RFC 9728). Off by default; unknown values or missing
  settings stop the server instead of running it open. Database credentials
  and the on-disk workspace are still shared per connection.

### Changed
- **OBQC weighs relationships by their evidence.** In schemas without
  declared keys -- most warehouses -- relationships are inferred from column
  names, and OBQC treated those guesses exactly like declared constraints. A
  fan-trap finding that rests only on an inferred, unchecked relationship now
  warns instead of blocking, and says so. `validate_relationship` verdicts
  now count: `confirmed` / `partial` make an inferred relationship block like
  a declared one, `target_not_unique` makes the join fan out from both ends
  (a lookup into a history table multiplies rows), and `refuted` removes the
  relationship. An aggregate joined to the "one" side of a guessed key gets an
  INFO note naming the assumption and the check that settles it. Evidence is
  taken from the relationship the join's columns use, disjointness axioms
  generated from guesses only warn, each SELECT is judged on its own, and a
  finding that only warns never stops a firmer one from blocking. Fan-trap
  findings carry `relationship` and `assumed`.
- **The R2RML mapping now speaks the ontology's vocabulary.** It named
  classes and properties on its own (`base:Orders`, `base:customer_id`), so
  an engine reading the mapping next to the ontology, such as Ontop, saw two
  unrelated vocabularies. Classes and properties are now the ontology's own
  (`ONTOLOGY_BASE_URI`); `R2RML_BASE_IRI` still names the row resources. The
  mapping's output changes: anything consuming the old IRIs must be updated.

### Removed
- **The SSE transport (`MCP_TRANSPORT=sse`).** Breaking. The MCP specification
  deprecated HTTP+SSE, and v2.1.0 warned about it at startup. The server now
  speaks streamable HTTP only, at `http://<host>:9000/mcp`; `MCP_TRANSPORT=sse`
  stops it at startup with that hint, rather than silently serving HTTP at a
  URL the client never asks for. The LibreChat, Vercel AI SDK and n8n
  examples connect over streamable HTTP.

### Fixed
- **OBQC reads every column of a composite key.** It took one of a
  relationship's key columns and ignored the rest, so a join on part of a
  composite key passed as valid. Columns are paired from the relationship's
  join conditions; a join must compare all of them to match, and fan-out
  evidence and suggestions use the whole key. A property is a composite key
  only when it names one constraint (`oba:constraintName`); separate keys
  sharing a property stay separate. `validate_relationship` refuses composite
  keys rather than record a one-column verdict for them, and refuses
  properties with several key columns but no constraint name, or one key
  column onto several referenced columns -- as ontologies saved by earlier
  versions hold -- since which key a verdict is about is
  unknown there; OBQC ignores verdicts already recorded on such properties.
- **Two foreign keys to the same table are two relationships.** Both were
  named `orders_has_addresses`, so billing and shipping address became one
  object property with two key columns, of which OBQC saw only one -- a join
  on the other could be judged against the wrong column. When a table has
  several keys to one table, each is now named after its columns
  (`orders_has_addresses_via_billing_address_id`,
  `orders_has_addresses_via_tenant_id_shipping_code`), and after the columns
  it references when even those are shared (`…_via_actor_to_email`), in the
  ontology and the R2RML mapping alike; single keys keep their names. Relationship
  descriptions keyed by column reach the right key, an enrichment naming only
  the two tables of such a pair is no longer applied to an arbitrary one, and
  no property chain is built through an ambiguous hop. Semantic names saved
  for such a pair under the old name do not carry over.
- **R2RML: every column keeps a predicate of its own.** Columns were named
  after the column alone, so all tables' `id` columns shared one predicate.
- **R2RML: foreign keys are joins.** They are referencing object maps onto
  the parent table's mapping, so composite keys and keys onto non-key columns
  map correctly, and the key column's value is mapped as well as the link.
- **R2RML: tables without a primary key no longer merge rows.** Their rows
  were IRIs built from the first column, whatever it held. Since warehouses
  rarely declare keys, a key-like column (`id`, `<table>_id`, `<table>_sk`) is
  now taken as the key -- the assumption relationship inference already makes
  -- and marked in the mapping as inferred. A table with neither is left out
  of the mapping, with a comment saying so.
- **R2RML: a composite foreign key is one join, and only one.** Drivers now
  record which constraint each key column belongs to (`constraint_name`), so
  the columns of one key are joined together and two keys onto the same table
  (`users.id`, `users.email`) stay apart. A column in several keys belongs to
  each of them: drivers stopped at the first, so a `tenant_id` shared by a
  billing and a shipping key was missing from the shipping join, which then
  matched other tenants' rows. Schemas saved before this carry no
  constraint; their key columns are taken one by one, and a join onto part of
  a composite key is left out rather than matching many rows. A declared key
  onto a unique column under a wider primary key is mapped. The ontology
  records each key's constraint (`oba:constraintName`), so readers such as
  OBQC can tell a composite key from separate keys sharing a property.
- **R2RML: a `#` vocabulary namespace is kept as given,** instead of
  becoming `#/` and missing the ontology's classes.
- **R2RML: table and column names keep their case.** They are delimited
  identifiers (`rr:tableName "\"SALES\".\"ORDERS\""`) instead of an unquoted
  `SELECT *`, which broke on case-sensitive names, e.g. on Snowflake.
- **R2RML: composite key parts are separated by `/`,** which R2RML encodes
  inside a value, instead of `-`, which it does not.

## [2.1.1] - 2026-10-05

### Fixed
- **Filtered schema search no longer drops matches.** ChromaDB searches
  with an approximate (HNSW) index, and schemas that repeat columns produce
  identical vectors, which leave that index poorly connected -- differently on
  each build. A search for one element type, e.g. tables, could then return
  fewer matches than exist (one of two tables). When a filtered search comes
  back short while more elements match, they are now ranked exactly, with the
  same distance ChromaDB uses. (#170)
- **SPARQL CONSTRUCT results no longer leak.** The server runs SPARQL in worker
  threads, and pyoxigraph results are bound to the thread that made them. The
  federation check's rdflib parse left reference cycles that kept a CONSTRUCT
  result alive past the call, so the garbage collector freed it later on
  another thread; pyoxigraph refuses that ("unsendable, but is being dropped
  on another thread") and the result leaked -- about 7 in 100 queries. The
  query now runs in its own frame, as SELECT already did, and only text leaves
  the worker. (#168)

### Changed
- Dependencies (lockfile only): snowflake-connector-python 4.8.0, duckdb
  1.5.6, cryptography 50.0.2, sqlglot 30.21.0, onnxruntime 1.30.0, tokenizers
  0.23.2, python-dotenv 1.2.4. (#169)

## [2.1.0] - 2026-10-03

### Upgrade notes
- **Token- and key-based connections rebuild their workspace once.** A
  connection is now identified by who it signs in as as well as where it
  points, so two credentials for one target never share a connection, schema
  cache or workspace. Databricks (by `current_user()`, so a rotated token keeps
  its workspace), Dremio with a PAT, BigQuery with a key and MotherDuck get a
  new workspace id; the previous workspace is left in place, not adopted.
- **`BIGQUERY_CREDENTIALS_JSON` is now used.** The driver accepted it and
  connected with the environment's default credentials instead. It now signs in
  with the key; a value that is not a JSON key naming its `type` refuses to
  connect rather than falling back.
- **`query_sparql` refuses `SERVICE`**, and queries rdflib's SPARQL 1.1 grammar
  cannot parse. Federated queries made the server request any endpoint a query
  named, internal hosts included.
- **`load_my_ontology` activates only ontologies that map to the database**
  (`oba:tableName` with `oba:columnName`). Others load for SPARQL only and the
  active ontology stays. An activated upload now takes precedence over the
  generated ontology; generating again or applying semantic names replaces it.
- **The Docker image is ~0.2 GB larger:** it includes both embedding models, so
  it needs no internet access at runtime.
- **Discovery without a schema uses the working schema, under its real name**,
  not `"default"`. Schema state an earlier version saved under `"default"` is
  not reused: the working schema is discovered afresh under its real name.
- **`oba:View` and `oba:ViewColumn` are `rdfs:Class`** in the OBA vocabulary
  (they were `owl:Class`), so the table shape no longer reports them as tables
  when the vocabulary is merged into validation.
- **Tool results carry a uniform `next_steps` list** (see Added); the older
  `next_step` string and `next_steps` dict shapes are gone from tool output.
- **SPARQL prefixes `rdf`, `rdfs`, `owl`, `xsd` and `oba` are predeclared**,
  as the `query_sparql` description always promised; a query's own `PREFIX`
  still wins. A syntax error in a query is now one warning line in the server
  log instead of an error with two tracebacks.

### Added
- **Every main tool's result names the most likely next call.** Read from the
  session's state (connected, working schema discovered, ontology active and
  enriched, GraphRAG ready): `next_steps`, a list of `{tool, arguments, why}`,
  in dict results, and a "Next step" section in text results. Only calls that
  will work are named -- GraphRAG tools only once GraphRAG is ready, naming
  only for the generated ontology -- and errors keep their own guidance.
  Replaces the scattered `next_step` / `next_steps` hints. (#166)
- **A working schema per connection.** Configured (`POSTGRES_SCHEMA`, new;
  `SNOWFLAKE_SCHEMA`, `DATABRICKS_SCHEMA`, `BIGQUERY_DATASET`, `MYSQL_DATABASE`,
  `CLICKHOUSE_DATABASE`, and their `DB_<NAME>_` forms) or else asked of the
  database at connect. `connect_database` names it ("qualify tables as
  sales.<table>"), `discover_schema()` and `generate_ontology()` without a
  schema use it, and it survives a workspace restore. Session-scoped: sessions
  sharing a database keep their own. (#164)
- **`validate_relationship`.** Checks a relationship the ontology states --
  declared, inferred or uploaded -- against the data with two read-only
  queries (key coverage, target uniqueness) and records the verdict
  (`confirmed`, `partial`, `refuted`, `target_not_unique`, `no_data`) on the
  relationship in the active ontology with new `oba:validation*` terms, in the
  RDF store and in the workspace, so a regenerated ontology keeps it.
  `graphrag_find_join_path` shows each join's verdict and warns about refuted,
  partial or non-unique joins. (#163)
- **Named databases.** `OBA_DATABASES` plus `DB_<NAME>_*` variables configure
  several databases on one server, each with a description; `list_databases`
  shows them (never credentials) and `connect_database(database=...)` connects
  by name. A type's unprefixed variables are their shared defaults. (#154)
- **Join discovery without declared keys.** GraphRAG's join graph includes
  relationships inferred from column names (high and medium confidence, marked
  with their confidence, never replacing a declared key), and a loaded
  ontology's relationships for the session that loaded it. (#153)
- **Business names steer every question.** `graphrag_query_context` searches
  the names applied with `apply_semantic_names` or
  `graphrag_add_semantic_context` alongside the schema's own, and says which
  one matched. (#160)
- **`GRAPHRAG_EMBEDDING_MODEL=multilingual`.** paraphrase-multilingual-MiniLM-L12-v2,
  so questions and schema names in different languages meet: German "Umsatz"
  finds a column named "Net revenue". 8-bit ONNX, pinned revision, SHA-256
  checked; no PyTorch. (#160)
- **MCP tool annotations** on every tool: read-only, destructive, idempotent,
  closed-world, so clients and approval layers can treat tools by what they do.
  (#157)

### Changed
- **The Docker image includes the embedding models** (all-MiniLM-L6-v2 and the
  multilingual model), fetched at build time with checksums verified. (#159, #160)
- **FastMCP 4.0.10** (from 4.0.5): resource URI-template encoding, binary
  contents kept in the response cache, JSON-schema constraints kept when a
  format is set. (#167)
- **Runtime performance.** Work moved off the event loop, repeated work cached,
  and six defects the measurements exposed fixed. (#146)

### Security
- **SPARQL federation refused** by two independent checks, a lexical scan and a
  parse with rdflib's grammar; checking runs inside the query timeout and off
  the event loop. (#157, #158)
- **No connection sharing across credentials** (see Upgrade notes). (#154)
- Dependency advisories: urllib3 2.8.0 (#155), pyjwt (#148); oauthlib
  advisories recorded as not reachable (#148, #149).

### Fixed
- **SHACL relationship shape skipped relationships missing a required
  annotation**: it selected nodes by `oba:relationshipType`, the annotation it
  requires. It now selects them by any OBA relationship annotation. (#165)
- **`query_sparql` failed on the prefixes it promised** ("Prefix not found"),
  costing the model a retry. (#162)
- **`apply_semantic_names` refreshed the default RDF graph** instead of the
  one the active ontology was loaded into with `graph_uri`. (#163)
- **Tables have identities that include their schema**, so two schemas holding
  a table of the same name are two tables in GraphRAG, in join paths and in
  search. (#147)
- **An uploaded ontology was ignored by OBQC** whenever a generated one existed.
  (#153)


### Fixed
- **Rediscovering a schema replaces what changed.** A schema is rediscovered
  precisely when it has changed, and two halves of the derived data kept the
  old state anyway. The vector store wrote batches with ChromaDB's `add`, which
  keeps the first write for an id it already holds, so a re-commented or
  renamed table kept answering searches with its old description. The
  relationship graph merged foreign keys, so a constraint dropped from the
  database kept offering a join path forever. Batch writes now replace, and a
  rediscovered table's foreign keys are replaced rather than merged. Tables
  outside the discovery, and anything not recorded as a foreign key, are left
  alone; the single-element `add`/`upsert` pair is unchanged. Two schemas
  holding a table of the same name still share one graph node, so a name
  last discovered under a different schema keeps its relationships rather
  than having another schema's discovery delete them.
- **A requested row limit now bounds the result.** The limit was applied by
  looking for the word `LIMIT` in the query text, so a string literal, a
  comment, or an explicit larger limit suppressed it: `limit=10` returned 6000
  rows with `limit_applied=false`, and every row was fetched and serialized.
  Two independent bounds replace that. The statement is limited from its parsed
  form, in the dialect's own syntax, and a query's own smaller limit is left
  alone. The driver fetches at most one row past the limit, so a statement that
  cannot carry a `LIMIT` still cannot materialize an unbounded result. A
  bounded result says so, and one that fits does not.

### Changed
- **A query is embedded once per retrieval, not twice.**
  `get_query_context` searches tables and then columns with the same text, and
  each search embedded that text itself. The vector depends on the text alone,
  so the identical string went through the model twice. It is now computed once
  and reused; a search called on its own still embeds its own query. Results
  and their order are unchanged.
- **Executing SQL no longer performs vector retrieval.** `execute_sql_query`
  embedded a query intent and searched the GraphRAG store before running the
  statement, then used the result for a single log line and discarded it.
  Nothing read it, not the executor and not OBQC. Retrieval stays available
  through `graphrag_query_context`, where it informs writing a query rather
  than running one. The `query_intent` argument is unchanged.

### Added
- **A connection handle, so a client without a transport session can work.**
  MCP 2026-07-28 removed protocol-level sessions and tells servers with state
  to mint a handle and take it back as an ordinary tool argument.
  `connect_database` now returns one (`ob_k2m9qa`), and all 28 tools accept it
  as the optional `connection` argument. A call finds its session by the
  handle, else by the MCP transport session, else -- unless
  `SESSIONLESS_FALLBACK=none` -- as the only live session that was itself opened
  without a transport session (never one that belongs to a transport session;
  logged as a warning on first use; multi-user deployments should set `none`).
  A handle that names no live session is an error (`unknown_connection`) and
  never lands in another session. Each handle is a user session of its own,
  with its own current schema and ontology state; sessions on one database
  still share the connection, schema cache and GraphRAG index. Clients on
  protocol versions up to 2025-11-25 keep working unchanged and are told their
  handle once, by `connect_database`. The handle is an address, not
  authentication.
  A caller that cannot be placed gets a plain refusal: the two session errors
  cross the tool boundary as `ToolError`, so the message that says how to
  recover reaches the model verbatim, survives `mask_error_details`, and is
  logged without a stack trace.
  The sessionless era is recognised by the protocol revision of the request,
  not by a missing session ID: FastMCP 4 reports a `ctx.session_id` there too,
  a fresh one per request, which would otherwise open an empty session on
  every call.
- **`graphrag_find_join_path` says when the path is not the only one.** It
  returned *a* shortest path and picked silently when several routes were
  equally short, although an order reaching a region through its customer or
  through its warehouse are two different questions. The result now carries
  `ambiguous` (always) and, when true, the `alternatives` with their joins and
  a note telling the model not to pick silently. Longer detours are not
  reported.
- **The user decides when the model overrides a fan-trap block.**
  `allow_fan_out=True` lets a model run a query OBQC blocked, and the inflated
  totals then arrive with only a warning. When that override actually
  downgrades a blocking finding, a client that advertises elicitation is now
  asked, naming the tables, whether to accept inflated totals. A no, or a
  dismissed question, withdraws the override: the query fails with the normal
  blocking verdict and `obqc_issues` tells the model to restructure rather than
  retry. A yes is recorded in the warning as "accepted by the user". Nobody is
  asked when nothing was overridden; a client that cannot be asked keeps the
  old behaviour. OBQC itself is untouched and stays deterministic.
- **`cleanup_workspace` asks before it deletes.** It removes every ontology
  version, the RDF store and the saved semantic models of a connection, for
  everyone using that database, and used to do so on a model's say-so alone. A
  client that advertises elicitation is now asked to confirm with a checkbox
  the user has to tick; declining, dismissing or accepting without ticking
  cancels, and nothing is deleted. On MCP 2026-07-28 the question is a multi
  round-trip request, on earlier revisions the tool waits for the answer, and
  in both it is asked before the connection's writer lock is taken. A client
  that cannot be asked keeps the old behaviour. `ask_to_confirm` in
  `src/handlers/confirmation.py` is reusable for other tools.
- **An ontology is parsed once per file, not once per call.** Parsing dominates
  `suggest_semantic_names`: 1.7s of the 1.9s a 400-table ontology costs. A
  2026-07-28 request runs the whole tool body once per round, so that was paid
  twice for one answer, and again on every repeat call. The review extraction is
  now kept on the connection whose workspace holds the file, keyed by the file's
  path, mtime and size, so a rewritten ontology misses and a stale one is never
  served. Measured on a two-round call: 2222ms down to 1186ms for 400 tables,
  536ms to 318ms for 100. Callers get a copy, so none can edit what the next one
  reads.
- **Cache hints for clients on MCP 2026-07-28.** The tool list, the resource
  list and resource reads now carry a `private` cache hint of
  `MCP_CACHE_TTL_SECONDS` (default 300, `0` to disable), so a client need not
  fetch them again on every turn. All of it is safe to keep: tools and skill
  files change only with a release, and every chart widget has its own URI.
  Handshake-era clients receive no hint.

### Changed
- **A request without an MCP session is refused, not pooled.** `get_session_id`
  used to fall back to a literal `"default_session"` (and before that to the
  session object's memory address). FastMCP 3 never takes that path inside a
  request, but the sessionless 2026-07-28 protocol era does: every such client
  would have shared one database manager, one ontology state and one GraphRAG
  manager. It now raises `SessionRequiredError` (`session_required`). First
  step of the stateless-protocol plan; a connection handle as a tool argument
  follows.
- **The database manager and schema cache are shared per connection.** They
  were owned per MCP session, although the manager connects with the server's
  own credentials and the cache is a set of facts about the database. A
  `ConnectionRuntime` per connection ID now holds both, and `ServerState` binds
  sessions to it: a second client on the same database joins a warm cache and
  an open connection instead of rebuilding them, and the manager is
  disconnected when the last session leaves. `connect_database` on a session
  that shares a runtime connects a fresh manager rather than reconnecting the
  shared one under the other sessions, and replaces the shared one only if it
  has lost its connection. Groundwork for clients without a transport session.
- **GraphRAG is shared per connection too; ontology state is not.** The
  GraphRAG manager, an index built from the schema, moved onto the same
  `ConnectionRuntime`. A GraphRAG initialisation keeps running when the session
  that started it closes while others still hold the runtime, and its result
  lands in the shared state; it is cancelled with the last holder. Ontology
  state stays per session on purpose: which ontology is active, a custom one
  from `load_my_ontology`, applied semantic names and the OBQC validator are a
  user's choices, and two people on one database may work with different
  ones. The current schema is per session as well.
- **Tools that rewrite shared state or the workspace are serialized per connection.**
  `discover_schema`, `generate_ontology`, `apply_semantic_names`,
  `load_my_ontology`, `reset_cache`, `cleanup_workspace`, `cleanup_old_versions`
  and the workspace restore inside `connect_database` hold the runtime's writer
  lock. Readers take no lock, and different databases do not wait for each
  other.
- **Progress messages go through one function.** All 64 `ctx.info` /
  `ctx.error` calls in the handlers now use `notify_client` in `src/utils.py`
  (the former `safe_ctx_info`, generalized). A notification that cannot be
  delivered, typically because the client already disconnected, no longer
  aborts the tool whose result was still on its way. It is also the single
  place to adapt when MCP Logging, deprecated in the 2026-07-28 revision, goes
  away. A test fails if a handler calls the context directly again.
  On FastMCP 4 the messages still travel through MCP Logging, which 2026-07-28
  deprecated; the SDK's per-connection warning about it is filtered, and only
  that one.
- **FastMCP 4 and MCP SDK 2.** `fastmcp[apps]>=4.0.5,<5`, which brings MCP
  2026-07-28. One server now serves both protocol eras and negotiates per
  client; clients on 2025-11-25 and earlier keep their transport session, and
  clients on 2026-07-28 use the connection handle above. Targeted re-lock:
  `fastmcp`, `fastmcp-slim` and `mcp` move; `mcp-types`, `httpx2`, `httpcore2`,
  `truststore` and the Emscripten-only `httpx2-jsfetch` arrive, all MIT or
  BSD-3-Clause; `httpx-sse` leaves. The audit workflow's `mcp-xray` pin moves
  to 1.5.0 with it, because 1.4.0 reads the SDK v1 model fields.
- **Rename suggestions keep working on both protocol eras.**
  `suggest_semantic_names` used `ctx.sample`, which FastMCP 4 removed. How the
  client's model is asked now follows from the era of the request: on MCP
  2026-07-28 the tool returns the sampling request and is called again with
  the answer (SEP-2322); on 2025-11-25 and earlier it asks over the connection
  that era still has, through the session call `ctx.sample` used to wrap, which
  is deprecated rather than removed. The response is identical either way, and
  the only requirement is that the client advertise a model. Clients that do
  not get the review path, unchanged. `SEMANTIC_NAMING_MODE=auto|input_required|review`
  replaces `ENABLE_SAMPLING`. The handshake-era path goes when Sampling leaves
  the specification, no sooner than twelve months out; the multi round-trip
  half is what remains.
- **`ENABLE_SAMPLING`.** Still honoured when `SEMANTIC_NAMING_MODE` is unset:
  `false` maps to `review` and logs a warning. MCP deprecated Sampling itself
  in its 2026-07-28 revision.
- **`MCP_TRANSPORT=sse`.** The MCP specification deprecated the HTTP+SSE
  transport in its 2026-07-28 revision. The server now logs a warning at
  startup when it is selected; it will be removed in a future release. Use
  `http` (streamable HTTP).

### Fixed
- **ROLLUP, CUBE and GROUPING SETS keep working on sqlglot 30.19.** Their
  members used to hang off separate args of the parsed `GROUP BY` node; from
  30.19 they are nodes inside its expressions. OBQC read only the old place, so
  every such query was reported as grouping by nothing and blocked with each
  selected column "not in GROUP BY clause". Both layouts are read now, and a
  test pins each so a future bump cannot reintroduce it.
- **A confirmation now names what it approved.** `cleanup_workspace` asks
  before deleting and `execute_sql_query` asks before a model's
  `allow_fan_out` override stands. Both then acted on whatever the session
  pointed at when the answer arrived. A `connect_database` while the question
  was open therefore deleted the *new* connection's workspace with approval
  given for the old one, or carried an acceptance of inflated totals to a
  different set of tables. The question now carries the connection it is about
  (in `request_state`, since the two rounds of a 2026-07-28 request are
  separate requests) and the caller re-checks it, so a changed connection
  cancels instead of proceeding. The question is asked before the
  connection's writer lock is taken, so a person thinking about it cannot
  block everyone else on that database; the wait for that lock is a second
  window, and the approval is checked again on the far side of it before
  anything is deleted. Deleting the files is a third: the in-memory state
  cleared afterwards is the deleted connection's, not whatever database the
  session has moved to, whose other sessions would have lost their warm
  cache and index.
- **A client that can only open URLs is no longer sent a form.** MCP 2026-07-28
  splits elicitation into form and URL kinds, and the SDK's capability check
  only tests that *some* elicitation was declared. A URL-only client was sent a
  checkbox it cannot render, so the question could never be answered. The
  declared kinds are read directly now; a client that declares neither predates
  the distinction and is still asked.
- **A connection id now identifies the database.** The fingerprint that names
  a connection's workspace read `database_type`, `host`, `port`, `database` and
  `schema`; no driver writes `database_type` (they write `type`), and the rest
  are absent from exactly the drivers that need something else. Two DuckDB
  files, two BigQuery datasets, two Dremio endpoints reached with a token, and
  PostgreSQL vs MySQL on one host and database all hashed to the same value.
  They shared a workspace, and — now that sessions share a connection runtime —
  the second connection was handed the first database's open manager, so its
  queries were answered by the wrong database. Every non-secret field the
  driver reports goes into the hash now. Credentials are excluded, so rotating
  a password keeps the workspace and no secret is hashed into a directory name.
  **Existing workspaces are renamed:** on the first `connect_database` after
  the upgrade, directories left under the previous id are adopted, provided the
  new id has none. Nothing is overwritten and nothing is deleted; the adoption
  is logged. A workspace is adopted only when the connection it records matches
  the database in hand: the id being replaced is the one that could not tell
  databases apart, so following it blindly would hand one database's ontologies
  to another and lose them for their owner. Ownership has to be *shown*: the
  old id must have encoded this database's own host, port and database name,
  and the workspace must record which database it belongs to, and record this
  one. That covers PostgreSQL, MySQL and ClickHouse. For DuckDB, BigQuery,
  Dremio, Snowflake and Databricks the old id was the same for every database
  of that kind — as is the name Dremio records, the constant `DREMIO` — so
  those workspaces are left where they are, with a log line saying so. The
  files are untouched and can be renamed by hand.
- **One session's discovery no longer redirects another's.** Sessions on the
  same database share the cached schema data, but `_last_analyzed_schema` — the
  default target of every tool called without an explicit `schema_name` — was
  shared with it. After A discovered `sales` and B discovered `hr`, A's next
  parameterless `generate_ontology()` targeted `hr`. The pointer is per session
  now; the cached data it points into stays shared. Discovering a schema that
  another session had already cached moves this session's pointer too: the
  client asked for that schema, whoever paid for the round trip.
- **Background initialisation stays with the database it was started for.**
  GraphRAG initialisation and `AUTO_ONTOLOGY` generation outlive the tool call
  that started them, and read the session lazily all the way through. A session
  that connected to another database meanwhile pointed them at the new
  database: the old database's index was installed as the new one's GraphRAG,
  its ontology loaded into the new database's RDF store and named as the
  session's ontology, and its metadata written into the wrong workspace. With
  GraphRAG shared per connection that would have reached every session on the
  new database. The work now takes its GraphRAG state and connection ID once,
  up front; the ontology task leaves a session that moved on alone, and still
  writes the file and metadata where they belong. A connection change also
  waits for the init tasks it cancels before the old RDF store is released.
- **A reconnecting client lost the RDF store.** The Oxigraph store was opened
  once per MCP session, but its RocksDB directory is per connection and takes
  exactly one handle. A new session on the same database (a chat client
  reconnecting, a second tab) could not open it while the previous session still
  held it, so `store_ontology_in_rdf`, `query_sparql` and every other
  store-backed tool failed with "Failed to initialize Oxigraph store" until
  that session was evicted, 30 minutes by default. `ServerState` now shares one
  handle per store directory across sessions and closes it when the last
  session lets go; `cleanup_workspace` detaches every session before deleting
  the directory and refuses to reopen it until the deletion has finished,
  so a concurrent session cannot get a handle whose files are being removed. `OxigraphStoreManager.close()` now actually releases the
  directory: pyoxigraph has no close(), so the LOCK was only freed when the
  manager happened to be garbage-collected.
- **Tool errors arrived as schema violations.** Six tools were declared to
  return a string while their handlers return an error dict on failure, so
  FastMCP published a string-only output schema and clients validating
  structured content rejected the error itself ("is not of type 'string'").
  The declarations now admit both, and `generate_chart` declares its image
  content list, which FastMCP cannot describe, so it publishes no output
  schema instead of rejecting image mode for lacking structured content.
  Affected: `connect_database`, `generate_ontology`, `apply_semantic_names`,
  `cleanup_workspace`, `store_ontology_in_rdf`, `add_rdf_knowledge`.

## [2.0.3] - 2026-08-31

No functional change — as with 2.0.2, not a line of `src/` differs, and the
tool surface stays at 28. This release ships the full dependency re-resolve
that 2.0.2 deliberately held back, so the Docker image is rebuilt on a current
tree rather than one carrying a year of drift.

### Changed
- **Full lockfile re-resolve.** 127 packages moved, ten left the tree, one
  arrived. Eighteen major-version jumps reach the production closure —
  `protobuf` 6 → 7, `rpds-py` 0.27 → 2026.6.3, `websockets` 15 → 17, `rich`
  14 → 15, `markdown-it-py` 3 → 4, `kubernetes` 35 → 36, `packaging` 25 → 26,
  `pycparser` 2 → 3, `simplejson` 3 → 4, `more-itertools` 10 → 11, `cachetools`
  6 → 7, `attrs` 25 → 26, `importlib-resources` 6 → 7, `rich-rst` 1 → 2, and
  the date-shaped `certifi`, `pytz`, `tzdata`, `pywin32`. Four more are
  development-only. Held back from 2.0.2 on purpose: a security fix that had to
  ship was not the place to also move 127 packages. (#125)
- **`zstd` 1.5.7.3 is gone**, which upstream had yanked as "buggy — not thread
  safe" and which `uv` warned about on every resolve. It left the tree as a
  consequence of the re-resolve rather than needing separate handling. (#125)

### Fixed
- **Three third-party licences were recorded incorrectly** and are now right.
  `cffi`, `greenlet` and `simplejson` have adopted PEP 639 licence expressions,
  and what they declare disagrees with what their previous classifiers implied.
  The notices generator failed closed on all three rather than guessing — the
  first time that gate has fired on real input — and each was resolved by
  reading the package's own shipped licence text: `cffi` MIT → **MIT-0** (its
  `LICENSE` reads "MIT No Attribution" and omits the attribution clause),
  `greenlet` MIT AND Python-2.0 → **MIT AND PSF-2.0** (`LICENSE.PSF` is the
  Python Software Foundation licence, covering the files derived from Stackless
  Python), and `simplejson` MIT → **MIT OR AFL-2.1** (dual-licensed, per
  `LICENSE.txt`). None is copyleft, so no new written notice is owed. (#125)

### Removed
- **`docutils` has left the dependency tree**, retiring the
  `LicenseRef-Docutils-Mixed` entry — one fewer bundled dependency with
  obligations beyond attribution. `THIRD_PARTY_NOTICES.md` now covers 190
  packages, down from 197. (#125)

## [2.0.2] - 2026-08-31

No functional change — not a line of `src/` differs from 2.0.1. This release
exists to get patched dependencies into the **Docker image**, which bundles the
whole production closure and is only ever built on a version tag. The PyPI
wheel is unaffected either way: it declares its dependencies rather than
bundling them, so an installer already resolves the fixed versions.

### Security
- **Nine transitive dependencies carrying published advisories were upgraded**:
  `pyjwt` 2.10.1 → 2.13.0, `urllib3` 2.5.0 → 2.7.0, `mcp` 1.26.0 → 1.29.1,
  `pyasn1` 0.6.3 → 0.6.4, plus `click`, `idna`, `msgpack`, `pygments` and
  `requests`. That takes the production tree from 26 advisories across ten
  packages to 4 across one. Deliberately targeted rather than a blanket
  re-resolve, which would have moved 144 packages across 23 major versions for
  no security benefit. (#113)
- **`chromadb` stays at 1.5.9**, which is the remaining 4. There is nowhere to
  go: all four of its open advisories (CVE-2026-45829, -45830, -45831, -45833)
  report no patched version, and 1.5.9 is the newest release published. None is
  reachable from here in any case — every one targets the ChromaDB *server's*
  HTTP API, while GraphRAG uses `PersistentClient` in embedded mode against a
  local file and never exposes that surface. Tracked for whenever upstream
  ships a fix. (#112)
- **Nine development-only dependencies with advisories were upgraded** in the
  same sweep: `virtualenv` 20.33.1 → 21.7.7, `setuptools` 80.9.0 → 84.0.0,
  `python-socketio` 5.13.0 → 5.16.4, `python-engineio` 4.12.2 → 4.14.0,
  `werkzeug` 3.1.1 → 3.1.8, `marshmallow` 4.0.1 → 4.3.1, `nltk` 3.10.0 →
  3.10.3, `flask` 3.1.2 → 3.1.3 and `brotli` 1.1.0 → 1.2.0 — all reached
  through `locust`, `safety` and `pre-commit`. None ships in the wheel or the
  image, and the production tree is byte-identical with and without them, so
  this changes nothing about the released artefacts; it clears the alert list
  and keeps the contributor toolchain clean. (#116, #118–#123)
- **Dependabot security updates and alerts are now enabled** on the repository.
  The weekly version updates already configured only bump dependencies declared
  in `pyproject.toml`, so every transitive package above — production and
  development alike — was invisible to them. Enabling it immediately surfaced
  the nine development advisories in this release, which had gone unreported.

With those two sweeps, the whole locked tree is free of known advisories apart
from the four unfixable `chromadb` ones.

### Changed
- **Every GitHub Action is pinned to a commit SHA** with a comment naming the
  exact patch release it was cut from, and every workflow now runs with a
  read-only token by default; the PyPI job keeps its `id-token: write` alone.
  `scripts/check-action-pins.sh` resolves each pinned tag upstream and fails
  when the commit it names is not the one pinned, which is what distinguishes a
  real version bump from a hash quietly swapped for one taken from a fork. It
  runs as a required `pins` check on every pull request and as the first step
  of both publishing workflows, before any other action can touch the
  workspace. Build-affecting only — nothing here changes the published
  artefacts. (#111)

## [2.0.1] - 2026-08-29

No functional change. This release exists so the published artefacts carry the
third-party attribution the Docker image owes, and to ship three weeks of
accumulated dependency updates.

### Added
- **Third-party attribution.** `THIRD_PARTY_NOTICES.md` indexes every bundled
  dependency with its SPDX licence, generated from the locked production tree
  by `scripts/gen-third-party-notices.py`. The Docker image bundles the whole
  production closure, so publishing it redistributes ~197 packages plus a
  Debian base and chromium, and the MIT/BSD/Apache-2.0 attribution clauses
  apply to it in a way they never did to the PyPI wheel, which only declares
  its dependencies. (#104)
- **Verbatim licence texts in the image** at `/app/licenses/THIRD_PARTY_LICENSES.txt`,
  collected at build time from each package's own distribution, alongside the
  Debian copyright files already under `/usr/share/doc/`. Packages that ship no
  licence file of their own carry a notice naming their licence, upstream
  source and recorded attribution; a package covered by neither fails the
  build rather than being dropped silently. (#104)
- **Written notices for the four dependencies with obligations beyond
  attribution**: psycopg2's LGPL-3.0 source offer, the CC-BY-SA 4.0 data
  bundled in wordfreq (with the Google Books Ngrams and SUBTLEX credits it
  requires), the MPL-2.0 file-level copyleft in certifi/orjson/tqdm, and
  docutils' mixed per-file terms. (#104)
- **A CI gate** that fails on stale notices, a missing licence text, or a new
  copyleft dependency that nobody has read — the path such an obligation would
  realistically take into this repo, given how much of the dependency tree
  moves by automated bump. (#104)

### Changed
- The project licence is now declared per PEP 639 as the SPDX expression
  `BUSL-1.1`, replacing the deprecated (and now mutually exclusive) `License ::`
  classifier. The wheel carries `LICENSE` and `THIRD_PARTY_NOTICES.md` under
  `dist-info/licenses/`. No change to the licence itself. (#104)
- Dependency updates, including cryptography 49 → 50, fastmcp 3.4.7, and the
  python-minor-patch group. (#99, #100, #101, #102, #103)

## [2.0.0] - 2026-08-08

Database views become first-class, and the ontology learns which columns can
actually be aggregated. Both change what `execute_sql_query` accepts, hence the
major version — though the practical break is narrow, and one of the two
changes only ever *unblocks* queries. Tool surface unchanged at 28 tools.

Also fixes the **DuckDB driver, which could not connect at all** in 1.8.0.

### Breaking Changes
- **`SUM()` of a key or a non-numeric column is now rejected.** `SUM(order_id)`
  returns a number with no meaning, and OBQC previously allowed it. Queries
  that ran before and depended on this will now fail. Blocking is limited to
  classifications the ontology records as `structural` — certain by
  construction. Name-pattern classifications (e.g. `SUM(unit_price)`) attach as
  warnings and never block. (#96)
- **A view cannot be joined.** A view has already applied its own joins and
  grain and carries no key, no foreign keys and no declared cardinality, so a
  join to one cannot be validated — and an unvalidatable join between an
  aggregate view and a fact table is what silently multiplies rows. Note this
  breaks nothing that previously worked: before this release *every* view query
  was rejected outright, so the net effect is strictly more queries succeed.
  (#94)

### Added
- **Database views are discovered and indexed.** Every `information_schema`
  driver filtered discovery to `table_type = 'BASE TABLE'`, so views never
  reached the ontology — and OBQC blocks any table the ontology does not
  describe. Every query against a view failed with "Table 'v_x' not found in
  ontology", the same false-positive class fixed for catalog tables (#83) and
  CTEs (#87). Implemented for all eight drivers. (#94)
- **Views are searchable in GraphRAG** as their own element type, carrying the
  view body — analyst-authored SQL naming the measures and joins someone
  already validated. Measured on a sales schema, "which clients have the best
  profit margin" moved from an irrelevant top hit (`clients.name`, on a query
  vector with one non-zero dimension) to `v_profit_margin` at 0.605.
  `graphrag_search(element_type="view")` filters to them. (#94)
- **Views are modelled in the ontology as `oba:View`**, typed apart from
  `owl:Class`, with columns as `oba:ViewColumn` and provenance as
  `oba:derivedFrom`. The typing is load-bearing: every consumer that reads
  tables looks for `owl:Class` carrying `oba:tableName`, so a view modelled as
  an ordinary class would be picked up as a base table by each of them and
  would have to be excluded again, rule by rule. Distinct types make the
  separation structural. (#95)
- **View columns come from the database catalog**, not from parsing the view
  body. `information_schema` knows the output of `SELECT *` and of an explicit
  `CREATE VIEW v (a, b)` header; parsing gets the second wrong and abandons the
  first. OBQC can therefore column-check a `SELECT *` view, which it previously
  had to leave unchecked. (#95)
- **Per-column measure semantics** — `oba:measureType`
  (`additive`/`semi_additive`/`non_additive`/`attribute`), `oba:measureBasis`
  and `oba:measureReason`. Additivity is a property of a column, not of a
  table: a denormalized table holds additive measures beside dimension
  attributes, which no table-level role can express. Classified
  deterministically with **no LLM call** — structural facts first (a key is an
  identifier; a non-numeric column cannot be summed), then column-name
  patterns. A column matching neither is left unannotated rather than assumed
  additive. (#96)
- **`oba:tableType` accepts `"mixed"`** so a denormalized table can be labelled
  honestly. It remains advisory; what may be aggregated is decided per column.
  (#96)

### Fixed
- **The DuckDB driver could not connect at all.** `connect_args={"timeout":
  ...}` is a `TypeError` inside `duckdb.connect()`, which accepts only
  `(database, read_only, config)`, so `connect()` returned `False` for every
  path including `:memory:`. There were no DuckDB tests, which is why CI never
  saw it; this release adds eight running against a real in-process database.
  (#94)
- **The metadata cache served a previous connection's answers.** Cache keys are
  `operation:schema` with nothing identifying the connection, and while
  `disconnect()` cleared the cache, the eight `connect_*` paths did not.
  Connecting to a second database answered `get_tables("public")` from the
  first for the full 5-minute TTL. Not a views bug — `get_tables()` had the
  same hole since long before views existed. Driver assignment now routes
  through one place that invalidates. (#94)
- **A view listed itself among its own sources.** DuckDB returns the whole
  `CREATE VIEW` statement, whose target parses as an ordinary table. (#95)
- **View lineage ignored the SQL dialect.** sqlglot handles Snowflake
  semi-structured access, BigQuery structs and ClickHouse aggregates without
  complaint, and fails on a Snowflake body read as PostgreSQL — so the dialect,
  not the SQL, was the difference between lineage and silence. (#95)
- **ChromaDB statistics omitted element types.** The per-type breakdown
  hard-coded three types, silently dropping views and — since 1.8.0 —
  `semantic_context`. Now sourced from a single `ELEMENT_TYPES` tuple. (#94)
- OBQC no longer misreads a CTE that shadows a base table as that table when
  judging aggregation. (#96)
- Inferred foreign keys are recognised as identifiers. ClickHouse has no
  foreign keys at all and BigQuery and Dremio rarely declare them, so without
  this every key on those engines read as an unclassified numeric. (#96)
- Numeric SQL types are matched by token, not substring or word boundary. Both
  of those fail on real dialect spellings in opposite directions: `int` is a
  substring of `POINT`, while `INT64`, `UInt64` and `HUGEINT` contain no
  numeric word at all — the latter misreading every measure on four supported
  engines as an attribute. (#96)
- An **unrecognised** SQL type is now left unclassified rather than assumed
  non-numeric. Assuming made an unfamiliar type name a blocking error on a
  valid `SUM`, which no amount of further enumeration would have fixed. (#96)

### Internal
- Verified end-to-end against a real PostgreSQL 17 — view discovery through
  `pg_catalog.pg_views`, catalog columns through both `SELECT *` and an
  explicit column header, lineage, OBQC isolation and query execution.
  Previously only DuckDB had been exercised.
- `ontology/spec.md` documents the view and measure vocabularies (§6.7, §7.4–7.6),
  including that a column carrying no `oba:measureType` MUST NOT be read as
  additive.
- 907 tests, up from 795.

## [1.8.0] - 2026-08-05

Feature release centred on OBQC correctness and GraphRAG schema search. **OBQC
now blocks fan-traps instead of warning about them** — see Breaking Changes.
Six OBQC false positives that blocked valid SQL are fixed, schema search moved
from TF-IDF to semantic embeddings, and the per-version retention mechanism
records the data it was always meant to clean up. Tool surface grows from 26 to
28 tools (`add_semantic_context`, `cleanup_old_versions`).

### Breaking Changes
- **A detected fan-trap now fails the query.** `execute_sql_query` returns
  `success: false` with structured fan-trap data instead of executing and
  attaching a warning. Pass `allow_fan_out=true` to run one anyway. The single-
  child case was previously invisible entirely: the rule counted fan-out joins
  and said nothing below two, so `SUM(sales.amount)` across one 1:many join
  returned a silently multiplied total with zero warnings. (#88)

### Added
- **Semantic embeddings for GraphRAG schema search.** Schema elements were
  embedded with TF-IDF, which matches literal terms only — a query like "which
  products are most profitable and get returned the most" produced an all-zero
  vector (no stemming, `profitable` in no schema text), collapsing the ranking to
  index insertion order. Search now uses semantic embeddings, so questions match
  meaning rather than exact tokens. (#79)
- **`add_semantic_context(target, context)`** — clients can write business
  vocabulary into the semantic index for a table or column, so questions about
  "profit", "margin" or "churn" have something to land on when the real column is
  named `unitcost`. On a sales schema, the profit-margin query's top hit moved
  from `sales.unitcost` (0.261) to the annotated `sales.salesamount` (0.567).
  (#82)
- **Applied semantic names are indexed into GraphRAG.** `apply_semantic_names`
  wrote business vocabulary into the ontology and nowhere else, so the enrichment
  was invisible to search; each applied suggestion is now mirrored into the
  semantic index tagged `source="ontology"`. (#81)
- **Per-version retention now records versions.** `DataCleanupManager` had the
  cleanup half only — every reference to the version list was a read, so
  `get_versions_to_cleanup()` returned `[]` unconditionally and the mechanism
  provably did nothing. `discover_schema`, `generate_ontology` and GraphRAG init
  now open and fill in version records, opening a version archives its
  predecessor, and pre-existing workspaces are seeded rather than orphaned. Adds
  the `cleanup_old_versions` tool. (#73, closes #68)
- `docs/obqc-overview.md`, indexed from the README. (#86)

### Fixed
- **OBQC blocked database catalog queries.** Every referenced table had to be in
  the ontology, which describes user data only, so
  `SELECT table_name FROM information_schema.tables` failed with "Table 'tables'
  not found in ontology". The qualifier was being discarded by `_extract_tables`,
  so a catalog reference was indistinguishable from a user table even in
  principle; qualifiers are now kept and known catalog schemas exempted. (#83)
- **Six OBQC false positives that blocked valid SQL**: CTE names reported as
  missing tables; `ROLLUP`/`CUBE`/`GROUPING SETS` flagging every selected column
  as absent from the GROUP BY; `USING`/`NATURAL`/comma-joins reported as
  Cartesian products; window functions counted as grouping aggregates; and date
  literals warned as `date vs string` type mismatches. Alias-qualified columns
  were never resolved (a false *negative*). (#87)
- **SELECT aliases referenced from ORDER BY.** `SELECT SUM(total) AS revenue FROM
  orders ORDER BY revenue DESC` was rejected with "Column 'revenue' not found in
  any referenced table" — the most common analytical query shape could not run at
  all. Aliases used from `ORDER BY`, `GROUP BY`, `HAVING` and `QUALIFY` now
  resolve. (#84)
- **Validation rules now apply per SELECT, not query-wide.** `parsed_tables`,
  `parsed_columns` and `has_aggregation` were flat query-wide state gathered with
  `find_all` over the whole tree, so a subquery poisoned the outer scope:
  `SELECT id FROM users WHERE id IN (SELECT user_id FROM orders)` was rejected as
  a Cartesian product (two tables, zero joins in total). Present since the
  initial commit. (#86)
- **Fan-out judged per join direction.** The heuristic asked whether the joined
  table was on the "many" side of *any* relationship anywhere in the schema
  rather than of the join at hand, and counted relationships instead of joins —
  so a correct `sales → clients → countries` chain drew "2 one-to-many joins with
  aggregation". (#85)
- **SPARQL queries the union of named graphs by default.** Ontologies always load
  into a named graph, but all three pyoxigraph call sites left
  `use_default_graph_as_union` at `False`, so an unwrapped pattern matched the
  empty default graph — zero rows, no error, and the tool description and
  docstring both taught the failing shape. SELECT, ASK and CONSTRUCT now span
  every loaded schema. (#77)
- Tier B audit: error handling, async correctness and timestamp handling. (#67)

### Changed
- `fastmcp` bumped to 3.4.5 (lockfile only; the existing
  `fastmcp[apps]>=3.3.1,<3.5` constraint already permitted it). (#76)
- Dependency refresh across the `python-minor-patch` group. (#57, #59, #89)
- Removed the dead `MCP_SHUTDOWN_TIMEOUT` setting. `server.py` wrote it into the
  environment and nothing — not fastmcp, mcp, uvicorn or starlette — ever read it
  back; the comment's "default 5" did not exist either (fastmcp hardcodes
  `timeout_graceful_shutdown=2`). Both `.env.template` and the docs presented it
  as a working knob. (#78)

### Internal
- Cleanup computes its survivor set once per run instead of per deletion
  candidate, dropping an O(candidates × schemas × versions) scan and removing an
  order dependency in the ChromaDB ownership guard. (#75)
- `test_evict_idle_sessions` had never executed — `TestServerState` was a plain
  `unittest.TestCase` holding an `async def`, so unittest discarded the coroutine
  and reported a pass. Switched to `IsolatedAsyncioTestCase`. (#74)
- Ruff modernization rules adopted with an explicit lint select; all findings
  fixed. (#65, #70)
- Dev dependencies migrated to PEP 735 dependency groups; black 26.5, pytest 9.x,
  isort 8.0.1, mypy 2.3.0, pre-commit 4.6.1; unused `testcontainers` dropped.
  (#58, #60, #61, #64, #71, #72, #90, #91)

## [1.7.2] - 2026-07-15

Bug-fix release. Charting broke for anyone installing on pandas 3, which a fresh
install already resolves — the dependency floors are unbounded, so this affected
1.7.1 as published. No MCP tool surface changes (still 26 tools, same signatures).

### Fixed
- **Line-chart datetime axes lost `type="date"` under pandas 3.** The
  time-series axis enhancement was gated on a literal `datetime64[ns]` dtype;
  pandas 3 parses to `datetime64[us]`, so the check silently stopped matching and
  the axis rendered untyped — no error, just a wrong axis. Now matched with
  `pd.api.types.is_datetime64_any_dtype`, which is resolution-agnostic (and was
  already used for the same purpose elsewhere). (#54)

### Changed
- Allow `fastmcp[apps]` 3.4.x (`>=3.3.1,<3.5`). This is the only dependency
  constraint that moves for installers; the pandas/sqlglot/cryptography floors are
  unchanged. (#47)
- Docker image moves to **Python 3.14**. The base image tag is now the single
  source of truth for the image's interpreter (`UV_PYTHON` pinned to it), so a
  base bump can no longer leave uv building the virtualenv against a different
  Python. (#50)
- OBQC accepts sqlglot 30's `Expr`. `Expr` is a new base class of `Expression`
  and `parse_one` returns the wider type; the validator helpers now take
  `exp.Expr`. Types only — no behavior change. (#52)
- Dependency refresh: sqlglot 30.12.0, pandas 3.0.3, cryptography 49.0.0, plus 20
  minor/patch bumps. (#45, #49, #52, #55)

### Internal
- Dependabot now watches uv, GitHub Actions, and Docker. (#42)
- CI tests on both Python 3.13 and 3.14, covering the supported `requires-python`
  range rather than a single pinned version. (#50)
- Docker image changes are gated by a build **and smoke test** (venv interpreter
  resolves, `src.main` imports, server boots and serves) — the image previously
  was not built at all until a release tag, so a broken one surfaced as a failed
  publish. (#51, #53)

## [1.7.1] - 2026-06-26

Bug-fix release centered on the RDF/SPARQL store, which had broken against the
resolved pyoxigraph version. No MCP tool surface changes (still 26 tools, same
signatures).

### Fixed
- **RDF/SPARQL store repaired for pyoxigraph 0.5.x.** `query_sparql` (SELECT),
  `query_sparql_ask` (ASK), and `add_triple`/`add_knowledge` raised at runtime
  because they used 0.3.x APIs removed in the resolved 0.5.x. Migrated to `Quad`,
  `QuerySolutions.variables`, and `bool(QueryBoolean)`. (#39)
- **Ontology version cleanup now deletes RDF triples.** Added
  `OxigraphStoreManager.delete_graph()`; cleanup previously called a nonexistent
  method and left stale triples in the store. (#39)
- **Consistent RDF named-graph URIs.** Manual storage, auto-persistence,
  semantic-name persistence, and export/download now share a single
  `schema_graph_uri()` helper, so a manually stored ontology is no longer
  invisible to RDF export. (#39)
- **`query_sparql` timeout is now enforced (best-effort).** `timeout_seconds`
  previously had no effect; it now unblocks the caller when the timeout elapses
  (the underlying query may keep running, as pyoxigraph exposes no native
  cancellation). (#39)
- **Safe Oxigraph store open.** A locked store no longer has its RocksDB `LOCK`
  auto-deleted on open failure (which risked two-process corruption); the error
  propagates with recovery guidance. (#39)
- CONSTRUCT serialization uses `RdfFormat.TURTLE` instead of a deprecated MIME
  string. (#39)

### Changed
- Pinned `pyoxigraph>=0.5,<0.6` and upgraded to 0.5.9. (#39)
- `src/` now passes strict mypy; the mypy check is a blocking CI gate (was
  advisory). (#37)
- Author email updated to info@ralforion.com. (#33)

### Added
- Deterministic MCP tool-surface audit workflow (`mcp-xray`) in CI, rendering its
  report to the run summary. (#35, #36)
- Docker Hub badges and publish workflow. (#34)

## [1.7.0] - 2026-06-22

Architecture-review release: correctness fixes, stronger SQL safety, and a large
internal refactor of the registration layer. No MCP tool surface changes (still
26 tools, same signatures).

### Added
- **Driver/dialect registry** (`src/drivers/registry.py`) — a single source of
  truth mapping each `db_type` to its driver class and sqlglot dialect.
  `SUPPORTED_DB_TYPES`, the driver classes, and OBQC's dialect map now all derive
  from `constants.DB_SQLGLOT_DIALECTS`, so they can no longer drift apart.
- **Parser-based SQL safety gate** (`security.analyze_sql_statement`) — sqlglot
  validation is now the primary read-only/single-statement check, run ahead of
  the regex first-filter.
- **Typed `HandlerContext`** — handlers receive one request-scoped services
  object instead of many helper keyword arguments.
- CI workflow enforcing ruff, black, isort and pytest (mypy advisory).

### Changed
- **OBQC dialect parity** — `bigquery`, `duckdb`, `databricks` and `mysql` are
  now validated with their own sqlglot dialect instead of silently falling back
  to the PostgreSQL dialect.
- SQL validation now catches write/DDL operations hidden after a CTE
  (`WITH x AS (...) INSERT ...`) and no longer mis-flags a semicolon inside a
  string literal (`WHERE name = 'a;b'`) as multiple statements.
- **Refactor (no behavior change):** split the 1,237-line `main.py` into
  `server_state.py`, `resources.py` and `tool_types.py`; decomposed the
  1,466-line `handlers/ontology.py` into focused
  generation/semantic/io/artifacts modules.
- Repository formatted with black + isort; tooling aligned to Python 3.13.

### Fixed
- **AUTO_ONTOLOGY** background generation called a non-existent generator method
  and silently produced nothing; it now generates the ontology correctly.
- Artifact downloads (`download_artifact`) honor an explicit `schema_name` and
  read that schema's per-schema state instead of the currently active schema.
- RDF-store auto-restore on `connect_database` no longer fails with an
  AttributeError on RDF-enabled workspaces.
- Startup banner reports the real registered tool count (was a stale `23`).

## [1.6.0] - 2026-06-15

### Added
- **Graph reasoning surface over the generated ontology** (`design/PLAN_graph_reasoning.md`):
  - **`oba:joinsTo` shared join predicate.** Every declared or inferred many-to-one foreign key now also emits a single directed `oba:joinsTo` edge between the table classes (finer grain → coarser grain). A single SPARQL property path `?from oba:joinsTo+ ?to` answers directed reachability across all FKs without enumerating each per-FK object property. Declared in `ontology/oba.ttl` (vocabulary bumped 0.1 → 0.2).
  - **`reachable_from` MCP tool** — the dimension-capable tables for a query anchored on a table (many-to-one closure): coarser-grain tables joinable without row multiplication, safe to GROUP BY / filter on.
  - **`measurable_from` MCP tool** — the measure-capable tables (one-to-many closure, the inverse): finer-grain tables that fan out the anchor and must only be aggregated, never used as dimensions at this grain. Both closures are cycle-safe.
  - **`plan_composite_query` MCP tool** — advisory Composite Fact Layer (CFL) decomposition: detects whether the requested facts are independent grains (disjoint siblings) requiring a `UNION ALL` composite, and returns the leg roots, conformed (shared) GROUP BY dimensions, and per-leg NULL-pad sets. Advisory only — OBA does not compile SQL; defer compilation to OrionBelt Semantic Layer when connected.
  - **Optional in-process SHACL validation.** When `pyshacl` is installed, `generate_ontology` validates the generated ontology against `ontology/oba-shacl.ttl` and surfaces violations as a non-blocking warning (gated by `OBA_SHACL_VALIDATE`, default on). Gracefully no-ops when the dependency or shapes file is absent.

### Changed
- **OBQC fan-trap detection is now grounded in the ontology's own `owl:disjointWith` axioms** (sibling facts sharing a dimension) instead of only re-deriving the risk from the relationship heuristic. When disjoint facts appear together in an aggregating query, OBQC cites the actual disjoint tables and recommends a Composite Fact Layer (UNION ALL). The relationship heuristic is retained as a fallback when no disjointness axioms are present.

## [1.5.3] - 2026-06-10

### Changed
- **Constrained MCP tool string parameters at the input boundary.** Enumerated parameters now use `Literal` types (`db_type`, `cache_type`, `artifact_type`, `source`, `chart_type`, `chart_style`, `sort_order`, `output_format`, `element_type`), free-text and identifier parameters carry `max_length` bounds, and filename/model-name parameters reject path separators — so invalid, oversized, or path-traversing arguments are rejected before reaching a handler, and the constraints are published in each tool's JSON schema. Handlers keep their existing runtime validation as defense-in-depth. `save_semantic_model` additionally reduces `model_name` to a bare filename component so it can never escape the models directory.

### Fixed
- **Aligned all documentation with the registered tool set.** Removed references to four tools that were advertised but never registered (`validate_sql_syntax`, `download_ontology`, `list_tables_sparql`, `diagnose_connection_issue`) across the README, `docs/`, Claude skills, and all 8 integration guides, replacing them with registered equivalents (`execute_sql_query`'s built-in validation, `download_artifact`, `query_sparql`). Completed `docs/tools-reference.md` to cover all 23 tools (was 16). Corrected stale tool counts (README 32, startup banner 22 → 23).
- **Resolved all pre-existing lint findings** (ruff: unused imports, f-strings without placeholders, unused locals, redundant imports; intentional late imports annotated with `# noqa: E402`). `ruff check .` is now clean.

### Added
- `scripts/bump-version.sh` — bumps the version across all files, inserts a CHANGELOG stub, and runs `uv lock` in one step.
- `scripts/publish-docker.sh` accepts a generic `DOCKERHUB_PAT` (legacy `DOCKERHUB_RALFORION_PAT` still works).

## [1.5.2] - 2026-06-08

### Removed
- **`get_server_info` MCP tool** -- removed as redundant. Server metadata (name, version, supported databases, capabilities) is already provided via the MCP `initialize` handshake and the server `instructions`, and the live tool list via `tools/list`. The genuinely-unique capability descriptions were folded into the server instructions.

### Changed
- **Condensed server `instructions`** (~58 -> ~30 lines) -- dropped the duplicated database list and `Version:` footer (already supplied via `FastMCP(version=...)`), merged overlapping capability sections.
- **Slimmed `generate_chart`** from 13 to 11 parameters -- removed `width`/`height`. Interactive charts are responsive and size to their container; static PNG export now uses fixed 800x600 constants. Docstring condensed.

## [1.5.1] - 2026-06-06

### Fixed
- **MCP handshake advertised the wrong version** -- `FastMCP()` was constructed without an explicit `version`, so the `initialize` response's `serverInfo.version` fell back to the FastMCP package version (e.g. `3.2.4`) instead of the application version. The constructor now receives `version=__version__`.

### Changed
- Upgraded `fastmcp[apps]` from `>=3.2.4` to `>=3.3.1,<3.4`.

## [1.5.0] - 2026-05-03

### Added
- **MCP sampling for `suggest_semantic_names`** -- when the connected client advertises the sampling capability, the server now calls back through the host LLM via `ctx.sample()` to pre-fill rename suggestions for cryptic identifiers, returning a `suggestions` dict alongside the cryptic-name lists in a single tool call.
  - Gated on a new `ENABLE_SAMPLING` env flag (default `true`). Set to `false` to force the legacy manual-review path everywhere.
  - Clients without sampling support (e.g. Claude Desktop) silently fall back to the legacy response shape — no breaking change.
  - Sampling requests, results, and failures are logged with elapsed time and item counts for observability.

### Fixed
- **MCP session crash on client disconnect during `suggest_semantic_names`** -- a notification (`ctx.info`) write that hit `anyio.ClosedResourceError` because the client had already closed the streamable-HTTP session was caught by the handler's outer `except` and triggered a second doomed write, bringing down the entire FastMCP TaskGroup. Notifications are now sent through `safe_ctx_info` (failures swallowed at debug level), and `ClosedResourceError`-class disconnects re-raise cleanly so the framework tears the session down instead of writing into a dead transport.
- **Sampling response parsing** -- replaced pydantic-ai's `result_type=Dict[str, str]` (which forces the model to call an injected `final_response` tool, fragile on large responses) with explicit JSON parsing that accepts bare JSON, ```json fences, and prose-embedded JSON.

## [1.2.0] - 2026-04-05

### Changed
- **Migrated to official FastMCP Apps standard** - Replaced `mcp-ui-server` community library with native FastMCP Apps support
  - Charts now use official `ui://` resource URI pattern with `AppConfig`
  - Chart viewer configured with `ResourceCSP` for CDN security (Plotly, unpkg)
  - Full compatibility with Claude Desktop, Claude.ai, ChatGPT, VS Code, and Goose
  - Cleaner implementation using standard MCP Apps protocol
- Upgraded `fastmcp` dependency from `>=3.1.0` to `fastmcp[apps]>=3.1.0`

### Removed
- Dependency on `mcp-ui-server>=1.0.0` (replaced by official FastMCP Apps)

## [1.1.3] - 2026-03-28

### Fixed
- Clear OBQC validator on connection change to prevent cross-database validation
- Clear Oxigraph store on connection change to prevent cross-connection RDF contamination
- Extend `_reconnect()` for BigQuery, DuckDB, Databricks, and MySQL backends
- Add DREMIO_URI + DREMIO_PAT auth support to main connect_database handler

### Added
- 11 regression tests for code review findings

## [1.1.2] - 2026-03-27

### Fixed
- Fix Dremio routing bug calling connect_postgresql instead of connect_dremio
- Add SPARQL injection escaping for pyoxigraph f-string queries
- Register atexit cleanup handler for session/store teardown
- Clean tmp/ subdirectories on startup, not just files
- Align execute_sql_query row limit from 10000 to 5000 (matching docstring)
- Fix GraphRAG init task tracking via session attribute instead of monkey-patch
- Remove circular import in chart handler
- Use typed exceptions in RDF handler
- Fix all failing tests (pytest shebang, FastMCP API changes, mock fixtures)

### Added
- Expose all 8 database drivers in connection handler (BigQuery, DuckDB, Databricks, MySQL)
- Extract _table_info_to_dict() utility for GraphRAG handler
- Update get_server_info to list all 8 databases, 28 tools, 10 features

### Changed
- Downgrade verbose schema analysis logs from INFO to DEBUG
- Remove unused ThreadPoolExecutor from DatabaseManager
- Remove stale Python 3.10-3.12 classifiers from pyproject.toml
- Remove outdated test_integration.py

## [1.1.1] - 2026-03-27

### Fixed
- Lowered `pandas` requirement from `>=3.0.0` to `>=2.2.3` to resolve dependency conflict with `databricks-sql-connector` (which caps pandas at `<2.4.0`)

### Changed
- Published to PyPI as `orionbelt-analytics`

## [1.1.0] - 2026-03-22

### Added
- **MySQL Support** - Full support for MySQL 8.0+ and MariaDB 10.5+
  - MySQL 5.7 reached EOL in October 2023 (no longer supported)
  - MySQL 8.0+ provides CTEs, window functions, and improved performance
- New MySQL database driver: `mysql.py` with PyMySQL connector
- Connection method: `connect_mysql()` with charset configuration (default: utf8mb4)
- MySQL configuration section in `.env.template` with troubleshooting guide
- MySQL system schema exclusions: `information_schema`, `mysql`, `performance_schema`, `sys`
- MySQL badge and documentation in README
- Connection pooling with automatic reconnection for MySQL (pool_pre_ping=True)

### Changed
- Supported databases expanded from 7 to 8
- README updated with MySQL in all database lists
- Version bumped to 1.1.0
- Project keywords expanded to include `mysql`

### Dependencies
- Added `pymysql>=1.1.0` for MySQL connectivity (pure Python, cross-platform)

### Database Support Summary
OrionBelt Analytics v1.1.0 now supports:
1. PostgreSQL
2. **MySQL** (NEW)
3. Snowflake
4. ClickHouse
5. Dremio
6. BigQuery
7. DuckDB/MotherDuck
8. Databricks SQL

## [1.0.0] - 2026-03-16

### Added
- **BigQuery Support** - Full support for Google BigQuery with service account authentication
- **DuckDB/MotherDuck Support** - Local DuckDB files and MotherDuck cloud database support
- **Databricks SQL Support** - Databricks SQL Warehouse and Unity Catalog integration
- New database drivers: `bigquery.py`, `duckdb.py`, `databricks.py`
- Connection methods: `connect_bigquery()`, `connect_duckdb()`, `connect_databricks()`
- Configuration templates for all new databases in `.env.template`
- Comprehensive troubleshooting guides for BigQuery, DuckDB/MotherDuck, and Databricks
- Database-specific system schema exclusions for all vendors
- Updated README with badges, examples, and documentation for all 7 databases
- Connection test examples for new databases

### Changed
- **FastMCP upgraded to 3.1+** - Updated from 3.0.2 to >=3.1.0 for latest features
- Development Status upgraded to "Production/Stable" (was "Beta")
- README badge updated to reflect FastMCP 3.1+
- Copyright year updated to 2025-2026
- "Better Together" section now lists all 7 supported databases
- Key dependencies documentation updated to include all database connectors
- Project keywords expanded to include bigquery, duckdb, databricks

### Dependencies
- Added `sqlalchemy-bigquery>=1.11.0` for BigQuery support
- Added `duckdb>=1.1.0` and `duckdb-engine>=0.13.0` for DuckDB support
- Added `databricks-sql-connector>=3.5.0` for Databricks support
- Updated `fastmcp>=3.1.0` (was >=3.0.2)

### Compatibility
- Fully compatible with OrionBelt Semantic Layer v1.0.0
- Fully compatible with OrionBelt Semantic Layer MCP v1.0.0
- All three platform components now support the same 7 database vendors

### Database Support Summary
OrionBelt Analytics v1.0.0 now supports:
1. PostgreSQL
2. Snowflake
3. ClickHouse
4. Dremio
5. **BigQuery** (NEW)
6. **DuckDB/MotherDuck** (NEW)
7. **Databricks SQL** (NEW)

## [0.7.0] - 2026-03-11

### Added
- SPARQL query support with 7 SPARQL tools
- GraphRAG integration for schema discovery
- Comprehensive ontology generation
- RDF/OWL support with Oxigraph storage

### Changed
- Enhanced documentation
- Improved repository structure

## [0.6.0] - 2026-03-03

### Added
- Initial release with PostgreSQL, Snowflake, ClickHouse, and Dremio support
- FastMCP 3.0 integration
- Ontology generation
- Schema analysis tools

[1.0.0]: https://github.com/ralforion/orionbelt-analytics/releases/tag/v1.0.0
[0.7.0]: https://github.com/ralforion/orionbelt-analytics/releases/tag/v0.7.0
[0.6.0]: https://github.com/ralforion/orionbelt-analytics/releases/tag/v0.6.0
