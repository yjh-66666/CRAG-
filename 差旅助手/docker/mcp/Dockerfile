# 12306 MCP：第三方开源项目（MIT），固定版本，不使用 latest
FROM python:3.12-slim

ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1

RUN useradd --create-home --uid 10002 mcpuser \
    && pip install --index-url "$PIP_INDEX_URL" --timeout 30 --retries 2 "mcp-server-12306==0.5.0.post20261201"

USER mcpuser
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status == 200 else 1)"

CMD ["mcp-12306"]
