# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
"""Read-only multi-file SQLite connector.

The server generates the attachment list (alias + path) from the tenant's
database rows. This connector never accepts a path from a request; it opens
``:memory:`` and ATTACHes only the supplied files read-only. Aliases are
``db_<db_id>`` so user-defined database names never become SQL identifiers.
"""

import re
import sqlite3
from typing import Any, Dict, List, Optional

from pandas import DataFrame

from dataengineer.tools.db_tools.config import SQLiteConfig
from dataengineer.tools.db_tools.sqlite_connector import SQLiteConnector
from dataengineer.utils.constants import DBType


class MultiSQLiteConnector(SQLiteConnector):
    def __init__(self, attachments: List[Dict[str, str]], database_name: str = "tenant_multi"):
        cleaned = []
        for item in attachments:
            alias = str(item.get("alias") or "")
            path = str(item.get("path") or "")
            if not re.fullmatch(r"[A-Za-z0-9_]+", alias) or not path:
                raise ValueError("invalid multi-SQLite attachment")
            cleaned.append({"alias": alias, "path": path})
        if not cleaned:
            raise ValueError("multi-SQLite connector needs at least one attachment")
        self._attachments = cleaned
        config = SQLiteConfig(db_path=":memory:", database_name=database_name)
        super().__init__(config)

    def _aliases(self) -> List[str]:
        return [a["alias"] for a in self._attachments]

    def connect(self):
        if self.connection:
            return
        self.connection = sqlite3.connect(
            ":memory:",
            timeout=self.timeout_seconds,
            check_same_thread=self.check_same_thread,
        )
        self.connection.row_factory = sqlite3.Row
        for item in self._attachments:
            alias = item["alias"]
            uri = f"file:{item['path']}?mode=ro"
            self.connection.execute(f'ATTACH DATABASE ? AS "{alias}"', (uri,))
        self._install_limits()

    def _names(self, alias: str, kind: str) -> List[str]:
        self.connect()
        cur = self.connection.execute(
            f'SELECT name FROM "{alias}".sqlite_master WHERE type=? AND name NOT LIKE "sqlite_%" ORDER BY name',
            (kind,),
        )
        return [row[0] for row in cur.fetchall()]

    def get_tables(self, catalog_name: str = "", database_name: str = "", schema_name: str = "") -> List[str]:
        out = []
        for alias in self._aliases():
            out.extend(f"{alias}.{name}" for name in self._names(alias, "table"))
        return out

    def get_views(self, catalog_name: str = "", database_name: str = "", schema_name: str = "") -> List[str]:
        out = []
        for alias in self._aliases():
            out.extend(f"{alias}.{name}" for name in self._names(alias, "view"))
        return out

    def get_materialized_views(self, catalog_name: str = "", database_name: str = "", schema_name: str = "") -> List[str]:
        return []

    def _split(self, schema_name: str, table_name: str) -> tuple[str, str]:
        if "." in table_name:
            alias, table = table_name.split(".", 1)
            return alias, table
        if schema_name:
            return schema_name, table_name
        matches = [a for a in self._aliases() if table_name in self._names(a, "table")]
        if len(matches) == 1:
            return matches[0], table_name
        return "", table_name

    def get_schema(
        self, catalog_name: str = "", database_name: str = "", schema_name: str = "", table_name: str = ""
    ) -> List[Dict[str, Any]]:
        if not table_name:
            return []
        alias, table = self._split(schema_name, table_name)
        if alias not in self._aliases():
            return []
        self.connect()
        safe_table = table.replace('"', '""')
        cur = self.connection.execute(f'PRAGMA "{alias}".table_info("{safe_table}")')
        columns = cur.fetchall()
        return [
            {
                "cid": col[0],
                "name": col[1],
                "type": col[2],
                "nullable": not bool(col[3]),
                "default_value": col[4],
                "pk": col[5],
            }
            for col in columns
        ]

    def get_sample_rows(
        self,
        tables: Optional[List[str]] = None,
        top_n: int = 5,
        catalog_name: str = "",
        database_name: str = "",
        schema_name: str = "",
        table_type: str = "table",
    ) -> List[Dict[str, Any]]:
        self.connect()
        names = tables or self.get_tables()
        samples = []
        for name in names:
            alias, table = self._split(schema_name, name)
            if alias not in self._aliases():
                continue
            safe_table = table.replace('"', '""')
            try:
                cur = self.connection.execute(f'SELECT * FROM "{alias}"."{safe_table}" LIMIT {int(top_n)}')
                rows = cur.fetchall()
                if not rows:
                    continue
                columns = [d[0] for d in cur.description]
                df = DataFrame([dict(zip(columns, row)) for row in rows])
                samples.append(
                    {
                        "catalog_name": "",
                        "database_name": database_name or self.database_name,
                        "schema_name": alias,
                        "table_name": table,
                        "sample_rows": df.to_csv(index=False),
                    }
                )
            except Exception:
                continue
        return samples

    def full_name(
        self, catalog_name: str = "", database_name: str = "", schema_name: str = "", table_name: str = ""
    ) -> str:
        if schema_name:
            return f"{schema_name}.{table_name}"
        return table_name

    def get_databases(self, catalog_name: str = "", include_sys: bool = False) -> List[str]:
        return self._aliases()

    def get_type(self) -> str:
        return DBType.SQLITE
