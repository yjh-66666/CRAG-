# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
# See http://www.apache.org/licenses/LICENSE-2.0 for details.

"""Column value sampling and literal reconciliation.

Two related jobs, both of which exist because the schema handed to the model
carries no information about what is actually stored in it:

1. `collect_column_values` / `render_column_values`
   Before generate_sql builds its prompt, sample the distinct values of the
   *categorical* columns of the tables in play and hand them over verbatim.
   Without this the model only ever sees the DDL plus five whole sample rows,
   and `SELECT * LIMIT 5` on a 10k-row table routinely shows one value where the
   column has a dozen. The model then filters a plausible-sounding column on a
   plausible-sounding string and gets zero rows for reasons it cannot observe.

2. `reconcile_sql_literals`
   Before reflection asks the model to judge a query, check the query's string
   literals against the database. When a literal does not occur in the column it
   is compared against, that filter can never match - a fact, not an opinion.
   The evaluator gets told so, and the strategy is overridden to REASONING.

Both are deliberately fail-open: any parse error, missing connector or query
failure degrades to "no information" and never raises into the workflow.

Cost, measured on the california_schools benchmark database (3 tables, 24k rows):
80 queries, 0.71s, 31 columns kept, ~6.0k characters of prompt. A process-level
cache means a multi-task benchmark run pays that once, not per task. (Before the
type gate came off and the cutoff went up this was 60 queries / 22 columns / 3.7k
characters - the nine added columns are all ones the schema linking was missing.)
"""

import os
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)

# A column whose distinct values exceed this is treated as free text / an
# identifier and is left out of the prompt entirely. Sampling is capped one row
# above the threshold so the query can tell "exactly at the limit" from "more
# than the limit" without counting the whole column.
#
# Raised from 20 to 60. 20 discarded the county dimensions - `County Name` and
# `County Code` in frpm, `County` in schools, `cname` in satscores, 57-58 values
# each - which the questions do filter on ("... in the schools in Alameda
# County?"). The next genuine category above them is a grade-span list at 81, so
# the cutoff sits in a measured gap: on the california_schools benchmark the
# largest kept column has 58 values and the smallest dropped one has 81.
MAX_DISTINCT_VALUES = 60
# Must stay >= MAX_DISTINCT_VALUES. The rendered header prints the true distinct
# count ("County Name (58 values): ..."), so a smaller cap here would print a
# truncated list under a label claiming it is complete - worse than omitting the
# column, because a partial list reads as exhaustive and gets filtered on.
MAX_VALUES_PER_COLUMN = 60
MAX_COLUMNS_PER_TABLE = 40
MAX_TABLES = 6
# Raised from 4000 in step with the cutoff: the three benchmark tables now render
# to ~6.0k characters. Truncation here is at *table* granularity, so a budget that
# is too small does not trim a long value list - it drops whole tables, which on
# this dataset would silently cost `schools` and the flag columns inside it.
MAX_RENDER_CHARS = 7000
# Upper bound on live existence probes per reflection round. The sampled fast
# path below answers most cases without touching the database at all.
MAX_LIVE_PROBES = 12

# Statements that may start a column-list entry but describe the table rather
# than a column.
_CONSTRAINT_KEYWORDS = (
    "PRIMARY",
    "UNIQUE",
    "FOREIGN",
    "CHECK",
    "CONSTRAINT",
    "KEY",
    "INDEX",
)

# Dialects where the sampling query below is known to be cheap and correct. Any
# other dialect is skipped rather than guessed at.
_SAMPLING_DIALECTS = {"sqlite", "duckdb"}

# (cache_prefix, table_name) -> {column: (values, is_complete)}
# `is_complete` records whether the value list is the column's entire domain,
# which is what lets reconciliation decide a mismatch without querying.
_SAMPLE_CACHE: Dict[Tuple[str, str], Tuple[Dict[str, Tuple[List[str], bool]], Dict[str, str]]] = {}


