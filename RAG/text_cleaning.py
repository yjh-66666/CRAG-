from __future__ import annotations

import re
from typing import List


def normalize_whitespace(text: str) -> str:
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ═══════════════════════════════════════════════════════
# remove_header_footer_noise() — PDF页眉页脚去噪
# 过滤: 页码("第X页"/"Page X")、密级标记("机密"/"保密"/"仅供内部")
# 面试点: 这些噪音会污染向量检索, 降低召回率
# ═══════════════════════════════════════════════════════
def remove_header_footer_noise(lines: List[str]) -> List[str]:
    out: List[str] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if re.match(r"^第?\s*\d+\s*页(\s*/\s*共?\s*\d+\s*页)?$", s):
            continue
        if re.match(r"^page\s*\d+(\s*/\s*\d+)?$", s, re.IGNORECASE):
            continue
        if re.match(r"^(机密|保密|仅供内部|内部资料)", s):
            continue
        out.append(s)
    return out


# ═══════════════════════════════════════════════════════
# clean_pdf_text() — PDF文本清洗主函数
# 1. 去页眉页脚/页码/密级 → 2. 英文连字符修复("de-\nvelop"→"develop")
# → 3. 空白符归一化
# ═══════════════════════════════════════════════════════
def clean_pdf_text(text: str) -> str:
    lines = remove_header_footer_noise(text.splitlines())
    merged = "\n".join(lines)
    merged = re.sub(r"([A-Za-z])-\n([A-Za-z])", r"\1\2", merged)
    return normalize_whitespace(merged)


def clean_docx_text(text: str) -> str:
    return normalize_whitespace(text)


def clean_txt_text(text: str) -> str:
    return normalize_whitespace(text)


# ═══════════════════════════════════════════════════════
# tokenize_zh_en() — 中英文混合分词 (供BM25使用)
# 中文逐字切分 + 英文词级切分, 简单但有效
# 面试点: 不用jieba因为中文逐字已经足够BM25匹配,
# 减少依赖同时避免分词误差
# ═══════════════════════════════════════════════════════
def tokenize_zh_en(text: str) -> List[str]:
    zh_chars = re.findall(r"[\u4e00-\u9fff]", text)
    en_words = re.findall(r"[A-Za-z0-9_]+", text.lower())
    return zh_chars + en_words


# ═══════════════════════════════════════════════════════
# has_heading() — 标题检测 (影响切块策略)
# 匹配: Markdown #标题 / 数字列表(1. 1.1) / 中文序号(一、/ (一))
# 面试点: 检测到标题的chunk在检索时可获得额外权重考虑
# ═══════════════════════════════════════════════════════
def has_heading(text: str) -> bool:
    heading_patterns = [
        r"^#{1,6}\s+.+$",
        r"^\d+(\.\d+)*\s+.+$",
        r"^[一二三四五六七八九十]+、.+$",
        r"^\(?[一二三四五六七八九十]+\)\s*.+$",
        r"^第[一二三四五六七八九十百]+[章节条].+$",
    ]
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    for ln in lines[:120]:
        for p in heading_patterns:
            if re.match(p, ln):
                return True
    return False
