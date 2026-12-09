# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
# See http://www.apache.org/licenses/LICENSE-2.0 for details.

from typing import Any, Dict, List, Optional, Union

from dataengineer.schemas.node_models import Metric, TableSchema
from dataengineer.utils.constants import DBType

from .prompt_manager import get_prompt_manager


def gen_prompt(
    user_question: str,
    table_schemas: Union[List[TableSchema], str],
    sql_query: str,
    sql_execution_result: str,
    metrics: List[Metric] = None,
    dialect: str = DBType.SQLITE,
    external_knowledge: str = "",
    prompt_version: str = "",
    agent_config: Optional[Any] = None,
) -> List[Dict[str, str]]:
    """生成用于校验SQL查询输出结果的提示词。

    参数：
        user_question (字符串)：需要通过该SQL查询作答的用户问题
        table_schemas (字符串)：待执行SQL查询所对应的数据表结构
        sql_query (字符串)：待校验的SQL查询语句
        sql_execution_result (字符串)：该SQL查询的执行结果
        dialect (字符串，可选)：SQL查询的语法方言，默认为"sqlite"
        external_knowledge (字符串，可选)：执行该SQL查询时可参考的外部知识

    返回值：
        列表[字典[字符串, 字符串]]：用于校验SQL查询输出结果的提示词    """
    if metrics is None:
        metrics = []

    if external_knowledge:
        external_knowledge = f"### External Knowledge:\n{external_knowledge}"

    if not metrics:
        metrics_str = ""
    else:
        metrics_str = "\n".join([m.to_prompt() for m in metrics]).strip()
        if metrics_str:
            metrics_str = f"### Metrics:\n{metrics_str}"

    if len(sql_execution_result) > 500:
        sql_execution_result = sql_execution_result[:500] + " ... (truncated)"

    if isinstance(table_schemas, str):
        table_schemas_str = table_schemas
    else:
        table_schemas_str = "\n".join([schema.to_prompt(dialect) for schema in table_schemas])

    # Render template
    content = get_prompt_manager(agent_config=agent_config).render_template(
        "output_checking",
        dialect=dialect,
        user_question=user_question,
        table_schemas=table_schemas_str,
        external_knowledge=external_knowledge,
        metrics=metrics_str,
        sql_query=sql_query,
        sql_execution_result=sql_execution_result,
        version=prompt_version,
    )

    return [
        {
            "role": "user",
            "content": content,
        }
    ]