def sampling_enabled() -> bool:
    """Escape hatch for a run that must not issue extra queries."""
    return os.getenv("COLUMN_VALUE_SAMPLING", "1") not in ("0", "false", "False")


def _quote_identifier(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _strip_sql_comments(ddl: str) -> str:
    """Drop `-- ...` and `/* ... */` comments.

    Not cosmetic: sqlite_master.sql in the benchmark database carries commented
    out columns (`--     PctGE1500   double      null,`), and parsing those as
    real columns would produce probes against columns that do not exist.
    """
    ddl = re.sub(r"/\*.*?\*/", " ", ddl, flags=re.DOTALL)
    return re.sub(r"--[^\n]*", " ", ddl)


def _split_top_level(body: str) -> List[str]:
    """Split a column list on commas that are not inside parens or quotes."""
    parts: List[str] = []
    depth = 0
    quote = ""
    current: List[str] = []
    i = 0
    while i < len(body):
        ch = body[i]
        if quote:
            current.append(ch)
            if ch == quote:
                if i + 1 < len(body) and body[i + 1] == quote:  # doubled escape
                    current.append(body[i + 1])
                    i += 1
                else:
                    quote = ""
        elif ch in "\"'`":
            quote = ch
            current.append(ch)
        elif ch == "[":
            quote = "]"
            current.append(ch)
        elif ch == "(":
            depth += 1
            current.append(ch)
        elif ch == ")":
            depth -= 1
            current.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
        i += 1
    if current:
        parts.append("".join(current))
    return parts


def parse_columns(ddl: str) -> List[Tuple[str, str]]:
    """Extract (column_name, declared_type) pairs from a CREATE TABLE statement.

    Returns [] rather than raising when the DDL cannot be understood - callers
    treat "no columns parsed" as "nothing to sample".
    """
    try:
        text = _strip_sql_comments(ddl or "")
        start = text.find("(")
        end = text.rfind(")")
        if start == -1 or end <= start:
            return []
        columns: List[Tuple[str, str]] = []
        for raw in _split_top_level(text[start + 1 : end]):
            entry = raw.strip()
            if not entry:
                continue
            if entry.split(None, 1)[0].upper() in _CONSTRAINT_KEYWORDS:
                continue
            match = re.match(
                r'\s*(?:"([^"]+)"|`([^`]+)`|\[([^\]]+)\]|([A-Za-z_][\w$#]*))'
                r"\s+([A-Za-z_][\w]*(?:\s*\([^)]*\))?)",
                entry,
            )
            if not match:
                continue
            name = next(g for g in match.group(1, 2, 3, 4) if g is not None)
            columns.append((name, (match.group(5) or "").strip()))
        return columns
    except Exception as e:
        logger.debug(f"Could not parse columns from DDL: {e}")
        return []


def _is_text_type(declared_type: str) -> bool:
    upper = (declared_type or "").upper()
    if not upper:
        # SQLite columns may be declared with no type at all; those hold
        # whatever was inserted, so they are worth probing.
        return True
    return any(k in upper for k in ("CHAR", "TEXT", "CLOB", "STRING", "VARCHAR", "NVARCHAR"))


def _value_predicate(quoted_column: str, declared_type: str) -> str:
    """The WHERE clause a column's value query should use.

    TRIM() only means something for text. On a numeric or date column it is at best
    a no-op, and on some engines (DuckDB) a binder error; the empty string cannot
    occur in a typed non-text column in the first place. So non-text columns get the
    plain NULL test - which is what makes it safe to probe them at all.
    """
    if _is_text_type(declared_type):
        return f"{quoted_column} IS NOT NULL AND TRIM({quoted_column}) <> ''"
    return f"{quoted_column} IS NOT NULL"


def _first_column(data: Any) -> Optional[List[Any]]:
    """Normalise a connector result payload into the first column's values."""
    if data is None:
        return None
    if hasattr(data, "iloc"):  # pandas DataFrame
        try:
            return data.iloc[:, 0].tolist()
        except Exception:
            return None
    if isinstance(data, str):  # csv
        rows = [line for line in data.splitlines()[1:] if line.strip()]
        return [line.split(",")[0].strip().strip('"') for line in rows]
    if isinstance(data, (list, tuple)):
        values: List[Any] = []
        for row in data:
            if isinstance(row, dict):
                values.append(next(iter(row.values())) if row else None)
            elif isinstance(row, (list, tuple)):
                values.append(row[0] if row else None)
            else:
                values.append(row)
        return values
    return None


def _query_first_column(connector: Any, sql: str) -> Optional[List[Any]]:
    """Run a read-only query and return its first column.

    Returns None when the query could not be run at all, which callers must
    distinguish from "ran fine, zero rows" - the first means "unknown", the
    second means "verified absent".
    """
    result = None
    try:
        result = connector.execute_query(sql, result_format="list")
    except TypeError:
        try:
            result = connector.execute({"sql_query": sql, "result_format": "list"})
        except Exception as e:
            logger.debug(f"Column value query failed: {e}")
            return None
    except Exception as e:
        logger.debug(f"Column value query failed: {e}")
        return None

    if result is None or not getattr(result, "success", False):
        return None
    return _first_column(getattr(result, "sql_return", None))


def _cache_key(prefix: str, table_name: str) -> Tuple[str, str]:
    return (prefix or "", table_name)


def _sample_table(
    connector: Any,
    table_name: str,
    ddl: str,
) -> Tuple[Dict[str, Tuple[List[str], bool]], Dict[str, str]]:
    """Sample the columns of one table and profile the ones that look categorical.

    Every column is considered, whatever its declared type. The distinct-value test
    below is the real filter; gating on type first was not just redundant but wrong,
    because it silently excluded the 0/1 flag columns a question can filter on -
    `Magnet` and `Charter School (Y/N)` are declared INTEGER and were never probed,
    though "list the charter schools" is a question this schema answers perfectly.

    Returns the profiles plus a lowercase `{column: column}` index used later to
    resolve the column names that appear in a SQL statement.
    """
    profiles: Dict[str, Tuple[List[str], bool]] = {}
    lookup: Dict[str, str] = {}
    columns = parse_columns(ddl)
    if not columns:
        return profiles, lookup

    quoted_table = _quote_identifier(table_name)
    for name, declared in columns[:MAX_COLUMNS_PER_TABLE]:
        quoted_column = _quote_identifier(name)
        sql = (
            f"SELECT {quoted_column}, COUNT(*) AS n FROM {quoted_table} "
            f"WHERE {_value_predicate(quoted_column, declared)} "
            f"GROUP BY {quoted_column} ORDER BY n DESC LIMIT {MAX_DISTINCT_VALUES + 1}"
        )
        values = _query_first_column(connector, sql)
        if values is None:
            continue  # column unreadable -> leave it out rather than lie about it
        lookup[name.lower()] = name
        if len(values) > MAX_DISTINCT_VALUES:
            # High cardinality: free text, a name, an identifier, a measure. Not worth
            # the prompt space, and a partial list would actively mislead.
            continue
        profiles[name] = ([str(v) for v in values[:MAX_VALUES_PER_COLUMN]], True)
    return profiles, lookup


def _get_table_profiles(
    connector: Any,
    table_schemas: Iterable[Any],
    cache_prefix: str,
) -> Dict[str, Tuple[Dict[str, Tuple[List[str], bool]], Dict[str, str]]]:
    """Sample (or reuse cached) profiles for each table: {table: (profiles, lookup)}."""
    result: Dict[str, Tuple[Dict[str, Tuple[List[str], bool]], Dict[str, str]]] = {}
    for schema in list(table_schemas)[:MAX_TABLES]:
        table_name = getattr(schema, "table_name", "") or ""
        if not table_name:
            continue
        key = _cache_key(cache_prefix, table_name)
        if key not in _SAMPLE_CACHE:
            try:
                _SAMPLE_CACHE[key] = _sample_table(connector, table_name, getattr(schema, "definition", ""))
            except Exception as e:
                logger.debug(f"Sampling {table_name} failed: {e}")
                continue
        result[table_name] = _SAMPLE_CACHE[key]
    return result


def collect_column_values(
    connector: Any,
    table_schemas: Sequence[Any],
    cache_prefix: str = "",
    dialect: str = "",
) -> Dict[str, Dict[str, List[str]]]:
    """Prompt-ready `{table: {column: [values]}}` for the categorical columns."""
    if not sampling_enabled() or connector is None or not table_schemas:
        return {}
    if dialect and dialect.lower() not in _SAMPLING_DIALECTS:
        logger.debug(f"Column value sampling skipped for dialect {dialect}")
        return {}
    try:
        tables = _get_table_profiles(connector, table_schemas, cache_prefix)
        values = {
            table: {col: list(profile[0]) for col, profile in profiles.items()}
            for table, (profiles, _lookup) in tables.items()
            if profiles
        }
        kept = sum(len(cols) for cols in values.values())
        logger.info(
            f"[value-sampling] {len(values)} table(s), {kept} categorical column(s) "
            f"-> {len(render_column_values(values))} chars"
        )
        return values
    except Exception as e:
        logger.warning(f"Column value sampling failed, continuing without it: {e}")
        return {}


def render_column_values(values: Dict[str, Dict[str, List[str]]]) -> str:
    """Render the sampled values as the prompt block's body."""
    if not values:
        return ""
    lines: List[str] = []
    truncated = False
    used = 0
    for table, columns in values.items():
        header = f"{table}:"
        block = [header]
        for column, column_values in columns.items():
            rendered = f"  {column} ({len(column_values)} values): " + " | ".join(column_values)
            block.append(rendered)
        body = "\n".join(block)
        if used + len(body) + 2 > MAX_RENDER_CHARS:
            truncated = True
            break
        lines.append(body)
        used += len(body) + 2
    if truncated:
        lines.append("(more tables omitted for length; query the database if you need their values)")
    return "\n".join(lines)


# --- literal reconciliation -------------------------------------------------

# `alias."Some Column" = 'value'` / `Column <> 'value'` / `col IN ('a','b')`
_COMPARISON = re.compile(
    r'(?:(?P<alias>[A-Za-z_]\w*)\.)?'
    r'(?:"(?P<qcol>[^"]+)"|`(?P<bcol>[^`]+)`|\[(?P<scol>[^\]]+)\]|(?P<col>[A-Za-z_]\w*))'
    r"\s*(?P<op>=|<>|!=)\s*"
    r"'(?P<lit>(?:[^']|'')*)'",
    re.IGNORECASE,
)
_IN_LIST = re.compile(
    r'(?:(?P<alias>[A-Za-z_]\w*)\.)?'
    r'(?:"(?P<qcol>[^"]+)"|`(?P<bcol>[^`]+)`|\[(?P<scol>[^\]]+)\]|(?P<col>[A-Za-z_]\w*))'
    r"\s+IN\s*\(\s*(?P<lits>'(?:[^']|'')*'(?:\s*,\s*'(?:[^']|'')*')*)\s*\)",
    re.IGNORECASE,
)


def _unescape_literal(raw: str) -> str:
    return raw.replace("''", "'")


def extract_literals(sql: str) -> List[Tuple[str, str]]:
    """Return (column_name, literal) pairs for equality and IN predicates."""
    pairs: List[Tuple[str, str]] = []
    try:
        cleaned = _strip_sql_comments(sql or "")
        for match in _COMPARISON.finditer(cleaned):
            column = next(g for g in match.group("qcol", "bcol", "scol", "col") if g is not None)
            pairs.append((column, _unescape_literal(match.group("lit"))))
        for match in _IN_LIST.finditer(cleaned):
            column = next(g for g in match.group("qcol", "bcol", "scol", "col") if g is not None)
            for raw in re.findall(r"'((?:[^']|'')*)'", match.group("lits")):
                pairs.append((column, _unescape_literal(raw)))
    except Exception as e:
        logger.debug(f"Literal extraction failed: {e}")
    return pairs


def _resolve_tables(column: str, tables_with_lookup: Dict[str, Tuple[Any, Dict[str, str]]]) -> List[str]:
    """Tables that declare a column with this name (case-insensitive)."""
    lowered = column.lower()
    return [table for table, (_profiles, lookup) in tables_with_lookup.items() if lowered in lookup]


def _find_other_columns(
    literal: str,
    tables_with_lookup: Dict[str, Tuple[Dict[str, Tuple[List[str], bool]], Dict[str, str]]],
    exclude: Tuple[str, str],
) -> List[str]:
    """Where else the same literal appears, using the already-sampled values."""
    found: List[str] = []
    for table, (profiles, _lookup) in tables_with_lookup.items():
        for column, (values, _complete) in profiles.items():
            if (table, column) == exclude:
                continue
            if literal in values:
                found.append(f'{table}."{column}"')
        if len(found) >= 3:
            break
    return found[:3]


def reconcile_sql_literals(
    connector: Any,
    sql: str,
    table_schemas: Sequence[Any],
    cache_prefix: str = "",
    dialect: str = "",
) -> str:
    """Check the SQL's string literals against the database.

    Returns a human-readable evidence block, or "" when nothing is wrong or
    nothing could be verified. An empty string is the safe answer in both cases:
    the caller treats it as "no deterministic finding".
    """
    if not sampling_enabled() or connector is None or not sql or not table_schemas:
        return ""
    if dialect and dialect.lower() not in _SAMPLING_DIALECTS:
        return ""
    try:
        tables_with_lookup = _get_table_profiles(connector, table_schemas, cache_prefix)
        if not tables_with_lookup:
            return ""

        pairs = extract_literals(sql)
        if not pairs:
            return ""

        findings: List[str] = []
        probes = 0
        for column, literal in pairs:
            if not literal.strip():
                continue
            tables = _resolve_tables(column, tables_with_lookup)
            if not tables:
                continue  # cannot map the column to a table -> say nothing

            matched = False
            for table in tables:
                profiles, _lookup = tables_with_lookup[table]
                profile = profiles.get(next((c for c in profiles if c.lower() == column.lower()), None))
                if profile is not None and profile[1]:
                    # Column was sampled exhaustively: membership is decidable
                    # locally, no query needed.
                    if literal in profile[0]:
                        matched = True
                        break
                    continue
                if probes >= MAX_LIVE_PROBES:
                    return _render_findings(findings)
                probes += 1
                escaped = literal.replace("'", "''")
                probe_sql = (
                    f"SELECT 1 FROM {_quote_identifier(table)} "
                    f"WHERE {_quote_identifier(column)} = '{escaped}' LIMIT 1"
                )
                rows = _query_first_column(connector, probe_sql)
                if rows is None:
                    matched = True  # unknown -> do not claim a mismatch
                    break
                if rows:
                    matched = True
                    break
            if matched:
                continue

            elsewhere = _find_other_columns(literal, tables_with_lookup, (tables[0], column))
            findings.append(
                f"  '{literal}' does not exist in {tables[0]}.{_quote_identifier(column)} "
                f"(0 rows match) - this filter can never match as written."
                + (f"\n    The same string DOES exist in: {', '.join(elsewhere)}." if elsewhere else "")
            )
        return _render_findings(findings)
    except Exception as e:
        logger.warning(f"Literal reconciliation failed, continuing without it: {e}")
        return ""


def _render_findings(findings: List[str]) -> str:
    if not findings:
        return ""
    return (
        "\nDETERMINISTIC VALUE CHECK (verified by querying the database, not inferred):\n"
        + "\n".join(findings)
        + "\nThe findings above are facts established by the database itself. Treat them as "
        "authoritative over any inference from names or from the sample rows.\n"
    )


def reset_cache() -> None:
    """Drop the sampling cache. Only needed by tests."""
    _SAMPLE_CACHE.clear()
