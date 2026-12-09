# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
# See http://www.apache.org/licenses/LICENSE-2.0 for details.

"""
反馈智能节点的输入与输出模型。

本模块定义反馈工作流所使用的数据模型，该工作流会分析对话历史，
并通过子智能体归档知识、SQL模式、指标以及技能。"""

from typing import Optional

from pydantic import Field

from dataengineer.schemas.base import BaseInput, BaseResult


class FeedbackNodeInput(BaseInput):
    """Input model for feedback node."""

    user_message: str = Field(..., description="Feedback instruction (e.g., 'analyze and archive')")
    source_session_id: Optional[str] = Field(default=None, description="Session to copy and analyze")
    database: Optional[str] = Field(default=None, description="Database name for context")


class FeedbackNodeResult(BaseResult):
    """Result model for feedback node."""

    response: str = Field(..., description="AI assistant's feedback summary response")
    items_saved: int = Field(default=0, description="Number of items saved to knowledge base")
    storage_summary: Optional[dict[str, int]] = Field(
        default=None, description="Summary of what was archived by category {knowledge: N, sql_pattern: N, ...}"
    )
    tokens_used: int = Field(default=0, description="Total tokens used in generation")
