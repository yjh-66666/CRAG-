"""Database management endpoints for the multi-tenant service (task book 6.4 / 6.7).

All under ``/api/v1/databases``; every request needs a session cookie (``tenant_guard``)
and the user id comes ONLY from that cookie. Database ids in the URL are looked up with
``store.get_database(user_id, db_id)`` — another user's id never matches and gets a plain
404, so responses never reveal whether the id exists.

Endpoints
    GET    /                          list the current user's databases
    POST   /                          upload (.sqlite/.db or .zip of CSVs) → 202, ``processing``
    GET    /{db_id}                   detail: tables, columns, row counts
    GET    /{db_id}/tables/{table}/sample   up to 20 rows of one table
    DELETE /{db_id}                   delete (409 while a chat on it is running)
    POST   /{db_id}/select            make it the "current database" (HttpOnly cookie)
    POST   /deselect                  clear the current database
"""

import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, Field

from dataengineer.api import deps
from dataengineer.api.auth.tenant_auth_provider import DB_COOKIE, SESSION_MAX_AGE, TenantAuthProvider, project_name_for
from dataengineer.api.auth.tenant_guard import current_session
from dataengineer.tenant import store as tenant_store
from dataengineer.tenant import upload as up
from dataengineer.tenant.worker import UPLOAD_PREFIX, UploadWorker
from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/databases", tags=["databases"])

NOT_FOUND_MSG = "数据库不存在"


# ---------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------


class ColumnDetail(BaseModel):
    name: str
    type: str


class TableDetail(BaseModel):
    name: str
    columns: List[ColumnDetail] = Field(default_factory=list)
    row_count: int = 0


class DatabaseInfo(BaseModel):
    db_id: int
    name: str
    status: str
    size_bytes: int = 0
    table_count: int = 0
    error_msg: Optional[str] = None
    created_at: Optional[datetime] = None
    is_current: bool = False


class DatabaseDetail(DatabaseInfo):
    tables: List[TableDetail] = Field(default_factory=list)


class UploadAccepted(BaseModel):
    db_id: int
    name: str
    status: str


class SampleResponse(BaseModel):
    table: str
    columns: List[str]
    rows: List[Dict[str, Any]]


class DeletedResponse(BaseModel):
    db_id: int
    deleted: bool = True


class SelectResponse(BaseModel):
    db_id: int
    name: str


class MessageResponse(BaseModel):
    success: bool
    message: str


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _user_id(request: Request) -> int:
    session = current_session(request)
    if session is None:  # the guard already answered 401; defensive only
        raise HTTPException(status_code=401, detail="未登录或登录已过期，请重新登录")
    return int(session["user_id"])


def _provider(request: Request) -> TenantAuthProvider:
    return request.app.state.tenant_provider


def _worker(request: Request) -> UploadWorker:
    worker = getattr(request.app.state, "upload_worker", None)
    if worker is None:
        raise HTTPException(status_code=503, detail="上传处理服务暂不可用，请稍后重试")
    return worker


def _store() -> tenant_store.TenantStore:
    try:
        store = tenant_store.get_store()
        store.init_schema()
        return store
    except tenant_store.TenantStoreError as e:
        raise HTTPException(status_code=503, detail="系统数据暂不可用，请稍后重试") from e


def _owned(request: Request, db_id: int) -> Dict[str, Any]:
    row = _store().get_database(_user_id(request), db_id)
    if row is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_MSG)
    return row


def _info(row: Dict[str, Any], request: Request) -> DatabaseInfo:
    return DatabaseInfo(
        db_id=int(row["db_id"]),
        name=row["name"],
        status=row["status"],
        size_bytes=int(row["size_bytes"] or 0),
        table_count=int(row["table_count"] or 0),
        error_msg=row.get("error_msg"),
        created_at=row.get("created_at"),
        is_current=request.cookies.get(DB_COOKIE) == str(row["db_id"]),
    )


def _rmtree_inside(path: Path, root: Path) -> None:
    """Delete ``path`` only when it really sits below ``root`` (never follows a stray path)."""
    try:
        p = path.resolve()
        r = root.resolve()
    except OSError:
        return
    if r not in p.parents:
        logger.error(f"refusing to remove {p} (not inside {r})")
        return
    if p.exists():
        shutil.rmtree(p, ignore_errors=True)


def _db_path(provider: TenantAuthProvider, user_id: int, db_id: int) -> Path:
    return Path(provider.db_path(user_id, db_id))


# ---------------------------------------------------------------------------
# list / detail / sample
# ---------------------------------------------------------------------------


@router.get("", response_model=List[DatabaseInfo])
def list_databases(request: Request) -> List[DatabaseInfo]:
    rows = _store().list_databases(_user_id(request))
    return [_info(r, request) for r in rows]


@router.get("/{db_id}", response_model=DatabaseDetail)
def database_detail(db_id: int, request: Request) -> DatabaseDetail:
    row = _owned(request, db_id)
    info = _info(row, request)
    tables: List[TableDetail] = []
    if row["status"] == tenant_store.DB_STATUS_READY:
        path = _db_path(_provider(request), _user_id(request), db_id)
        try:
            tables = [TableDetail(**t) for t in up.table_details(path)]
        except up.UploadRejected as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        except OSError as e:
            raise HTTPException(status_code=409, detail="数据库文件缺失，请重新上传") from e
    return DatabaseDetail(**info.model_dump(), tables=tables)


