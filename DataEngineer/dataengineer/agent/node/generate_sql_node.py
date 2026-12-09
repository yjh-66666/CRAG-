
import json
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
from agents import Tool

from dataengineer.agent.node import Node
from dataengineer.agent.workflow import Workflow
from dataengineer.configuration.agent_config import AgentConfig
from dataengineer.models.base import LLMBaseModel
from dataengineer.prompts.gen_sql import get_sql_prompt
from dataengineer.schemas.action_history import ActionHistory, ActionHistoryManager, ActionRole, ActionStatus
from dataengineer.schemas.node_models import GenerateSQLInput, GenerateSQLResult, SQLContext, SqlTask, TableSchema, TableValue
from dataengineer.storage.schema_metadata import SchemaWithValueRAG
from dataengineer.utils.column_sampler import collect_column_values
from dataengineer.utils.loggings import get_logger
from dataengineer.utils.time_utils import get_default_current_date

logger = get_logger(__name__)


class GenerateSQLNode(Node):
    def __init__(
        self,
        node_id: str,
        description: str,
        node_type: str,
        input_data: GenerateSQLInput = None,
        agent_config: Optional[AgentConfig] = None,
        tools: Optional[List[Tool]] = None,
    ):
        super().__init__(node_id, description, node_type, input_data, agent_config, tools)
        self._metadata_rag: SchemaWithValueRAG | None = None

    @property
    def metadata_rag(self) -> SchemaWithValueRAG:
        if not self._metadata_rag:
            self._metadata_rag = SchemaWithValueRAG(self.agent_config)
        return self._metadata_rag

    def execute(self):
        self.result = self._execute_generate_sql()

    async def execute_stream(
        self, action_history_manager: Optional[ActionHistoryManager] = None
    ) -> AsyncGenerator[ActionHistory, None]:
        """执行支持流式输出的SQL生成操作。"""
        async for action in self._generate_sql_stream(action_history_manager):
            yield action

    def setup_input(self, workflow: Workflow) -> Dict:
        if workflow.context.document_result:
            database_docs = "\n Reference documents:\n"
            for _, docs in workflow.context.document_result.docs.items():
                database_docs += "\n".join(docs) + "\n"
        else:
            database_docs = ""
        # 与当前节点无关
        next_input = GenerateSQLInput(
            database_type=workflow.task.database_type,
            sql_task=workflow.task,
            table_schemas=workflow.context.table_schemas,
            data_details=workflow.context.table_values,
            metrics=workflow.context.metrics,
            contexts=workflow.context.sql_contexts,
            external_knowledge=workflow.task.external_knowledge,
            database_docs=database_docs,
            column_values=self._sample_column_values(workflow),
        )
        self.input = next_input
        return {"success": True, "message": "Schema appears valid", "suggestions": [next_input]}

    def _sample_column_values(self, workflow: Workflow) -> Dict[str, Dict[str, List[str]]]:
        """Sample the categorical column values of the tables this round will use.

        Placed here rather than in schema_linking_node because only SCHEMA_LINKING
        re-runs that node: DOC_SEARCH and SIMPLE_REGENERATE insert node sequences
        that go straight to generate_sql, and those rounds need the values just as
        much as the first one does. This is the single point every generation path
        passes through.

        Sampling failures are swallowed - a round without sampled values is still a
        valid round, just a less informed one.
        """
        try:
            schemas = workflow.context.table_schemas
            if not schemas:
                return {}
            connector = self._sql_connector(workflow.task.database_name)
            cache_prefix = f"{self.agent_config.current_datasource}/{workflow.task.database_name}"
            return collect_column_values(
                connector,
                schemas,
                cache_prefix=cache_prefix,
                dialect=workflow.task.database_type,
            )
        except Exception as e:
            logger.warning(f"Column value sampling unavailable, continuing without it: {e}")
            return {}

    def update_context(self, workflow: Workflow) -> Dict:
        """更新SQL生成结果至工作流上下文."""
        result = self.result
        try:
            # 创建新的SQL上下文记录并添加至上下文
            new_record = SQLContext(sql_query=result.sql_query, explanation=result.explanation or "")
            workflow.context.sql_contexts.append(new_record)

            # 获取并更新架构信息
            table_schemas, table_values = self._get_schema_and_values(workflow.task, result.tables)
            if len(table_schemas) == len(result.tables) and len(table_values) == len(result.tables):
                workflow.context.table_schemas = table_schemas
                workflow.context.table_values = table_values
                return {"success": True, "message": "Updated SQL generation context"}
            else:
                error_msg = f"获取表的架构与数值失败{result.tables} {workflow.task.database_name}"
                logger.warning(f"{error_msg}, table_schemas: {table_schemas}, table_values: {table_values}")
                return {"success": True, "message": error_msg}
        except Exception as e:
            logger.error(f"更新SQL生成上下文失败: {str(e)}")
            return {"success": False, "message": f"SQL生成上下文更新失败: {str(e)}"}

    def _execute_generate_sql(self) -> GenerateSQLResult:
        """执行SQL生成动作以创建SQL查询语句。

    将来自上游节点的输入数据整合为适用于SQL生成的结构化格式。
    输入数据包含：
    - table_schemas：来自模式链接的数据库表结构信息
    - data_details：额外的数据上下文
    - metrics：相关指标信息
    - database：数据库类型信息

返回值：
    包含生成好的SQL查询语句的GenerateSQLResult对象       """
        if not self.model:
            return GenerateSQLResult(
                success=False,
                error="未提供SQL生成模型",
                sql_query="",
                tables=[],
                explanation=None,
            )

        try:
            logger.debug(f"Generate SQL input: {type(self.input)} {self.input}")
            return generate_sql(self.model, self.input, agent_config=self.agent_config)
        except Exception as e:
            logger.error(f"SQL生成执行错误: {str(e)}")
            return GenerateSQLResult(success=False, error=str(e), sql_query="", tables=[], explanation=None)

    def _get_schema_and_values(
        self, sql_task: SqlTask, table_names: List[str]
    ) -> Tuple[List[TableSchema], List[TableValue]]:
        """使用数据血缘工具获取表结构与数据值。"""
        try:
            # Get the schema lineage tool instance
            sql_connector = self._sql_connector(self.input.sql_task.database_name)
            catalog_name = sql_task.catalog_name or sql_connector.catalog_name
            database_name = sql_task.database_name or sql_connector.database_name
            schema_name = sql_task.schema_name or sql_connector.schema_name

            # Use the tool to get schemas and values
            logger.debug(f"Getting schemas and values for tables {table_names} from {database_name}")
            return self.metadata_rag.search_tables(
                tables=table_names,
                catalog_name=catalog_name,
                database_name=database_name,
                schema_name=schema_name,
                dialect=sql_task.database_type,
            )
        except Exception as e:
            logger.warning(f"Failed to get schemas and values for tables {table_names}: {e}")
            return [], []  # Return empty lists if lookup fails

    async def _generate_sql_stream(
        self, action_history_manager: Optional[ActionHistoryManager] = None
    ) -> AsyncGenerator[ActionHistory, None]:
        """Generate SQL with streaming support and action history tracking."""
        if not self.model:
            logger.error("该模型不可用于生成结构化查询语言（SQL）")
            return

        try:
            # SQL generation preparation action
            prep_action = ActionHistory(
                action_id="sql_generation_prep",
                role=ActionRole.WORKFLOW,
                messages="Preparing SQL generation with schema and context information",
                action_type="sql_preparation",
                input={
                    "database_type": self.input.database_type if hasattr(self.input, "database_type") else "",
                    "table_count": (
                        len(self.input.table_schemas)
                        if hasattr(self.input, "table_schemas") and self.input.table_schemas
                        else 0
                    ),
                    "has_metrics": bool(hasattr(self.input, "metrics") and self.input.metrics),
                    "has_external_knowledge": bool(
                        hasattr(self.input, "external_knowledge") and self.input.external_knowledge
                    ),
                },
                status=ActionStatus.PROCESSING,
            )
            yield prep_action

            # Update preparation status
            try:
                prep_action.status = ActionStatus.SUCCESS
                prep_action.output = {
                    "preparation_complete": True,
                    "input_validated": True,
                }
            except Exception as e:
                prep_action.status = ActionStatus.FAILED
                prep_action.output = {"error": str(e)}
                logger.warning(f"SQL preparation failed: {e}")

            # SQL generation action
            generation_action = ActionHistory(
                action_id="sql_generation",
                role=ActionRole.WORKFLOW,
                messages="基于模式和需求生成SQL查询",
                action_type="sql_generation",
                input={
                    "task_description": (
                        getattr(self.input.sql_task, "task", "") if hasattr(self.input, "sql_task") else ""
                    ),
                    "database_type": self.input.database_type if hasattr(self.input, "database_type") else "",
                },
                status=ActionStatus.PROCESSING,
            )
            yield generation_action

            # Execute SQL generation - reuse existing logic
            try:
                result = self._execute_generate_sql()

                generation_action.status = ActionStatus.SUCCESS
                generation_action.output = {
                    "success": result.success,
                    "sql_query": result.sql_query,
                    "tables_involved": result.tables if result.tables else [],
                    "has_explanation": bool(result.explanation),
                }

                # Store result for later use
                self.result = result

            except Exception as e:
                generation_action.status = ActionStatus.FAILED
                generation_action.output = {"error": str(e)}
                logger.error(f"SQL generation error: {str(e)}")
                raise

            # Yield the updated generation action with final status
            yield generation_action

        except Exception as e:
            logger.error(f"SQL generation streaming error: {str(e)}")
            raise


