# Text-to-SQL（基于 Datus 二次开发）线上镜像
#
# 两阶段构建：第一阶段只装依赖（requirements.txt 不变时命中缓存），第二阶段放代码。
# 构建：docker compose build（网络与 pip 源见 docker-compose.yml）。
# 说明：
#   - 必须用 Python 3.12：pandas 2.1.4 / pyarrow<19 没有 3.13 的 wheel，换版本会退化成源码编译。
#   - 不装任何 apt 包，避免依赖 Debian 源；运行时只依赖 pip 装好的 wheel。
#   - conf/agent.yml 不进镜像（含密钥），由 docker-compose 以只读方式挂载。

FROM python:3.12-slim AS builder

ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build
COPY requirements.txt constraints.txt ./
# setuptools>=80.9 是 pyproject 声明的构建要求，一并装好，后面离线安装本包时不再联网
# constraints.txt 把每个包锁到本机验证通过的那个版本：requirements.txt 多数是版本区间，不锁的话
# 每次构建都会解析出"当天的最新版"，和开发验证用的不一致
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --index-url "$PIP_INDEX_URL" --timeout 30 --retries 2 --upgrade pip \
    && /opt/venv/bin/pip install --index-url "$PIP_INDEX_URL" --timeout 30 --retries 2 \
        "setuptools>=80.9.0" wheel \
    && /opt/venv/bin/pip install --index-url "$PIP_INDEX_URL" --timeout 30 --retries 2 \
        -c constraints.txt -r requirements.txt


FROM python:3.12-slim AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/data/hf \
    HF_HUB_OFFLINE=1

RUN useradd --create-home --uid 10001 appuser

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --chown=appuser:appuser . .

# 把项目本身装进 venv：入口脚本 dataengineer、包内资源按 pyproject 的声明就位
RUN /opt/venv/bin/pip install --no-deps --no-build-isolation --no-index . \
    && rm -rf /app/build /app/*.egg-info \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data

USER appuser
EXPOSE 8080

# 网页模式：容器内监听 8080；--chatbot-dist 让前端资源走本地目录而不是 CDN
CMD ["dataengineer", "--web", "--config", "/app/conf/agent.yml", "--datasource", "biz_ecommerce", "--host", "0.0.0.0", "--port", "8080", "--chatbot-dist", "/app/web_assets"]
