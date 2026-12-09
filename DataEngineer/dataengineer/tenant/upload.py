"""Upload validation and conversion for tenant databases.

Pure functions only (no HTTP, no MySQL) so they can be unit-tested in isolation.

Rules from the task book (section 6.4):
  - Accepted formats: ``.sqlite`` / ``.db`` files and ``.zip`` archives of ``.csv`` files.
  - Limits: 50 MB per upload, 30 tables per database, 200 MB uncompressed in a zip.
  - File names from the client are never used for paths: everything on disk is named by
    the program (``upload.<ext>`` → ``data.sqlite``).
  - Every SQLite file is opened **read-only** (``mode=ro``) for inspection; the final
    ``data.sqlite`` is made owner-read-only (``0444``) — the host-side cron job then makes
    it ``root:root`` so the container process cannot change it back.
  - Triggers / views / virtual tables that could reach outside the file are rejected.
"""

import csv
import io
import os
import re
import shutil
import sqlite3
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_TABLES = 30
MAX_USER_DATABASES = 5
SAMPLE_LIMIT = 20
ALLOWED_EXTENSIONS = (".sqlite", ".db", ".zip", ".csv")
ALLOWED_VIRTUAL_MODULES = {"fts3", "fts4", "fts5", "rtree", "rtree_i32"}

_README = "SQLite 文件内不能包含指向外部文件的对象（触发器、视图或虚拟表）"


class UploadRejected(Exception):
    """Upload cannot be used. ``str(e)`` is a user-facing Chinese message."""


# Excel exports can contain very long text cells; the csv module's default is 128 KB.
csv.field_size_limit(16 * 1024 * 1024)


# ---------------------------------------------------------------------------
# file name / extension / size
# ---------------------------------------------------------------------------


def split_ext(filename: str) -> str:
    return Path(filename or "").suffix.lower()


def check_filename(filename: Optional[str]) -> Optional[str]:
    """Return an error message for an unusable client file name, else ``None``."""
    name = filename or ""
    if not name.strip():
        return "缺少上传文件"
    if "/" in name or "\\" in name or ":" in name or ".." in name or any(ord(ch) < 32 for ch in name):
        return "文件名不能包含路径或特殊字符"
    if split_ext(name) not in ALLOWED_EXTENSIONS:
        return "只支持 .sqlite / .db / .csv 文件，或包含 CSV 文件的 .zip 压缩包"
    return None


def display_name(filename: Optional[str], fallback: str = "database") -> str:
    """Human-readable name stored in MySQL (never used as a path)."""
    base = Path(filename or "").name
    base = "".join(ch for ch in base if ord(ch) >= 32 and ch != "\x7f").strip()
    return base[:100] or fallback


class _CountingReader(io.RawIOBase):
    """Wraps a binary stream and fails once more than ``limit`` bytes were read.

    The uncompressed sizes recorded in a zip's central directory can be forged, so the
    real zip-bomb guard is counting the bytes that are actually decompressed.
    """

    def __init__(self, inner, limit: int):
        self._inner = inner
        self._left = limit

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        n = len(b)
        if self._left <= 0:
            # Only a genuine overflow raises; a clean end of stream reports EOF.
            if not self._inner.read(1):
                return 0
            raise UploadRejected("压缩包解压后超过 200MB")
        if n > self._left:
            n = self._left
        data = self._inner.read(n)
        b[: len(data)] = data
        self._left -= len(data)
        return len(data)


def copy_with_limit(src, dst_path: Path, limit: int, too_large: str) -> int:
    """Stream ``src`` to ``dst_path``; delete the partial file and raise past ``limit``."""
    total = 0
    with open(dst_path, "wb") as out:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                out.close()
                try:
                    os.unlink(dst_path)
                except OSError:
                    pass
                raise UploadRejected(too_large)
            out.write(chunk)
    return total


# ---------------------------------------------------------------------------
# zip archives
# ---------------------------------------------------------------------------


def _zip_entries(zf: zipfile.ZipFile) -> List[zipfile.ZipInfo]:
    return [i for i in zf.infolist() if not i.is_dir()]


