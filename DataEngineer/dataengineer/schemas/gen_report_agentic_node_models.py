# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
# See http://www.apache.org/licenses/LICENSE-2.0 for details.

"""
# GenReport智能节点模型
该模块定义了GenReportAgenticNode的输入与输出模型，
为搭载语义工具和数据库工具的报表生成节点提供通用基础模板。"""

from typing import Any, Dict, Optional

from pydantic import Field

from dataengineer.schemas.base import BaseInput, BaseResult


class GenReportNodeInput(BaseInput):
    """
    Input model for GenReportAgenticNode.

    Provides common fields for report generation nodes. Subclasses can extend
    this with additional fields specific to their report type.
    """

    user_message: str = Field(..., description="User's analysis question (required)")

    # Database context
    catalog: Optional[str] = Field(None, description="Database catalog")
    database: Optional[str] = Field(None, description="Database name")
    db_schema: Optional[str] = Field(None, description="Database schema")

    # Prompt configuration
    prompt_version: Optional[str] = Field(None, description="Prompt template version")


class GenReportNodeResult(BaseResult):
    """
    Result model for GenReportAgenticNode.

    Contains the response text, optional structured report result, and execution metadata.
    """

    response: str = Field(default="", description="Natural language response/summary")
    report_result: Optional[Dict[str, Any]] = Field(
        None,
        description="Structured report result data (specific to report type)",
    )
    tokens_used: int = Field(default=0, description="Total tokens used in the analysis")
