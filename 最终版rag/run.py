"""统一启动入口。

    python run.py            # 从任意目录都可以
    python -m 最终版rag.run   # 等价写法

为什么需要这个文件：包名是中文 `最终版rag`，而 `main.py` 用的是相对导入
(`from .api import create_app`)，没法直接 `python main.py` 跑；`uvicorn main:app`
也不行，因为 `main.py` 里根本没有 `app` 这个对象。这里用 importlib 按字符串导入，
把包名里的中文限制圈在这一个文件里。
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent  # .../最终版rag
ROOT_DIR = PKG_DIR.parent                  # 存放包的父目录
PKG_NAME = PKG_DIR.name                    # "最终版rag"

# 让 `import <PKG_NAME>.api` 能被解析到（sys.path[0] 是脚本所在目录，不是父目录）
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def create_app():
    """给 uvicorn / gunicorn 用的工厂函数（`--factory`）。"""
    api = importlib.import_module(f"{PKG_NAME}.api")
    return api.create_app()


def main() -> None:
    import uvicorn

    cfg = importlib.import_module(f"{PKG_NAME}.config").RAGConfig()
    app = create_app()

    print(
        f"\n  RAG 服务已启动:  http://{cfg.app_host}:{cfg.app_port}/\n"
        f"  向量库后端: {cfg.vectorstore_type}"
        f"   |   鉴权模式: {cfg.auth_mode}"
        f"   |   精排: {'开' if cfg.rerank_enabled else '关'}\n",
        flush=True,
    )
    uvicorn.run(app, host=cfg.app_host, port=cfg.app_port, log_level="info")


if __name__ == "__main__":
    main()