def _unsafe_zip_path(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name or ":" in name:
        return True
    parts = name.split("/")
    return any(p in ("..", "") for p in parts)


def check_zip(zip_path) -> int:
    """Cheap pre-check from the central directory. Returns the number of CSV entries.

    ``zip_path`` may be a path or a seekable file object. Raises :class:`UploadRejected`
    with a user-facing message.
    """
    try:
        with zipfile.ZipFile(zip_path) as zf:
            infos = _zip_entries(zf)
            bad = zf.testzip() if not infos else None
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, OSError) as e:
        raise UploadRejected("压缩包无法打开，请确认是有效的 zip 文件") from e
    for info in infos:
        if _unsafe_zip_path(info.filename):
            raise UploadRejected("压缩包里含有不安全的路径，已拒绝")
    total = sum(info.file_size for info in infos)
    if total > MAX_UNCOMPRESSED_BYTES:
        raise UploadRejected("压缩包解压后超过 200MB")
    csvs = [i for i in infos if i.filename.lower().endswith(".csv")]
    if not csvs:
        raise UploadRejected("压缩包里没有 CSV 文件")
    if len(csvs) > MAX_TABLES:
        raise UploadRejected(f"单个数据库最多 {MAX_TABLES} 张表")
    if bad is not None:
        raise UploadRejected("压缩包已损坏，请重新压缩后上传")
    return len(csvs)


def _identifier(raw: str, fallback: str, used: set) -> str:
    """Sanitise a table / column name for SQLite and make it unique (case-insensitive).

    Unicode letters and digits are kept (``订单 编号`` → ``订单_编号``) so the model still
    sees meaningful Chinese names; whitespace, punctuation and quotes become ``_``.
    Identifiers are always emitted double-quoted by this module.
    """
    name = re.sub(r"[^\w]+", "_", raw, flags=re.UNICODE).strip("_")[:60] or fallback
    if name[0].isdigit():
        name = "t_" + name
    candidate, n = name, 2
    while candidate.lower() in used:
        candidate = f"{name[:56]}_{n}"
        n += 1
    used.add(candidate.lower())
    return candidate


def _detect_delimiter(first_line: str) -> str:
    if "," not in first_line:
        for cand in ("\t", ";"):
            if cand in first_line:
                return cand
    return ","


def _open_csv(info: zipfile.ZipInfo, zf: zipfile.ZipFile, limit: int):
    """Open one zip member as ``(text_stream, csv_reader)``, UTF-8 first then GB18030."""
    with zf.open(info) as probe:
        head = probe.read(8192)
    try:
        head.decode("utf-8-sig")
        encoding = "utf-8-sig"
    except UnicodeDecodeError:
        encoding = "gb18030"
    stream = _CountingReader(zf.open(info), limit)
    text = io.TextIOWrapper(stream, encoding=encoding, errors="replace", newline="")
    return text, csv.reader(text)


def _is_int(v: str) -> bool:
    try:
        return v == str(int(v))
    except ValueError:
        return False


_LEADING_ZERO = re.compile(r"-?0\d+(\.\d+)?")


def _is_real(v: str) -> bool:
    if v.strip() != v or not v or _LEADING_ZERO.fullmatch(v):
        return False  # "00123" is a code, not a number: keep it as text
    try:
        float(v)
        return v.lower() not in ("nan", "inf", "-inf", "infinity", "-infinity")
    except ValueError:
        return False


def _infer_types(rows: Sequence[Sequence[str]], width: int) -> List[str]:
    """Column types from a sample (SQLite type affinity converts the remaining rows)."""
    can_int = [True] * width
    can_real = [True] * width
    for row in rows:
        for i in range(min(width, len(row))):
            v = row[i]
            if v == "" or v is None:
                continue
            if can_int[i] and not _is_int(v):
                can_int[i] = False
            if can_real[i] and not _is_int(v) and not _is_real(v):
                can_real[i] = False
    return ["INTEGER" if can_int[i] else "REAL" if can_real[i] else "TEXT" for i in range(width)]


