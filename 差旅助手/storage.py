#数据
from __future__ import annotations

import functools
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from skills import SessionState

try:
    import sqlite3
except Exception as exc:  # pragma: no cover
    raise RuntimeError(f"sqlite3 import failed: {exc}") from exc

BASE_DIR = Path(__file__).resolve().parent
# 容器里把数据库放到挂载卷上（APP_DB_PATH=/data/app_data.sqlite3），本地默认仍在项目目录
DB_PATH = Path(os.getenv("APP_DB_PATH") or (BASE_DIR / "app_data.sqlite3"))


# ═══════════════════════════════════════════════════════════════
# Storage — SQLite持久化层 (4张表设计)
# users: SHA256密码哈希, 不存明文
# conversations: 按updated_at排序, 活跃会话优先
# messages: user/assistant角色分离
# conversation_states: UPSERT更新, 槽位状态持久化
# check_same_thread=False: FastAPI多线程安全
# 预留MySQL配置项, 可无缝切换
# ═══════════════════════════════════════════════════════════════
def _locked(fn):
    """所有读写走同一把可重入锁：单连接 + 多线程下避免事务交错。"""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


class Storage:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
        self.conn.row_factory = sqlite3.Row
        self._init_tables()

    def _init_tables(self) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                title TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        # 增量迁移：老库的 messages 表没有 meta 列；meta 存助手消息附带的结构化方案（推荐卡片、车次表）
        columns = [row[1] for row in cur.execute("PRAGMA table_info(messages)").fetchall()]
        if "meta" not in columns:
            cur.execute("ALTER TABLE messages ADD COLUMN meta TEXT")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_states (
                conversation_id TEXT PRIMARY KEY,
                state_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        self.conn.commit()

    @staticmethod
    def hash_password(password: str) -> str:
        return hashlib.sha256(password.encode("utf-8")).hexdigest()

    @_locked
    def create_user(self, username: str, password: str) -> Dict[str, Any]:
        user_id = f"u_{uuid.uuid4().hex[:10]}"
        now = int(time.time())
        self.conn.execute(
            "INSERT INTO users(id, username, password_hash, created_at) VALUES(?,?,?,?)",
            (user_id, username, self.hash_password(password), now),
        )
        self.conn.commit()
        return {"user_id": user_id, "username": username, "created_at": now}

    @_locked
    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        return dict(row) if row else None

    @_locked
    def verify_user(self, username: str, password: str) -> Optional[Dict[str, Any]]:
        user = self.get_user_by_username(username)
        if not user:
            return None
        if user["password_hash"] != self.hash_password(password):
            return None
        return {"user_id": user["id"], "username": user["username"]}

    @_locked
    def create_conversation(self, user_id: str, title: Optional[str] = None) -> Dict[str, Any]:
        conv_id = f"c_{uuid.uuid4().hex[:10]}"
        now = int(time.time())
        title = title or f"新会话 {time.strftime('%m-%d %H:%M', time.localtime(now))}"
        self.conn.execute(
            "INSERT INTO conversations(id, user_id, title, created_at, updated_at) VALUES(?,?,?,?,?)",
            (conv_id, user_id, title, now, now),
        )
        self.conn.commit()
        return {"conversation_id": conv_id, "title": title, "created_at": now, "updated_at": now}

    @_locked
    def list_conversations(self, user_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM conversations WHERE user_id=? ORDER BY updated_at DESC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    @_locked
    def get_conversation(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        return dict(row) if row else None

    @_locked
    def touch_conversation(self, conversation_id: str) -> None:
        self.conn.execute(
            "UPDATE conversations SET updated_at=? WHERE id=?",
            (int(time.time()), conversation_id),
        )
        self.conn.commit()

    @_locked
    def add_message(
        self, conversation_id: str, role: str, content: str, meta: Optional[Dict[str, Any]] = None
    ) -> None:
        meta_json = json.dumps(meta, ensure_ascii=False) if meta else None
        self.conn.execute(
            "INSERT INTO messages(id, conversation_id, role, content, created_at, meta) VALUES(?,?,?,?,?,?)",
            (f"m_{uuid.uuid4().hex[:12]}", conversation_id, role, content, int(time.time()), meta_json),
        )
        self.conn.commit()
        self.touch_conversation(conversation_id)

    @_locked
    def list_messages(self, conversation_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT role, content, created_at, meta FROM messages WHERE conversation_id=? ORDER BY created_at ASC, rowid ASC",
            (conversation_id,),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            raw = item.pop("meta", None)
            try:
                item["meta"] = json.loads(raw) if raw else None
            except (TypeError, ValueError):
                item["meta"] = None
            out.append(item)
        return out

    @_locked
    def save_state(self, conversation_id: str, state: SessionState) -> None:
        payload = state.model_dump_json()
        now = int(time.time())
        self.conn.execute(
            "INSERT INTO conversation_states(conversation_id, state_json, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(conversation_id) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at",
            (conversation_id, payload, now),
        )
        self.conn.commit()

    @_locked
    def load_state(self, conversation_id: str) -> Optional[SessionState]:
        row = self.conn.execute(
            "SELECT state_json FROM conversation_states WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()
        if not row:
            return None
        return SessionState.model_validate_json(row[0])

    @_locked
    def cleanup_guest_users(self, days: int = 7) -> int:
        """删除 N 天前创建的游客账号及其会话/消息/状态，返回删除账号数。"""
        cutoff = int(time.time()) - max(1, days) * 86400
        cur = self.conn.cursor()
        rows = cur.execute(
            "SELECT id FROM users WHERE username LIKE 'guest\\_%' ESCAPE '\\' AND created_at < ?",
            (cutoff,),
        ).fetchall()
        removed = 0
        for (uid,) in rows:
            convs = [r[0] for r in cur.execute(
                "SELECT id FROM conversations WHERE user_id=?", (uid,)).fetchall()]
            for cid in convs:
                cur.execute("DELETE FROM messages WHERE conversation_id=?", (cid,))
                cur.execute("DELETE FROM conversation_states WHERE conversation_id=?", (cid,))
            cur.execute("DELETE FROM conversations WHERE user_id=?", (uid,))
            cur.execute("DELETE FROM users WHERE id=?", (uid,))
            removed += 1
        self.conn.commit()
        return removed


storage = Storage()
