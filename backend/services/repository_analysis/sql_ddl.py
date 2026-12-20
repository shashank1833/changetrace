from __future__ import annotations

import re
from dataclasses import dataclass

from services.repository_analysis.analyzer import IndexedRepository

_SQL_KEYWORDS = {
    "constraint",
    "primary",
    "foreign",
    "unique",
    "check",
    "index",
    "key",
}


@dataclass(frozen=True)
class ColumnChange:
    table: str
    column: str
    change_kind: str  # drop_table | drop_column | rename_column | type_change
    file: str
    line: int
    detail: str


@dataclass(frozen=True)
class QueryReference:
    table: str
    column: str | None
    file: str
    line: int
    excerpt: str


@dataclass(frozen=True)
class BreakingSqlChange:
    change: ColumnChange
    reference: QueryReference


class SqlMigrationAnalyzer:
    """Detects breaking SQL DDL changes (dropped/renamed/retyped columns or tables) against query references."""

    def extract_tables(self, sql_text: str) -> dict[str, dict[str, str]]:
        """Extract {table: {column: sql_type}} from CREATE TABLE statements."""
        tables: dict[str, dict[str, str]] = {}
        pattern = re.compile(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.]+)\s*\((.*?)\)\s*;",
            re.IGNORECASE | re.DOTALL,
        )
        for match in pattern.finditer(sql_text):
            table = match.group(1).split(".")[-1].lower()
            body = match.group(2)
            cols = tables.setdefault(table, {})
            for raw_line in body.splitlines():
                line = raw_line.strip().rstrip(",")
                if not line or line.startswith("--"):
                    continue
                first_word = line.split()[0].lower() if line.split() else ""
                if first_word in _SQL_KEYWORDS:
                    continue
                col_m = re.match(r'^["`]?([A-Za-z_][A-Za-z0-9_]*)["`]?\s+([A-Za-z0-9_(),\s]+)', line)
                if col_m:
                    col_name = col_m.group(1).lower()
                    col_type = col_m.group(2).split()[0].upper()
                    cols[col_name] = col_type
        return tables

    def extract_ddl_changes(
        self,
        after_index: IndexedRepository,
        before_index: IndexedRepository | None = None,
    ) -> list[ColumnChange]:
        """Extract explicit ALTER/DROP DDL mutations and before/after CREATE TABLE diffs."""
        changes: list[ColumnChange] = []

        for file, text in sorted(after_index.file_text.items()):
            if not file.lower().endswith(".sql"):
                continue
            for idx, line in enumerate(text.splitlines(), 1):
                drop_tbl = re.search(r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?([\w.]+)", line, re.IGNORECASE)
                if drop_tbl:
                    tbl = drop_tbl.group(1).split(".")[-1].lower()
                    changes.append(ColumnChange(tbl, "*", "drop_table", file, idx, f"DROP TABLE {tbl}"))

                drop_col = re.search(
                    r"\bALTER\s+TABLE\s+([\w.]+)\s+DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)",
                    line,
                    re.IGNORECASE,
                )
                if drop_col:
                    tbl = drop_col.group(1).split(".")[-1].lower()
                    col = drop_col.group(2).lower()
                    changes.append(
                        ColumnChange(tbl, col, "drop_column", file, idx, f"ALTER TABLE {tbl} DROP COLUMN {col}")
                    )

                ren_col = re.search(
                    r"\bALTER\s+TABLE\s+([\w.]+)\s+RENAME\s+(?:COLUMN\s+)?"
                    r"([A-Za-z_][A-Za-z0-9_]*)\s+TO\s+([A-Za-z_][A-Za-z0-9_]*)",
                    line,
                    re.IGNORECASE,
                )
                if ren_col:
                    tbl = ren_col.group(1).split(".")[-1].lower()
                    old_col, new_col = ren_col.group(2).lower(), ren_col.group(3).lower()
                    changes.append(
                        ColumnChange(
                            tbl,
                            old_col,
                            "rename_column",
                            file,
                            idx,
                            f"ALTER TABLE {tbl} RENAME COLUMN {old_col} TO {new_col}",
                        )
                    )

                type_col = re.search(
                    r"\bALTER\s+TABLE\s+([\w.]+)\s+(?:ALTER|MODIFY)\s+(?:COLUMN\s+)?"
                    r"([A-Za-z_][A-Za-z0-9_]*)\s+(?:SET\s+DATA\s+)?TYPE\s+([A-Za-z0-9_]+)",
                    line,
                    re.IGNORECASE,
                )
                if type_col:
                    tbl = type_col.group(1).split(".")[-1].lower()
                    col, new_type = type_col.group(2).lower(), type_col.group(3).upper()
                    changes.append(
                        ColumnChange(
                            tbl,
                            col,
                            "type_change",
                            file,
                            idx,
                            f"ALTER TABLE {tbl} ALTER COLUMN {col} TYPE {new_type}",
                        )
                    )

        if before_index is not None:
            before_tables: dict[str, dict[str, str]] = {}
            after_tables: dict[str, tuple[str, dict[str, str]]] = {}
            for file, text in sorted(before_index.file_text.items()):
                if file.lower().endswith(".sql"):
                    before_tables.update(self.extract_tables(text))
            for file, text in sorted(after_index.file_text.items()):
                if file.lower().endswith(".sql"):
                    for tbl, cols in self.extract_tables(text).items():
                        after_tables[tbl] = (file, cols)

            for tbl, old_cols in before_tables.items():
                if tbl not in after_tables:
                    continue
                file, new_cols = after_tables[tbl]
                for col, old_type in old_cols.items():
                    if col not in new_cols:
                        changes.append(
                            ColumnChange(tbl, col, "drop_column", file, 1, f"Column {tbl}.{col} removed from schema")
                        )
                    elif new_cols[col] != old_type:
                        changes.append(
                            ColumnChange(
                                tbl,
                                col,
                                "type_change",
                                file,
                                1,
                                f"Column {tbl}.{col} type changed from {old_type} to {new_cols[col]}",
                            )
                        )

        return changes

    def find_query_references(self, index: IndexedRepository, table: str, column: str) -> list[QueryReference]:
        """Find SQL/code query references to a table (and column when column != '*')."""
        refs: list[QueryReference] = []
        table_pat = re.compile(rf"\b{re.escape(table)}\b", re.IGNORECASE)
        col_pat = re.compile(rf"\b{re.escape(column)}\b", re.IGNORECASE) if column != "*" else None

        for file, text in sorted(index.file_text.items()):
            is_sql_file = file.lower().endswith(".sql")
            if not table_pat.search(text):
                continue
            for idx, line in enumerate(text.splitlines(), 1):
                stripped = line.strip()
                if not stripped:
                    continue
                if is_sql_file and re.match(r"^(?:CREATE|ALTER|DROP)\s+TABLE\b", stripped, re.IGNORECASE):
                    continue
                is_query_line = bool(
                    re.search(r"\b(SELECT|INSERT|UPDATE|DELETE|FROM|JOIN|WHERE|SET)\b", stripped, re.IGNORECASE)
                    or f"{table}." in stripped.lower()
                )
                if not is_query_line:
                    continue
                if col_pat is None:
                    if table_pat.search(stripped):
                        refs.append(QueryReference(table, None, file, idx, stripped[:180]))
                elif col_pat.search(stripped):
                    refs.append(QueryReference(table, column, file, idx, stripped[:180]))
        return refs

    def detect_breaking_changes(
        self,
        after_index: IndexedRepository,
        before_index: IndexedRepository | None = None,
    ) -> list[BreakingSqlChange]:
        """Cross-reference SQL DDL drops/renames/retypes against existing query references."""
        ddl_changes = self.extract_ddl_changes(after_index, before_index=before_index)
        findings: list[BreakingSqlChange] = []
        seen: set[tuple[str, str, str, str, int]] = set()
        for change in ddl_changes:
            for ref in self.find_query_references(after_index, change.table, change.column):
                key = (change.table, change.column, change.change_kind, ref.file, ref.line)
                if key in seen:
                    continue
                seen.add(key)
                findings.append(BreakingSqlChange(change=change, reference=ref))
        return findings