def generate_sql(
    model: LLMBaseModel,
    input_data: GenerateSQLInput,
    agent_config: Optional[Any] = None,
) -> GenerateSQLResult:
    """使用提供的模型生成SQL查询语句."""
    if not isinstance(input_data, GenerateSQLInput):
        raise TypeError("输入数据必须是 GenerateSQLInput 实例")

    sql_query = ""
    try:
        # 使用模式列表格式化提示词
        prompt = get_sql_prompt(
            database_type=input_data.database_type or "sqlite",
            table_schemas=input_data.table_schemas,
            data_details=input_data.data_details,
            metrics=input_data.metrics,
            question=input_data.sql_task.task,
            external_knowledge=input_data.external_knowledge,
            prompt_version=input_data.prompt_version,
            context=[sql_context.to_str() for sql_context in input_data.contexts],
            max_table_schemas_length=input_data.max_table_schemas_length,
            max_data_details_length=input_data.max_data_details_length,
            max_context_length=input_data.max_context_length,
            max_value_length=input_data.max_value_length,
            max_text_mark_length=input_data.max_text_mark_length,
            database_docs=input_data.database_docs,
            column_values=input_data.column_values,
            current_date=get_default_current_date(input_data.sql_task.current_date),
            date_ranges=getattr(input_data.sql_task, "date_ranges", ""),
            agent_config=agent_config,
        )

        logger.debug(f"Generated SQL prompt:  {type(model)}, {prompt}")
        # Generate SQL using the provided model
        sql_query = model.generate_with_json_output(prompt)
        logger.debug(f"Generated SQL: {sql_query}")

        # Clean and parse the response
        if isinstance(sql_query, str):
            # Remove markdown code blocks if present
            sql_query = sql_query.strip().replace("```json\n", "").replace("\n```", "")
            # Remove SQL comments
            cleaned_lines = []
            for line in sql_query.split("\n"):
                line = line.strip()
                if line and not line.startswith("--"):
                    cleaned_lines.append(line)
            cleaned_sql = " ".join(cleaned_lines)
            try:
                sql_query_dict = json.loads(cleaned_sql)
            except json.JSONDecodeError:
                logger.error(f"Failed to parse cleaned SQL: {cleaned_sql}")
                return GenerateSQLResult(success=False, error="Invalid JSON format", sql_query=sql_query)
        else:
            sql_query_dict = sql_query

        # Return result as GenerateSQLResult
        if sql_query_dict and isinstance(sql_query_dict, dict):
            return GenerateSQLResult(
                success=True,
                error=None,
                sql_query=sql_query_dict.get("sql", ""),
                tables=sql_query_dict.get("tables", []),
                explanation=sql_query_dict.get("explanation"),
            )
        else:
            return GenerateSQLResult(success=False, error="sql generation failed, no result", sql_query=sql_query)
    except json.JSONDecodeError as e:
        logger.error(f"SQL json decode failed: {e}")
        return GenerateSQLResult(success=False, error=str(e), sql_query=str(sql_query))
    except Exception as e:
        logger.error(f"SQL generation failed: {e}")
        return GenerateSQLResult(success=False, error=str(e), sql_query="")
