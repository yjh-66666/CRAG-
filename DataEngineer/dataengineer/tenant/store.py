"""Unified MySQL access for tenant system data.

Rules (see ``deploy/DEPLOY_LOG.md`` → 多租户):
  - This is the ONLY module that talks to MySQL for accounts / databases / usage.
  - Every function acting for a user takes ``user_id`` as its first argument and
    puts it in the ``WHERE`` clause, so row ids from another tenant never match.
  - Login tokens are stored as SHA-256 hashes only.
  - All DATETIME values are written and compared in UTC.

Connection string comes from the environment variable ``DE_MYSQL_URL``::

    mysql://user:password@host:3306/dbname
"""

import os
import queue
import re
import uuid
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional

from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)

MYSQL_URL_ENV = "DE_MYSQL_URL"
SESSION_TTL_HOURS = 12

DB_STATUS_PROCESSING = "processing"
DB_STATUS_READY = "ready"
DB_STATUS_FAILED = "failed"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS `users` (
        `user_id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
        `username` VARCHAR(32) NOT NULL,
        `password_hash` VARCHAR(255) NOT NULL,
        `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        `disabled` TINYINT(1) NOT NULL DEFAULT 0,
        PRIMARY KEY (`user_id`),
        UNIQUE KEY `uk_users_username` (`username`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS `login_tokens` (
        `token_hash` CHAR(64) NOT NULL,
        `user_id` INT UNSIGNED NOT NULL,
        `expires_at` DATETIME NOT NULL,
        PRIMARY KEY (`token_hash`),
        KEY `idx_login_tokens_user` (`user_id`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS `databases` (
        `db_id` INT UNSIGNED NOT NULL AUTO_INCREMENT,
        `user_id` INT UNSIGNED NOT NULL,
        `name` VARCHAR(100) NOT NULL,
        `status` ENUM('processing', 'ready', 'failed') NOT NULL DEFAULT 'processing',
        `size_bytes` BIGINT NOT NULL DEFAULT 0,
        `table_count` INT NOT NULL DEFAULT 0,
        `error_msg` VARCHAR(500) NULL,
        `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (`db_id`),
        KEY `idx_databases_user` (`user_id`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS `usage_daily` (
        `user_id` INT UNSIGNED NOT NULL,
        `day` DATE NOT NULL,
        `count` INT NOT NULL DEFAULT 0,
        PRIMARY KEY (`user_id`, `day`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS `usage_site_daily` (
        `day` DATE NOT NULL,
        `count` INT NOT NULL DEFAULT 0,
        PRIMARY KEY (`day`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS `usage_log` (
        `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        `user_id` INT UNSIGNED NOT NULL,
        `db_id` INT UNSIGNED NULL,
        `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        `detail` VARCHAR(500) NULL,
        PRIMARY KEY (`id`),
        KEY `idx_usage_log_user_time` (`user_id`, `created_at`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS `chat_sessions` (
        `session_id` VARCHAR(64) NOT NULL,
        `user_id` INT UNSIGNED NOT NULL,
        `title` VARCHAR(200) NOT NULL DEFAULT '新会话',
        `scope_db_id` INT UNSIGNED NULL,
        `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (`session_id`),
        KEY `idx_chat_sessions_user` (`user_id`, `updated_at`)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
)


class TenantStoreError(RuntimeError):
    """Base class for tenant store failures."""


class TenantStoreUnavailable(TenantStoreError):
    """MySQL could not be reached or rejected a statement (maps to HTTP 503)."""


class DuplicateUsername(TenantStoreError):
    """Username already taken (maps to HTTP 409)."""


def utcnow() -> datetime:
    """Naive UTC timestamp, matching ``DATETIME`` columns written in UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def session_expiry(now: Optional[datetime] = None) -> datetime:
    return (now or utcnow()) + timedelta(hours=SESSION_TTL_HOURS)


class TenantStore:
    """MySQL access layer. One instance per process is enough (see ``get_store``)."""

    def __init__(self, mysql_url: str):
        self._mysql_url = mysql_url
        self._schema_ready = False
        self._schema_lock = threading.Lock()
        # Reuse a handful of pymysql connections instead of opening one per query.
        self._pool = queue.LifoQueue(maxsize=8)

    # -- connections ---------------------------------------------------------

    def _connect(self):
        """Borrow a healthy pooled connection, or open a new one."""
        while True:
            try:
                conn = self._pool.get_nowait()
            except queue.Empty:
                return self._new_connection()
            try:
                conn.ping(reconnect=True)
                return conn
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass

    def _release(self, conn) -> None:
        """Return a healthy connection to the pool; discard broken ones."""
        if not getattr(conn, "open", False):
            return
        try:
            conn.ping(reconnect=False)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            self._pool.put_nowait(conn)
            return
        except queue.Full:
            pass
        try:
            conn.close()
        except Exception:
            pass

    def _new_connection(self):
        try:
            import pymysql
            from urllib.parse import unquote, urlparse

            parsed = urlparse(self._mysql_url)
            if parsed.scheme not in ("mysql", "mysql+pymysql") or not parsed.hostname:
                raise ValueError(f"unsupported scheme in {MYSQL_URL_ENV}")
            return pymysql.connect(
                host=parsed.hostname,
                port=parsed.port or 3306,
                user=unquote(parsed.username or ""),
                password=unquote(parsed.password or ""),
                database=parsed.path.lstrip("/"),
                charset="utf8mb4",
                connect_timeout=5,
                read_timeout=15,
                write_timeout=15,
                autocommit=False,
                cursorclass=pymysql.cursors.DictCursor,
                init_command="SET time_zone = '+00:00'",
            )
        except Exception as e:  # noqa: BLE001 - never leak driver details / credentials
            logger.error(f"MySQL connection failed: {type(e).__name__}")
            raise TenantStoreUnavailable("系统数据暂不可用") from e

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        """Yield a connection; commit on success, roll back on any exception."""
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except DuplicateUsername:
            conn.rollback()
            raise
        except Exception as e:
            conn.rollback()
            raise self._wrap(e) from e
        finally:
            self._release(conn)

    @staticmethod
    def _wrap(e: Exception) -> Exception:
        if isinstance(e, TenantStoreError):
            return e
        logger.error(f"MySQL statement failed: {type(e).__name__}")
        return TenantStoreUnavailable("系统数据暂不可用")

    def init_schema(self) -> None:
        """Create the tables if they do not exist yet (idempotent)."""
        with self._schema_lock:
            if self._schema_ready:
                return
            with self.transaction() as conn:
                for ddl in _SCHEMA:
                    conn.cursor().execute(ddl)
            self._schema_ready = True

    def check(self) -> bool:
        """Cheap liveness probe: ``SELECT 1`` and make sure the schema exists."""
        self.init_schema()
        with self.transaction() as conn:
            conn.cursor().execute("SELECT 1")
        return True

    # -- users ---------------------------------------------------------------

    def create_user(self, username: str, password_hash: str) -> int:
        """Create an account and return its ``user_id``. Raises ``DuplicateUsername``."""
        with self.transaction() as conn:
            try:
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO `users` (`username`, `password_hash`) VALUES (%s, %s)",
                    (username, password_hash),
                )
                return int(cur.lastrowid)
            except Exception as e:
                if getattr(e, "args", (None, None))[0] == 1062:
                    raise DuplicateUsername("用户名已被使用") from e
                raise

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT `user_id`, `username`, `password_hash`, `disabled` FROM `users` WHERE `username` = %s",
                (username,),
            )
            return cur.fetchone()

    def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        """Own profile lookup. ``user_id`` is both the actor and the filter."""
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT `user_id`, `username`, `disabled` FROM `users` WHERE `user_id` = %s",
                (user_id,),
            )
            return cur.fetchone()

    # -- login tokens --------------------------------------------------------

    def create_login_token(self, user_id: int, token_hash: str) -> datetime:
        """Store a token hash for ``user_id``; returns the expiry time (UTC)."""
        expires_at = session_expiry()
        with self.transaction() as conn:
            conn.cursor().execute(
                "INSERT INTO `login_tokens` (`token_hash`, `user_id`, `expires_at`) VALUES (%s, %s, %s)",
                (token_hash, user_id, expires_at),
            )
        return expires_at

    def get_user_by_token(self, token_hash: str) -> Optional[Dict[str, Any]]:
        """Resolve a token hash to its live, enabled user (``None`` if unknown/expired)."""
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT u.`user_id`, u.`username`, u.`disabled`, t.`expires_at` "
                "FROM `login_tokens` t JOIN `users` u ON u.`user_id` = t.`user_id` "
                "WHERE t.`token_hash` = %s",
                (token_hash,),
            )
            row = cur.fetchone()
        if row is None or row["disabled"]:
            return None
        expires_at = row["expires_at"]
        if expires_at <= utcnow():
            self.delete_expired_tokens()
            return None
        return {"user_id": int(row["user_id"]), "username": row["username"], "expires_at": expires_at}

    def delete_login_token(self, user_id: int, token_hash: str) -> bool:
        """Log out one session. Only the owning user's token row can be deleted."""
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM `login_tokens` WHERE `user_id` = %s AND `token_hash` = %s",
                (user_id, token_hash),
            )
            return cur.rowcount > 0

    def delete_login_tokens(self, user_id: int) -> int:
        """Log out every session of ``user_id``."""
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM `login_tokens` WHERE `user_id` = %s", (user_id,))
            return cur.rowcount

    def delete_expired_tokens(self) -> int:
        """Housekeeping: drop expired tokens (no owner, nothing tenant-visible)."""
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM `login_tokens` WHERE `expires_at` <= %s", (utcnow(),))
            return cur.rowcount

    # -- chat sessions (metadata/ownership; message content stays in the session store)

    def get_chat_session(self, user_id: int, session_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a session **of this user**; another user's id never matches."""
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT `session_id`, `user_id`, `title`, `scope_db_id`, `created_at` "
                "FROM `chat_sessions` WHERE `session_id` = %s AND `user_id` = %s",
                (session_id, int(user_id)),
            )
            return cur.fetchone()

    def ensure_chat_session(self, user_id: int, session_id: str) -> Optional[Dict[str, Any]]:
        """Create the session row for a new id, or return it if it belongs to this user.

        Returns ``None`` when the id exists for **another** user (caller must 404)
        or when the id is not a safe session id.
        """
        if not session_id or len(session_id) > 64 or not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
            return None
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT `user_id`, `title` FROM `chat_sessions` WHERE `session_id` = %s",
                (session_id,),
            )
            row = cur.fetchone()
            if row is not None:
                return row if int(row["user_id"]) == int(user_id) else None
            cur.execute(
                "INSERT IGNORE INTO `chat_sessions` (`session_id`, `user_id`, `title`) VALUES (%s, %s, %s)",
                (session_id, int(user_id), "新会话"),
            )
            cur.execute(
                "SELECT `user_id`, `title` FROM `chat_sessions` WHERE `session_id` = %s",
                (session_id,),
            )
            row = cur.fetchone()
            return row if row is not None and int(row["user_id"]) == int(user_id) else None

    def rename_chat_session(self, user_id: int, session_id: str, title: str) -> bool:
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE `chat_sessions` SET `title` = %s, `updated_at` = UTC_TIMESTAMP() "
                "WHERE `session_id` = %s AND `user_id` = %s",
                (title, session_id, int(user_id)),
            )
            return cur.rowcount > 0

    def create_chat_session(self, user_id: int, title: str = "新会话", scope_db_id: Optional[int] = None) -> str:
        session_id = str(uuid.uuid4())
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO `chat_sessions` (`session_id`, `user_id`, `title`, `scope_db_id`) VALUES (%s, %s, %s, %s)",
                (session_id, int(user_id), title, scope_db_id),
            )
        return session_id

    def update_chat_session_scope(self, user_id: int, session_id: str, scope_db_id: Optional[int]) -> bool:
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE `chat_sessions` SET `scope_db_id` = %s, `updated_at` = UTC_TIMESTAMP() "
                "WHERE `session_id` = %s AND `user_id` = %s",
                (scope_db_id, session_id, int(user_id)),
            )
            return cur.rowcount > 0

    def delete_chat_session(self, user_id: int, session_id: str) -> bool:
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM `chat_sessions` WHERE `session_id` = %s AND `user_id` = %s",
                (session_id, int(user_id)),
            )
            return cur.rowcount > 0

    def clear_scope_for_database(self, user_id: int, db_id: int) -> None:
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE `chat_sessions` SET `scope_db_id` = NULL, `updated_at` = UTC_TIMESTAMP() "
                "WHERE `user_id` = %s AND `scope_db_id` = %s",
                (int(user_id), int(db_id)),
            )

    def list_chat_sessions(self, user_id: int) -> List[Dict[str, Any]]:
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT `session_id`, `title`, `scope_db_id`, `created_at`, `updated_at` "
                "FROM `chat_sessions` WHERE `user_id` = %s ORDER BY `updated_at` DESC",
                (int(user_id),),
            )
            return list(cur.fetchall())

    # -- databases (one row = one uploaded database; M2 fills these in) -------

    def create_database(self, user_id: int, name: str, status: str = DB_STATUS_PROCESSING) -> int:
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO `databases` (`user_id`, `name`, `status`) VALUES (%s, %s, %s)",
                (user_id, name, status),
            )
            return int(cur.lastrowid)

    def get_database(self, user_id: int, db_id: int) -> Optional[Dict[str, Any]]:
        """Fetch one database **of ``user_id``**; another user's id never matches."""
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT `db_id`, `user_id`, `name`, `status`, `size_bytes`, `table_count`, `error_msg`, `created_at` "
                "FROM `databases` WHERE `user_id` = %s AND `db_id` = %s",
                (user_id, db_id),
            )
            return cur.fetchone()

    def list_databases(self, user_id: int) -> List[Dict[str, Any]]:
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT `db_id`, `name`, `status`, `size_bytes`, `table_count`, `error_msg`, `created_at` "
                "FROM `databases` WHERE `user_id` = %s ORDER BY `db_id`",
                (user_id,),
            )
            return list(cur.fetchall())

    def count_databases(self, user_id: int) -> int:
        """只统计占用名额的记录：失败的上传不应占用户的 5 个位置。"""
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT COUNT(*) AS n FROM `databases` "
                "WHERE `user_id` = %s AND `status` IN (%s, %s)",
                (user_id, DB_STATUS_PROCESSING, DB_STATUS_READY),
            )
            return int(cur.fetchone()["n"])

    def get_daily_usage(self, user_id: int, day: str) -> int:
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT `count` FROM `usage_daily` WHERE `user_id` = %s AND `day` = %s",
                (user_id, day),
            )
            row = cur.fetchone()
            return int(row["count"]) if row else 0

    def try_consume_daily(
        self, user_id: int, day: str, limit: int, site_limit: int = 200
    ) -> str:
        """原子地占用一次额度。

        Returns ``"ok"``, ``"user_limit"`` or ``"site_limit"``.
        """
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO `usage_daily`(`user_id`,`day`,`count`) VALUES(%s,%s,0) "
                "ON DUPLICATE KEY UPDATE `count` = `count`",
                (user_id, day),
            )
            cur.execute(
                "SELECT `count` FROM `usage_daily` WHERE `user_id` = %s AND `day` = %s FOR UPDATE",
                (user_id, day),
            )
            row = cur.fetchone()
            used = int(row["count"]) if row else 0
            if used >= limit:
                return "user_limit"

            cur.execute(
                "INSERT INTO `usage_site_daily`(`day`,`count`) VALUES(%s,0) "
                "ON DUPLICATE KEY UPDATE `count` = `count`",
                (day,),
            )
            cur.execute(
                "SELECT `count` FROM `usage_site_daily` WHERE `day` = %s FOR UPDATE",
                (day,),
            )
            site_row = cur.fetchone()
            site_used = int(site_row["count"]) if site_row else 0
            if site_used >= site_limit:
                return "site_limit"

            cur.execute(
                "UPDATE `usage_daily` SET `count` = `count` + 1 WHERE `user_id` = %s AND `day` = %s",
                (user_id, day),
            )
            cur.execute(
                "UPDATE `usage_site_daily` SET `count` = `count` + 1 WHERE `day` = %s",
                (day,),
            )
            return "ok"

    def refund_daily(self, user_id: int, day: str) -> None:
        """提问失败时退还额度，最低退到 0（用户与全站计数一起退）。"""
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE `usage_daily` SET `count` = GREATEST(`count` - 1, 0) "
                "WHERE `user_id` = %s AND `day` = %s",
                (user_id, day),
            )
            cur.execute(
                "UPDATE `usage_site_daily` SET `count` = GREATEST(`count` - 1, 0) "
                "WHERE `day` = %s",
                (day,),
            )

    def update_database(self, user_id: int, db_id: int, **fields: Any) -> bool:
        """Update allowed columns of one database owned by ``user_id``."""
        allowed = {"name", "status", "size_bytes", "table_count", "error_msg"}
        if not fields or set(fields) - allowed:
            raise ValueError(f"update_database: invalid fields {sorted(fields)}")
        assignments = ", ".join(f"`{k}` = %s" for k in fields)
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                f"UPDATE `databases` SET {assignments} WHERE `user_id` = %s AND `db_id` = %s",
                (*fields.values(), user_id, db_id),
            )
            return cur.rowcount > 0

    def delete_database(self, user_id: int, db_id: int) -> bool:
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM `databases` WHERE `user_id` = %s AND `db_id` = %s",
                (user_id, db_id),
            )
            return cur.rowcount > 0

    def list_databases_with_status(self, status: str) -> List[Dict[str, Any]]:
        """Housekeeping (startup recovery): every row in ``status`` across all users."""
        with self.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT `db_id`, `user_id` FROM `databases` WHERE `status` = %s ORDER BY `db_id`",
                (status,),
            )
            return list(cur.fetchall())


_store: Optional[TenantStore] = None
_store_lock = threading.Lock()


def get_store() -> TenantStore:
    """Process-wide store built from ``DE_MYSQL_URL`` (lazily, once)."""
    global _store
    with _store_lock:
        if _store is None:
            url = os.environ.get(MYSQL_URL_ENV, "").strip()
            if not url:
                raise TenantStoreUnavailable(f"未配置 {MYSQL_URL_ENV}")
            _store = TenantStore(url)
        return _store


def reset_store() -> None:
    """Drop the cached store (tests / configuration reload)."""
    global _store
    with _store_lock:
        _store = None
