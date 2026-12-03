from __future__ import annotations

import json
import logging
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import RAGConfig
from .models import IngestTask, LoginRequest, LoginResponse, QueryRequest, RegisterRequest, SearchRequest
from .rag_system import EnterpriseRAG
from .utils import fail, new_request_id, ok


def _parse_api_keys(api_keys: str) -> set[str]:  # 解析逗号分隔的API Key字符串为集合
    return {x.strip() for x in (api_keys or "").split(",") if x.strip()}


def _parse_user_accounts(raw: str) -> Dict[str, Dict[str, str]]:  # 从JSON字符串解析用户账号列表
    try:
        data = json.loads(raw or "{}")
        if isinstance(data, dict):
            out: Dict[str, Dict[str, str]] = {}
            for k, v in data.items():
                if isinstance(v, dict):
                    username = str(v.get("username") or k)
                    password = str(v.get("password") or "")
                    department = str(v.get("department") or "public")
                    out[str(k)] = {"username": username, "password": password, "department": department}
            return out
    except Exception:
        pass
    return {}


def create_app() -> FastAPI:  # FastAPI工厂函数: 鉴权、异步Ingest、路由注册
    logger = logging.getLogger(__name__)
    cfg = RAGConfig()
    print(
        f"RAG config loaded: vectorstore={cfg.vectorstore_type} milvus_host={cfg.milvus_host} milvus_port={cfg.milvus_port} chroma_path={cfg.chroma_path} upload_dir={cfg.upload_dir} metadata_db_path={cfg.metadata_db_path}",
        flush=True,
    )
    rag = EnterpriseRAG(cfg)

    app = FastAPI(title="RAG Project", version="1.2.0")

    static_dir = Path(__file__).parent / "web"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # 线程池: max_workers=2, Ingest是IO密集型(API请求), 2个并发足够
    executor = ThreadPoolExecutor(max_workers=2)
    task_lock = Lock()
    ingest_tasks: Dict[str, IngestTask] = {}

    token_store: Dict[str, Dict[str, str]] = {}
    user_store_path = Path(cfg.metadata_db_path) / "users.json"
    user_store_path.parent.mkdir(parents=True, exist_ok=True)
    user_store_lock = Lock()

    def _load_users() -> Dict[str, Dict[str, str]]:  # 从本地JSON文件加载用户账号
        if not user_store_path.exists():
            return {}
        try:
            data = json.loads(user_store_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                out: Dict[str, Dict[str, str]] = {}
                for k, v in data.items():
                    if isinstance(v, dict):
                        username = str(v.get("username") or k).strip()
                        password = str(v.get("password") or "")
                        department = str(v.get("department") or "public").strip() or "public"
                        created_at = str(v.get("created_at") or datetime.now().isoformat())
                        out[username] = {"username": username, "password": password, "department": department, "created_at": created_at}
                return out
        except Exception:
            return {}
        return {}

    def _save_users(users: Dict[str, Dict[str, str]]) -> None:  # 持久化用户账号到本地JSON文件
        user_store_path.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")

    # 账号优先级：users.json（含运行时注册的账号） > .env 的 USER_ACCOUNTS_RAW。
    # 注意：一旦 users.json 存在，改 .env 里的密码就不再生效 —— 启动日志会把来源打出来，
    # 免得出现"改了配置却没反应"这种查半天的情况。
    user_accounts = _load_users()
    user_source = "users.json" if user_accounts else ""
    if not user_accounts:
        user_accounts = _parse_user_accounts(cfg.user_accounts_raw)
        if user_accounts:
            user_source = ".env USER_ACCOUNTS_RAW"
            with user_store_lock:
                _save_users(user_accounts)

    # 开箱自检：配置错了要让它在启动时就喊出来，而不是等用户点登录才发现。
    if cfg.auth_mode == "login" and not user_accounts:
        print(
            "!! 警告：AUTH_MODE=login，但一个账号都没加载到。\n"
            "   检查 .env 里的 USER_ACCOUNTS_RAW（或旧名 USER_ACCOUNTS）是否是合法 JSON。\n"
            "   在此之前 /login 必然失败，只能先走 /register 注册 public 账号。",
            flush=True,
        )
    if cfg.auth_mode == "api_key" and not _parse_api_keys(cfg.api_keys):
        print(
            "!! 警告：AUTH_MODE=api_key，但 API_KEYS 为空 —— 所有请求都会返回 401。",
            flush=True,
        )
    print(
        f"账号: {len(user_accounts)} 个 ({', '.join(sorted(user_accounts)) or '无'})"
        f"  来源: {user_source or '无'}   "
        f"自助注册可选部门: {', '.join(sorted(cfg.allowed_register_departments()))}",
        flush=True,
    )

    def _issue_token(username: str, department: str) -> str:  # 生成密码学安全的Bearer token
        token = secrets.token_urlsafe(32)
        token_store[token] = {"username": username, "department": department}
        return token

    def _get_current_user(authorization: Optional[str] = Header(None), x_api_key: Optional[str] = Header(None)) -> Dict[str, str]:  # FastAPI鉴权依赖: 从Bearer token或X-API-Key提取用户
        token = ""
        if authorization and authorization.startswith("Bearer "):
            token = authorization.split(" ", 1)[1].strip()
        if not token and x_api_key:
            token = x_api_key.strip()
        if not token or token not in token_store:
            raise HTTPException(status_code=401, detail="未登录或登录已过期")
        return token_store[token]

    @app.get("/register/options")
    def register_options() -> Dict[str, Any]:  # 自助注册可选的部门（前端据此渲染下拉）
        return ok(
            {"departments": sorted(cfg.allowed_register_departments())},
            request_id=new_request_id(),
        )

    @app.post("/register")
    def register(req: RegisterRequest) -> Dict[str, Any]:  # 用户注册接口
        rid = new_request_id()
        username = req.username.strip()
        password = req.password.strip()
        department = (req.department.strip() or "public").lower()
        if not username or not password:
            return fail("REGISTER_INVALID", "用户名和密码不能为空", request_id=rid)

        # 自助注册是匿名接口，部门绝不能让调用方自己挑 ——
        # 否则任何人都能注册成 finance，直接绕开整条按部门隔离的鉴权。
        allowed = cfg.allowed_register_departments()
        if department not in allowed:
            return fail(
                "REGISTER_DEPARTMENT_FORBIDDEN",
                f"自助注册仅允许部门：{', '.join(sorted(allowed))}；"
                f"其他部门账号请由管理员在 USER_ACCOUNTS / users.json 中预置",
                request_id=rid,
            )
        with user_store_lock:
            users = _load_users()
            if username in users:
                return fail("REGISTER_EXISTS", "用户名已存在", request_id=rid)
            users[username] = {
                "username": username,
                "password": password,
                "department": department,
                "created_at": datetime.now().isoformat(),
            }
            _save_users(users)
        return ok({"username": username, "department": department}, request_id=rid)

    @app.post("/login")
    def login(req: LoginRequest) -> Dict[str, Any]:  # 用户登录接口, 返回Bearer token
        rid = new_request_id()
        with user_store_lock:
            users = _load_users()
        account = users.get(req.username.strip())
        if not account or account.get("password") != req.password:
            return fail("LOGIN_FAILED", "用户名或密码错误", request_id=rid)
        token = _issue_token(account["username"], account["department"])
        return ok(LoginResponse(token=token, username=account["username"], department=account["department"]).model_dump(), request_id=rid)

    @app.get("/")
    def index() -> Any:  # 首页, 返回前端页面或服务信息
        html = static_dir / "index.html"
        if html.exists():
            return FileResponse(str(html))
        return ok({"service": "rag", "message": "frontend not found"}, request_id=new_request_id())

    @app.get("/health")
    def health() -> Dict[str, Any]:  # 健康检查接口
        return ok(
            {
                "status": "running",
                "time": datetime.now().isoformat(),
                "vectorstore": cfg.vectorstore_type,
                "auth_mode": cfg.auth_mode,
            },
            request_id=new_request_id(),
        )

    @app.get("/me")
    def me(user: Dict[str, str] = Depends(_get_current_user)) -> Dict[str, Any]:  # 获取当前登录用户信息
        return ok({"user": user}, request_id=new_request_id())

    @app.post("/ingest")
    async def ingest(  # 文档入库接口, 异步解析PDF/DOCX/TXT并写入向量库
        files: List[UploadFile] = File(...),
        custom_metadata: str = Form("{}"),
        user: Dict[str, str] = Depends(_get_current_user),
    ) -> Dict[str, Any]:
        rid = new_request_id()

        if len(files) > cfg.max_upload_files:
            return fail("INGEST_TOO_MANY_FILES", f"单次最多上传 {cfg.max_upload_files} 个文件", request_id=rid)

        try:
            meta_obj = json.loads(custom_metadata or "{}")
            if not isinstance(meta_obj, dict):
                return fail("INGEST_INVALID_METADATA", "custom_metadata 必须是 JSON 对象", request_id=rid)
        except Exception:
            return fail("INGEST_INVALID_METADATA", "custom_metadata 不是合法 JSON", request_id=rid)

        upload_dir = Path(cfg.upload_dir)
        upload_dir.mkdir(parents=True, exist_ok=True)

        saved_paths: List[Path] = []
        for f in files:
            ext = Path(f.filename or "").suffix.lower()
            if ext not in {".pdf", ".docx", ".txt"}:
                return fail("INGEST_UNSUPPORTED_FILE", f"不支持文件: {f.filename}", request_id=rid)

            content = await f.read()
            if len(content) > cfg.max_upload_file_mb * 1024 * 1024:
                return fail(
                    "INGEST_FILE_TOO_LARGE",
                    f"文件过大: {f.filename}，超过 {cfg.max_upload_file_mb}MB",
                    request_id=rid,
                )

            target = upload_dir / f"{rid}_{Path(f.filename).name}"
            target.write_bytes(content)
            saved_paths.append(target)

        task = IngestTask(status="pending", progress=0, detail="任务已创建")
        with task_lock:
            ingest_tasks[task.task_id] = task

        def worker() -> None:  # 后台线程执行入库任务, 更新进度状态
            with task_lock:
                t = ingest_tasks[task.task_id]
                t.status = "running"
                t.progress = 10
                t.detail = "开始解析文档"
                t.updated_at = datetime.now()
            try:
                out = rag.ingest_files(saved_paths, department=user["department"], user=user["username"], custom_metadata=meta_obj)
                with task_lock:
                    t = ingest_tasks[task.task_id]
                    t.status = "completed"
                    t.progress = 100
                    t.detail = "入库完成"
                    t.result = out
                    t.updated_at = datetime.now()
            except Exception as e:
                import traceback
                traceback.print_exc()
                with task_lock:
                    t = ingest_tasks[task.task_id]
                    t.status = "failed"
                    t.progress = 100
                    t.detail = f"入库失败: {e}"
                    t.result = {"error": str(e)}
                    t.updated_at = datetime.now()

        executor.submit(worker)
        return ok({"task_id": task.task_id, "status": task.status}, request_id=rid)

    @app.get("/ingest/status/{task_id}")
    def ingest_status(task_id: str, _: Dict[str, str] = Depends(_get_current_user)) -> Dict[str, Any]:  # 查询入库任务进度
        rid = new_request_id()
        with task_lock:
            task = ingest_tasks.get(task_id)
        if not task:
            return fail("INGEST_TASK_NOT_FOUND", f"任务不存在: {task_id}", request_id=rid)
        return ok({"task": task.model_dump(mode="json")}, request_id=rid)

    @app.post("/search")
    def search(req: SearchRequest, user: Dict[str, str] = Depends(_get_current_user)) -> Dict[str, Any]:  # 向量检索接口, 返回相似文档片段
        rid = new_request_id()
        try:
            docs, scores = rag.search(req.query, department=user["department"], k=req.k, expr=req.expr)
            return ok(
                {
                    "query": req.query,
                    "department": user["department"],
                    "results": [
                        {
                            "ref": i + 1,
                            "content": d.page_content,
                            "metadata": d.metadata,
                            "score": float(s),
                        }
                        for i, (d, s) in enumerate(zip(docs, scores))
                    ],
                },
                request_id=rid,
            )
        except Exception as e:
            return fail("SEARCH_ERROR", str(e), request_id=rid)

    @app.post("/query")
    def query(req: QueryRequest, user: Dict[str, str] = Depends(_get_current_user)) -> Dict[str, Any]:  # 完整RAG问答链路: 改写→检索→LLM回答→保存历史
        rid = new_request_id()
        try:
            history = rag.load_history(user["username"], user["department"], req.session_id)
            rewritten = rag.rewrite_query(req.question, chat_history=history)
            docs, scores = rag.search(rewritten, department=user["department"], k=cfg.top_k, expr=req.expr)
            answer = rag.answer(req.question, docs, chat_history=history)

            history.append({"role": "user", "content": req.question})
            history.append({"role": "assistant", "content": answer})
            rag.save_history(user["username"], user["department"], req.session_id, history)

            return ok(
                {
                    "intent": rag.detect_intent(req.question),
                    "rewritten_query": rewritten,
                    "question": req.question,
                    "answer": answer,
                    "session_id": req.session_id,
                    "department": user["department"],
                    "sources": [
                        {
                            "ref": i + 1,
                            "score": float(s),
                            "document_id": d.metadata.get("document_id"),
                            "source_file": d.metadata.get("source_file"),
                            "page_index": d.metadata.get("page_index"),
                            "snippet": d.page_content[:220],
                        }
                        for i, (d, s) in enumerate(zip(docs, scores))
                    ],
                },
                request_id=rid,
            )
        except Exception as e:
            return fail("QUERY_ERROR", str(e), request_id=rid)

    return app
