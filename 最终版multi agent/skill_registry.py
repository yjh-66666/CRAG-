# -*- coding: utf-8 -*-
"""Skill 注册表 —— 渐进式披露的第一层。

设计要点（对应"工具规模化"的核心矛盾）:
  1. 启动时只加载 frontmatter 的 name + description + triggers（几十 token / 个），
     正文（怎么用、输出契约、失败处理）**不进上下文**，只有被选中才 load_body() 读取。
  2. 选路由规则/描述匹配完成，不需要把 N 个工具的 schema 全塞给模型。
  3. Skill 里写死的 launch 命令是**白名单**：模型只能选 Skill，不能拼命令。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import yaml

DEFAULT_SKILL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")


@dataclass
class Skill:
    name: str
    description: str
    meta: Dict[str, Any] = field(default_factory=dict)
    body: str = ""
    path: str = ""

    @property
    def triggers(self) -> List[str]:
        return list(self.meta.get("triggers") or [])

    @property
    def mcp(self) -> str:
        return str(self.meta.get("mcp") or "")

    @property
    def mode(self) -> str:
        # in_process = 进程内 HTTP 调用, 不需要常驻进程
        return str(self.meta.get("mode") or "http")

    @property
    def port(self) -> int:
        return int(self.meta.get("port") or 0)

    @property
    def health_url(self) -> str:
        return str(self.meta.get("health") or "")

    @property
    def idle_ttl(self) -> float:
        return float(self.meta.get("idle_ttl") or 0)

    def summary(self) -> Dict[str, str]:
        """只给模型/路由看的最小信息, 不含正文。"""
        return {"name": self.name, "description": self.description}


def _split_frontmatter(text: str) -> tuple[Dict[str, Any], str]:
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    meta = yaml.safe_load(parts[1]) or {}
    return dict(meta), parts[2].lstrip("\n")


def load_skills(skill_dir: Optional[str] = None) -> Dict[str, Skill]:
    root = skill_dir or DEFAULT_SKILL_DIR
    out: Dict[str, Skill] = {}
    if not os.path.isdir(root):
        return out
    for fname in sorted(os.listdir(root)):
        if not fname.endswith(".md"):
            continue
        path = os.path.join(root, fname)
        try:
            with open(path, encoding="utf-8") as fh:
                meta, body = _split_frontmatter(fh.read())
        except Exception:
            continue
        name = str(meta.get("name") or os.path.splitext(fname)[0])
        out[name] = Skill(
            name=name,
            description=str(meta.get("description") or ""),
            meta=meta,
            body=body,
            path=path,
        )
    return out


class SkillRegistry:
    """只常驻元数据；正文按需读盘。"""

    def __init__(self, skill_dir: Optional[str] = None) -> None:
        self.skill_dir = skill_dir or DEFAULT_SKILL_DIR
        self._skills = load_skills(self.skill_dir)

    def names(self) -> List[str]:
        return list(self._skills)

    def get(self, name: str) -> Optional[Skill]:
        return self._skills.get(name)

    def catalog(self) -> List[Dict[str, str]]:
        """给模型看的目录：只有名字和一句话描述。"""
        return [s.summary() for s in self._skills.values()]

    def load_body(self, name: str) -> str:
        """命中后二次读盘 —— 这才是"细节按需加载"。"""
        skill = self._skills.get(name)
        if not skill:
            return ""
        try:
            with open(skill.path, encoding="utf-8") as fh:
                _, body = _split_frontmatter(fh.read())
            skill.body = body
            return body
        except Exception:
            return skill.body

    def select(self, text: str) -> Optional[Skill]:
        """规则路由: 按 triggers 命中数排序, 都不中返回 None。

        生产上这里可以换成 embedding 或小模型分类；但先把"选得快、选得准"
        的基线用规则跑出来，才好判断模型路由到底带来多少增量。
        """
        if not text:
            return None
        best: Optional[Skill] = None
        best_score = 0
        for skill in self._skills.values():
            score = sum(1 for w in skill.triggers if w and w in text)
            if score > best_score:
                best, best_score = skill, score
        return best