def csv_zip_to_sqlite(zip_path: Path, out_path: Path) -> int:
    """Every ``.csv`` member becomes one table. Returns the number of tables created."""
    n = 0
    used_tables: set = set()
    conn = sqlite3.connect(str(out_path))
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        with zipfile.ZipFile(zip_path) as zf:
            for info in _zip_entries(zf):
                if not info.filename.lower().endswith(".csv"):
                    continue
                table = _identifier(Path(info.filename).stem, f"table_{n + 1}", used_tables)
                _csv_member_to_table(info, zf, conn, table)
                n += 1
        conn.commit()
    except UploadRejected:
        conn.close()
        _silent_unlink(out_path)
        raise
    except (csv.Error, zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, OSError) as e:
        conn.close()
        _silent_unlink(out_path)
        raise UploadRejected("CSV 文件无法解析，请检查压缩包内容") from e
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - already closed on the error paths
            pass
    if n == 0:
        _silent_unlink(out_path)
        raise UploadRejected("压缩包里没有 CSV 文件")
    return n


def _csv_member_to_table(info: zipfile.ZipInfo, zf: zipfile.ZipFile, conn: sqlite3.Connection, table: str) -> None:
    text, reader = _open_csv(info, zf, MAX_UNCOMPRESSED_BYTES)
    try:
        header = next(reader, None)
        if not header:
            raise UploadRejected(f"CSV 文件 {Path(info.filename).name} 是空的")
        used_cols: set = set()
        cols = [_identifier(h, f"c{i + 1}", used_cols) for i, h in enumerate(header)]
        width = len(cols)
        # The first 500 rows decide the column types (SQLite affinity converts the rest);
        # rows are inserted in batches so a 200 MB archive never sits in memory at once.
        buffer: List[tuple] = []
        created = False
        for row in reader:
            if len(row) < width:
                row = list(row) + [None] * (width - len(row))
            elif len(row) > width:
                row = list(row[:width])
            buffer.append(tuple(row))
            if not created and len(buffer) >= 500:
                _create_table(conn, table, cols, buffer)
                created = True
            if created and len(buffer) >= 2000:
                conn.executemany(_insert_sql(table, width), buffer)
                buffer.clear()
        if not created:
            _create_table(conn, table, cols, buffer)
        if buffer:
            conn.executemany(_insert_sql(table, width), buffer)
    finally:
        text.close()


def _create_table(conn: sqlite3.Connection, table: str, cols: List[str], sample) -> None:
    types = _infer_types(sample, len(cols))
    defs = ", ".join(f'"{c}" {t}' for c, t in zip(cols, types))
    conn.execute(f'CREATE TABLE "{table}" ({defs})')
    return defs


def _insert_sql(table: str, width: int) -> str:
    return f'INSERT INTO "{table}" VALUES ({", ".join("?" * width)})'


# ---------------------------------------------------------------------------
# SQLite inspection (always read-only)
# ---------------------------------------------------------------------------


