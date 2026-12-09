# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
# See http://www.apache.org/licenses/LICENSE-2.0 for details.

"""
探索智能节点的模式模型。

本模块定义了探索智能节点的输入与输出模型，为只读的数据探查交互提供结构化校验，
这类交互会在生成SQL之前收集上下文信息（模式、数据样本、指标、知识库）。"""

from typing import List, Optional

from pydantic import Field

from dataengineer.schemas.base import BaseInput, BaseResult


class ExploreNodeInput(BaseInput):
    """
    Input model for ExploreAgenticNode interactions.
    """

    user_message: str = Field(..., description="Exploration task description")
    database: Optional[str] = Field(default=None, description="Database name for context")
    scoped_tables: Optional[List[str]] = Field(
        default=None,
        description="Optional per-run table allowlist for database tools (e.g. ['raw.user'])",
    )


class ExploreNodeResult(BaseResult):
    """
    Result model for ExploreAgenticNode interactions.
    """

    response: str = Field(default="", description="Exploration result summary (plain text)")
    tokens_used: int = Field(default=0, description="Total tokens used in this interaction")
