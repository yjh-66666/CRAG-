"""Single-concurrency background worker that turns an upload into a usable database.

Pipeline per upload (task book 6.4):
    ``processing`` row  →  validate / convert to ``data.sqlite``  →  build vector index
    →  ``ready``   (any failure → ``failed`` with a Chinese ``error_msg``)

Design points:
  - One daemon thread drains a queue, so only one index is built at a time (memory).
  - ``recover()`` re-enqueues every row still ``processing`` after a restart; the raw
    upload (``upload.<ext>``) is kept until the database is ``ready`` so this is idempotent.
  - The worker only ever touches ``{tenants_dir}/<user_id>/<db_id>/`` built from ints.
"""

import os
import queue
import shutil
import threading
import traceback
from pathlib import Path
from typing import Optional

from dataengineer.api.auth.tenant_auth_provider import TenantAuthProvider
from dataengineer.tenant import indexer as indexer_mod
from dataengineer.tenant import store as tenant_store
from dataengineer.tenant.upload import (
    csv_file_to_sqlite,
    UploadRejected,
    csv_zip_to_sqlite,
    inspect_sqlite,
    sqlite_upload_to_database,
)
from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)

UPLOAD_PREFIX = "upload"
DB_FILE_NAME = "data.sqlite"


class UploadWorker:
    def __init__(self, provider: TenantAuthProvider, indexer: Optional[indexer_mod.Indexer] = None):
        self._provider = provider
        self._indexer = indexer
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._busy = False

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="tenant-upload-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def recover(self) -> int:
        """Re-enqueue ``processing`` rows left over from a previous process."""
        rows = tenant_store.get_store().list_databases_with_status(tenant_store.DB_STATUS_PROCESSING)
        for row in rows:
            self.enqueue(int(row["user_id"]), int(row["db_id"]))
        return len(rows)

    def enqueue(self, user_id: int, db_id: int) -> None:
        self._queue.put((int(user_id), int(db_id)))

    @property
    def busy(self) -> bool:
        return self._busy

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Block until the queue is drained (used by tests / shutdown)."""
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._queue.empty() and not self._busy:
                return True
            time.sleep(0.05)
        return False

    # -- worker loop ---------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            self._busy = True
            try:
                self.process(*item)
            except Exception:  # noqa: BLE001 - a broken upload must not kill the worker
                logger.error(f"upload worker crashed on {item}:\n{traceback.format_exc()}")
            finally:
                self._busy = False
                self._queue.task_done()

    # -- processing ----------------------------------------------------------

    def _tenant_dir(self, user_id: int, db_id: int) -> Path:
        return Path(self._provider.db_path(user_id, db_id)).parent

    def _fail(self, user_id: int, db_id: int, message: str) -> None:
        logger.warning(f"upload {user_id}/{db_id} failed: {message}")
        try:
            tenant_store.get_store().update_database(
                user_id, db_id, status=tenant_store.DB_STATUS_FAILED, error_msg=message[:500]
            )
        except tenant_store.TenantStoreError:
            logger.error("could not persist 'failed' status (MySQL unavailable)")
        self._remove_build_artifacts(user_id, db_id)

    def _remove_build_artifacts(self, user_id: int, db_id: int) -> None:
        """Remove a half-built ``data.sqlite`` (failed uploads keep the raw upload for retry)."""
        d = self._tenant_dir(user_id, db_id)
        for name in (DB_FILE_NAME, DB_FILE_NAME + ".tmp"):
            try:
                p = d / name
                if p.exists():
                    os.chmod(p, 0o644)
                    p.unlink()
            except OSError:
                pass

    def _remove_upload(self, user_id: int, db_id: int) -> None:
        """Remove the raw upload once the database is ``ready`` (no longer needed)."""
        for p in self._tenant_dir(user_id, db_id).glob(f"{UPLOAD_PREFIX}.*"):
            try:
                p.unlink()
            except OSError:
                pass

    def process(self, user_id: int, db_id: int) -> None:
        """Validate + convert + index one upload. Never raises; records the outcome in MySQL."""
        store = tenant_store.get_store()
        row = store.get_database(user_id, db_id)
        tenant_dir = self._tenant_dir(user_id, db_id)
        if row is None:
            # Deleted while queued: nothing to do, just make sure nothing is left behind.
            shutil.rmtree(tenant_dir, ignore_errors=True)
            return
        try:
            self._process(user_id, db_id, tenant_dir)
        except UploadRejected as e:
            self._fail(user_id, db_id, str(e))
        except tenant_store.TenantStoreError:
            raise  # cannot record anything; leave as processing for recover()
        except Exception as e:  # noqa: BLE001
            logger.error(f"upload {user_id}/{db_id}: unexpected {type(e).__name__}: {e}\n{traceback.format_exc()}")
            self._fail(user_id, db_id, "处理失败，请稍后重新上传")

    def _process(self, user_id: int, db_id: int, tenant_dir: Path) -> None:
        store = tenant_store.get_store()
        uploads = sorted(tenant_dir.glob(f"{UPLOAD_PREFIX}.*")) if tenant_dir.is_dir() else []
        if not uploads:
            raise UploadRejected("上传文件丢失，请重新上传")
        raw = uploads[0]
        ext = raw.suffix.lower()
        final = tenant_dir / DB_FILE_NAME
        tmp = tenant_dir / (DB_FILE_NAME + ".tmp")
        self._remove_build_artifacts(user_id, db_id)

        if ext == ".zip":
            csv_zip_to_sqlite(raw, tmp)
            tables = inspect_sqlite(tmp)
            os.chmod(tmp, 0o444)
            os.replace(tmp, final)
        elif ext == ".csv":
            row = store.get_database(user_id, db_id) or {}
            csv_file_to_sqlite(raw, tmp, str(row.get("name") or "data"))
            tables = inspect_sqlite(tmp)
            os.chmod(tmp, 0o444)
            os.replace(tmp, final)
        else:
            inspect_sqlite(raw)  # read-only check on the original bytes
            sqlite_upload_to_database(raw, final)
            tables = inspect_sqlite(final)

        config = self._provider.build_config(user_id, db_id, str(final))
        (self._indexer or indexer_mod.get_indexer()).build(config)

        size = final.stat().st_size
        store.update_database(
            user_id,
            db_id,
            status=tenant_store.DB_STATUS_READY,
            size_bytes=size,
            table_count=len(tables),
            error_msg=None,
        )
        self._remove_upload(user_id, db_id)
        logger.info(f"upload {user_id}/{db_id} ready: {len(tables)} tables, {size} bytes")