def _silent_unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open ``mode=ro`` through a properly quoted URI; the file can never be written."""
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    try:
        return sqlite3.connect(uri, uri=True)
    except sqlite3.Error as e:
        raise UploadRejected("数据库文件无法以只读方式打开") from e


def _unsafe_in_sql(sql: Optional[str]) -> bool:
    s = (sql or "").lower()
    if "attach " in s or "load_extension" in s:
        return True
    m = re.search(r"create\s+virtual\s+table\s+.+?\s+using\s+([a-z0-9_]+)", s, re.S)
    return bool(m and m.group(1) not in ALLOWED_VIRTUAL_MODULES)


def inspect_sqlite(path: Path) -> List[Dict[str, Any]]:
    """Validate a SQLite file read-only and return ``[{name, columns:[{name,type}]}]``.

    Rejects: unopenable / corrupt files, databases with no tables or more than
    ``MAX_TABLES`` tables, and objects that could point at files outside the database.
    """
    conn = open_readonly(path)
    try:
        try:
            quick = conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.DatabaseError as e:
            raise UploadRejected("文件不是有效的 SQLite 数据库或已损坏") from e
        if quick and quick[0] != "ok":
            raise UploadRejected("SQLite 数据库已损坏，请重新导出后上传")
        try:
            objects = conn.execute("SELECT type, name, COALESCE(sql, '') FROM sqlite_master").fetchall()
        except sqlite3.DatabaseError as e:
            raise UploadRejected("文件不是有效的 SQLite 数据库或已损坏") from e
        for typ, name, sql in objects:
            if _unsafe_in_sql(sql):
                raise UploadRejected(_README)
        tables = [name for typ, name, _ in objects if typ == "table" and not name.startswith("sqlite_")]
        if not tables:
            raise UploadRejected("数据库里没有表")
        if len(tables) > MAX_TABLES:
            raise UploadRejected(f"单个数据库最多 {MAX_TABLES} 张表，当前 {len(tables)} 张")
        result = []
        for name in tables:
            cols = conn.execute(f'PRAGMA table_info("{name.replace(chr(34), chr(34) * 2)}")').fetchall()
            result.append(
                {
                    "name": name,
                    "columns": [{"name": c[1], "type": (c[2] or "TEXT").upper()} for c in cols],
                }
            )
        return result
    finally:
        conn.close()


def table_names(path: Path) -> List[str]:
    conn = open_readonly(path)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def sqlite_upload_to_database(raw_path: Path, out_path: Path) -> None:
    """Copy an uploaded SQLite file to ``out_path`` in rollback-journal mode.

    A WAL-mode upload cannot be opened read-only without its ``-wal``/``-shm`` side files,
    so the copy is switched to the default ``DELETE`` journal mode first. The copy is
    written to a temp name, made read-only and then moved into place.
    """
    tmp = out_path.with_name(out_path.name + ".tmp")
    _silent_unlink(tmp)
    try:
        shutil.copyfile(raw_path, tmp)
        try:
            conn = sqlite3.connect(str(tmp))
            try:
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
        except sqlite3.Error as e:
            raise UploadRejected("文件不是有效的 SQLite 数据库或已损坏") from e
        os.chmod(tmp, 0o444)
        os.replace(tmp, out_path)
    except UploadRejected:
        _silent_unlink(tmp)
        raise
    except OSError as e:
        _silent_unlink(tmp)
        raise UploadRejected("数据库文件保存失败，请重新上传") from e


# ---------------------------------------------------------------------------
# detail / sample (read-only)
# ---------------------------------------------------------------------------


def _jsonable(v: Any) -> Any:
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return v


def table_details(path: Path) -> List[Dict[str, Any]]:
    """Tables with columns and row counts (detail endpoint)."""
    conn = open_readonly(path)
    try:
        result = []
        for t in inspect_sqlite(path):
            quoted = '"' + t["name"].replace('"', '""') + '"'
            n = conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
            result.append({**t, "row_count": int(n)})
        return result
    finally:
        conn.close()


def sample_rows(path: Path, table: str, limit: int = SAMPLE_LIMIT) -> List[Dict[str, Any]]:
    """Up to ``limit`` rows of ``table`` as dicts. ``table`` must be a real table name."""
    limit = max(1, min(int(limit), SAMPLE_LIMIT))
    conn = open_readonly(path)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ? AND name NOT LIKE 'sqlite_%'", (table,)
        ).fetchone()
        if not exists:
            raise KeyError(table)
        quoted = '"' + table.replace('"', '""') + '"'
        cur = conn.execute(f"SELECT * FROM {quoted} LIMIT {int(limit)}")
        names = [d[0] for d in cur.description]
        return [{n: _jsonable(v) for n, v in zip(names, row)} for row in cur.fetchall()]
    finally:
        conn.close()


def safe_table_name(raw: str) -> str:
    """把展示名收敛成合法的 SQLite 表名（保留中文，标点转下划线）。"""
    return _identifier(raw or "", "table_1", set())


def csv_file_to_sqlite(csv_path: Path, out_path: Path, table_name: str) -> int:
    """单文件 CSV：包装成只含一个成员的 zip，复用同一套校验与类型推断。"""
    tmp_zip = out_path.with_name(out_path.name + ".src.zip")
    try:
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(csv_path, arcname=f"{safe_table_name(table_name)}.csv")
        return csv_zip_to_sqlite(tmp_zip, out_path)
    finally:
        _silent_unlink(tmp_zip)