@router.get("/{db_id}/tables/{table_name}/sample", response_model=SampleResponse)
def table_sample(db_id: int, table_name: str, request: Request, limit: int = up.SAMPLE_LIMIT) -> SampleResponse:
    _owned(request, db_id)
    path = _db_path(_provider(request), _user_id(request), db_id)
    try:
        rows = up.sample_rows(path, table_name, limit)
    except KeyError:
        raise HTTPException(status_code=404, detail="数据表不存在") from None
    except up.UploadRejected as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except OSError as e:
        raise HTTPException(status_code=409, detail="数据库文件缺失，请重新上传") from e
    return SampleResponse(table=table_name, columns=list(rows[0].keys()) if rows else [], rows=rows)


# ---------------------------------------------------------------------------
# upload
# ---------------------------------------------------------------------------


@router.post("", response_model=UploadAccepted, status_code=202)
async def upload_database(
    request: Request,
    file: UploadFile = File(...),
    name: Optional[str] = Form(default=None),
) -> UploadAccepted:
    user_id = _user_id(request)
    provider = _provider(request)
    err = up.check_filename(file.filename)
    if err:
        raise HTTPException(status_code=400, detail=err)
    ext = up.split_ext(file.filename)
    display = (up.display_name(name, "") if name else "") or up.display_name(file.filename)

    store = _store()
    if store.count_databases(user_id) >= up.MAX_USER_DATABASES:
        raise HTTPException(status_code=409, detail=f"每个用户最多保存 {up.MAX_USER_DATABASES} 个数据库，请先删除不用的数据库")

    # The body is already spooled by Starlette; enforce our own limit by reading it once.
    spool = file.file
    try:
        total = 0
        while True:
            chunk = spool.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > up.MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="文件超过 50MB")
        spool.seek(0)
        if ext == ".zip":
            up.check_zip(spool)
            spool.seek(0)
    except up.UploadRejected as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except OSError as e:
        raise HTTPException(status_code=400, detail="文件读取失败，请重新上传") from e

    db_id = store.create_database(user_id, display)
    tenant_dir = _db_path(provider, user_id, db_id).parent
    tenant_dir.mkdir(parents=True, exist_ok=True)
    try:
        up.copy_with_limit(spool, tenant_dir / f"{UPLOAD_PREFIX}{ext}", up.MAX_UPLOAD_BYTES, "文件超过 50MB")
    except up.UploadRejected as e:
        store.delete_database(user_id, db_id)
        shutil.rmtree(tenant_dir, ignore_errors=True)
        raise HTTPException(status_code=413, detail=str(e)) from None

    # 单文件 SQLite 直接读 sqlite_master 校验：空库当场 400，不必等到后台失败
    if ext in (".sqlite", ".db"):
        try:
            sync_tables = up.inspect_sqlite(tenant_dir / f"{UPLOAD_PREFIX}{ext}")
        except up.UploadRejected as e:
            store.delete_database(user_id, db_id)
            shutil.rmtree(tenant_dir, ignore_errors=True)
            raise HTTPException(status_code=400, detail=str(e)) from None
        if not sync_tables:
            store.delete_database(user_id, db_id)
            shutil.rmtree(tenant_dir, ignore_errors=True)
            raise HTTPException(status_code=400, detail="数据库里没有表") from None

    _worker(request).enqueue(user_id, db_id)
    logger.info(f"upload accepted: user={user_id} db={db_id} name={display!r} bytes={total}")
    return UploadAccepted(db_id=db_id, name=display, status=tenant_store.DB_STATUS_PROCESSING)


# ---------------------------------------------------------------------------
# delete / select
# ---------------------------------------------------------------------------


@router.delete("/{db_id}", response_model=DeletedResponse)
async def delete_database(db_id: int, request: Request, response: Response) -> DeletedResponse:
    user_id = _user_id(request)
    provider = _provider(request)
    row = _owned(request, db_id)
    project = project_name_for(user_id, db_id)

    cache = deps.get_service_cache()
    svc = cache.peek(project) if cache is not None else None
    if svc is not None and svc.has_active_tasks():
        raise HTTPException(status_code=409, detail="该数据库正在对话中，请等待对话结束后再删除")
    if cache is not None:
        await cache.evict(project)  # closes connections to the files we are about to remove
    provider.forget_config(user_id, db_id)

    # Index ({home}/data/<project>) and sessions ({home}/sessions/<project>) of this database.
    try:
        cfg = provider.build_config(user_id, db_id, provider.db_path(user_id, db_id))
        home = Path(cfg.home)
        _rmtree_inside(Path(cfg.session_dir), home)
        _rmtree_inside(Path(cfg.rag_storage_path()).parent, home)
    except Exception as e:  # noqa: BLE001 - the upload itself must still be removed
        logger.error(f"could not locate index/session dirs for {project}: {type(e).__name__}: {e}")

    final = _db_path(provider, user_id, db_id)
    if final.exists():
        try:
            os.chmod(final, 0o644)
        except OSError:
            pass
    shutil.rmtree(final.parent, ignore_errors=True)

    _store().delete_database(user_id, db_id)
    # C3: deleting a database keeps history; sessions scoped to it fall back to all DBs.
    _store().clear_scope_for_database(user_id, db_id)
    if request.cookies.get(DB_COOKIE) == str(db_id):
        response.delete_cookie(DB_COOKIE, path="/")
    logger.info(f"database deleted: user={user_id} db={db_id}")
    return DeletedResponse(db_id=db_id)


