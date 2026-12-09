# -*- coding: utf-8 -*-
"""前端页面的基础守卫。

背景：2026-12-06 一次改动把 static/index.html 内联脚本里的字符串写成了跨行，
JS 语法错误导致整段脚本不执行，所有按钮“点了没反应”，全站无法登录。
这里的用例保证同类问题在测试阶段就被拦住，而不是上线后才发现。
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent
PAGE = PROJECT / "static" / "index.html"

SCRIPT_RE = re.compile(r"<script(?:\s[^>]*)?>(.*?)</script>", re.S)


def _page() -> str:
    return PAGE.read_text(encoding="utf-8")


def _markup(html: str) -> str:
    """第一个 <script> 之前的静态 HTML。"""
    return html.split("<script", 1)[0]


def _scripts(html: str) -> str:
    return "\n;\n".join(m.group(1) for m in SCRIPT_RE.finditer(html))


def test_scripts_have_no_syntax_error():
    """内联脚本必须能通过 JS 引擎的语法检查（本机有 node 才执行）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("本机没有安装 node，无法做 JS 语法检查；请在 deploy/checklist.md 的步骤里手动执行")
    html = _page()
    for index, match in enumerate(SCRIPT_RE.finditer(html)):
        tmp = PROJECT / "static" / f".syntax_check_{index}.js"
        try:
            tmp.write_text(match.group(1), encoding="utf-8", newline="\n")
            result = subprocess.run([node, "--check", str(tmp)], capture_output=True, text=True, timeout=30)
        finally:
            tmp.unlink(missing_ok=True)
        assert result.returncode == 0, f"第 {index + 1} 段脚本有语法错误：\n{result.stderr[:800]}"


def test_every_referenced_element_exists():
    """脚本里 $id('x') 引用的元素，页面上必须真的有，否则点击不会有任何效果。"""
    html = _page()
    markup = _markup(html)
    script = _scripts(html)
    declared = set(re.findall(r'\bid="([^"]+)"', markup))
    referenced = set(re.findall(r"\$id\('([^']+)'\)", script))
    missing = sorted(referenced - declared)
    assert not missing, f"脚本引用了页面上不存在的元素 id：{missing}"


def test_every_static_button_is_wired():
    """页面上每个带 id 的按钮，脚本里都要有引用（绑定了点击或提交事件）。"""
    html = _page()
    markup = _markup(html)
    script = _scripts(html)
    button_ids = set(re.findall(r"<button[^>]*\bid=\"([^\"]+)\"", markup))
    assert button_ids, "没有在页面上找到任何按钮，检查逻辑可能失效"
    unwired = sorted(bid for bid in button_ids if f"'{bid}'" not in script)
    assert not unwired, f"以下按钮没有绑定任何事件，点了不会有反应：{unwired}"


def test_page_has_startup_guard():
    """页面必须保留启动自检：脚本没启动时要给用户明确提示。"""
    html = _page()
    assert 'id="fatal"' in _markup(html), "缺少错误提示横幅"
    assert "__appReady" in _scripts(html), "缺少启动标记"
