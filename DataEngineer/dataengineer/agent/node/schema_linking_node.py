from typing import AsyncGenerator, Dict, List, Optional

from dataengineer.agent.node import Node
from dataengineer.agent.workflow import Workflow
from dataengineer.configuration.agent_config import AgentConfig
from dataengineer.schemas.action_history import ActionHistory, ActionHistoryManager, ActionRole, ActionStatus
from dataengineer.schemas.base import BaseInput
from dataengineer.schemas.node_models import TableSchema, TableValue
from dataengineer.schemas.schema_linking_node_models import SchemaLinkingInput, SchemaLinkingResult
from dataengineer.storage.ext_knowledge.store import ExtKnowledgeRAG
from dataengineer.tools.lineage_graph_tools.schema_lineage import SchemaLineageTool
from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)


class SchemaLinkingNode(Node):
    def __init__(
        self,
        node_id: str,
        description: str,
        node_type: str,
        input_data: Optional[BaseInput] = None,
        agent_config: Optional[AgentConfig] = None,
    ):
        super().__init__(
            node_id=node_id,
            description=description,
            node_type=node_type,
            input_data=input_data,
            agent_config=agent_config,
        )
        self._table_schemas: List[TableSchema] = []
        self._table_values: List[TableValue] = []

    def execute(self):
        self.result = self._execute_schema_linking()

    async def execute_stream(
        self, action_history_manager: Optional[ActionHistoryManager] = None
    ) -> AsyncGenerator[ActionHistory, None]:
        """执行支持流式传输的模式链接操作。"""
        async for action in self._schema_linking_stream(action_history_manager):
            yield action

    def update_context(self, workflow: Workflow) -> Dict:
        """更新模式链接结果到工作流程上下文中."""
        result = self.result
        try:
            is_rerun = getattr(workflow, "reflection_round", 0) > 0
            logger.info(
                f"[SL] update_context: is_rerun={is_rerun} "
                f"blackboard={len(workflow.context.table_schemas)} tables, "
                f"result={len(result.table_schemas)} tables -> "
                f"{'WRITE' if (is_rerun or len(workflow.context.table_schemas) == 0) else 'SKIP'}"
            )
            if is_rerun or len(workflow.context.table_schemas) == 0:
                # On a reflection re-run the freshly retrieved candidates must overwrite the
                # narrowed set, otherwise the re-run cannot change the table choice at all.
                # This is safe because the inserted sequence is
                # [schema_linking, generate_sql, ...], so generate_sql narrows it again next.
                workflow.context.table_schemas = result.table_schemas
                workflow.context.table_values = result.table_values
            else:
                pass  # if it's not the first schema linking, wait it after execute_sql

            # Snapshot of what this round retrieved. Kept in a field of its own because
            # generate_sql overwrites `table_schemas` with the tables the model picked from this
            # set; without the copy, reflection would only ever see the choice and never the
            # alternatives, and could not tell "the needed table was never retrieved" apart from
            # "it was retrieved but not picked". Only overwritten by a non-empty result so a
            # failed re-run cannot wipe a usable snapshot.
            if result.table_schemas:
                workflow.context.candidate_schemas = list(result.table_schemas)
            logger.info(f"[SL] candidate snapshot: {[s.table_name for s in workflow.context.candidate_schemas]}")

            return {"success": True, "message": "Updated schema linking context"}
        except Exception as e:
            logger.error(f"Failed to update schema linking context: {str(e)}")
            return {"success": False, "message": f"Schema linking context update failed: {str(e)}"}

    def setup_input(self, workflow: Workflow) -> Dict:
        logger.info("设置模式关联输入")

        # Search and enhance external knowledge before schema linking
        enhanced_external_knowledge = self._search_external_knowledge(
            workflow.task.task,  # User query
            workflow.task.subject_path,  # Subject hierarchy path
        )

        # Combine original and searched knowledge
        if enhanced_external_knowledge:
            original_knowledge = workflow.task.external_knowledge
            combined_knowledge = self._combine_knowledge(original_knowledge, enhanced_external_knowledge)
            workflow.task.external_knowledge = combined_knowledge
        reflection_round = getattr(workflow, "reflection_round", 0)
        # Only the very first pass (reflection_round == 0) may reuse the tables already on the
        # blackboard. A reflection re-run MUST fall through to the else branch so that it really
        # hits the retriever instead of echoing the previous result back.
        reuse_blackboard = bool(
            reflection_round == 0 and workflow.context and workflow.context.table_schemas
        )
        logger.info(
            f"[SL] setup_input: round={reflection_round} "
            f"blackboard_tables={[s.table_name for s in workflow.context.table_schemas] if workflow.context else []} "
            f"-> {'REUSE blackboard (no retrieval)' if reuse_blackboard else 'REAL retrieval'}"
        )
        if reuse_blackboard:
            self._table_schemas = workflow.context.table_schemas
            self._table_values = workflow.context.table_values
            self.input = SchemaLinkingInput(
                input_text=workflow.task.task,
                matching_rate=self.agent_config.schema_linking_rate,
                database_type=workflow.task.database_type,
                database_name=workflow.task.database_name,
                sql_context=None,
                table_type=workflow.task.schema_linking_type,
            )
        else:
            # Setup schema linking input
            matching_rate = self.agent_config.schema_linking_rate
            matching_rates = ["fast", "medium", "slow", "from_llm"]
            start = matching_rates.index(matching_rate)
            final_matching_rate = matching_rates[min(start + reflection_round, len(matching_rates) - 1)]
            logger.debug(f"Final matching rate: {final_matching_rate}")
            # On a re-run, append the retrieval hint produced by reflection. The evaluation
            # prompt constrains it to positive target terms, so the rejected table name is
            # never injected back into the vector query.
            search_hint = (getattr(workflow.context, "search_hint", "") or "").strip()
            retrieval_text = f"{workflow.task.task}\n{search_hint}" if search_hint else workflow.task.task
            logger.info(f"[SL] retrieval text (round={reflection_round}): {retrieval_text!r}")
            next_input = SchemaLinkingInput(
                input_text=retrieval_text,
                matching_rate=final_matching_rate,
                database_type=workflow.task.database_type,
                database_name=workflow.task.database_name,
                sql_context=None,
                table_type=workflow.task.schema_linking_type,
            )
            self.input = next_input
        return {"success": True, "message": "Schema and external knowledge prepared"}

    def _execute_schema_linking(self) -> SchemaLinkingResult:
        """执行模式关联操作以分析数据库模式。
        输入：
            query - 待分析的输入查询语句。
        返回值：
            一个经过校验的SchemaLinkingResult对象，包含数据表模式与对应数值。       """
        if self._table_schemas:
            logger.info(
                f"[SL] _execute_schema_linking: SHORT-CIRCUIT -> returning "
                f"{[s.table_name for s in self._table_schemas]} without hitting the retriever"
            )
            return SchemaLinkingResult(
                success=True,
                table_schemas=self._table_schemas,
                table_values=self._table_values,
                schema_count=0 if not self._table_schemas else len(self._table_schemas),
                value_count=0 if not self._table_values else len(self._table_values),
            )
        import os

        path = self.agent_config.rag_storage_path()
        logger.debug(f"Checking if rag storage path exists: {path}")
        if not os.path.exists(path):
            logger.info(f"RAG storage path `{path}` does not exist.")
            return self._execute_schema_linking_fallback(SchemaLineageTool(self.agent_config))
        else:
            tool = SchemaLineageTool(agent_config=self.agent_config)
            try:
                # Import SchemaLineageTool only when needed
                if tool:
                    result = tool.execute(self.input, self.model)
                    if not result.success:
                        logger.warning(f"Schema linking failed: {result.error}")
                        return self._execute_schema_linking_fallback(tool)
                    logger.info(
                        f"Schema linking result: found {len(result.table_schemas)} tables "
                        f"({[s.table_name for s in result.table_schemas]})"
                    )
                    if len(result.table_schemas) > 0:
                        return result
                    logger.info("No tables found, using fallback method")
                    return self._execute_schema_linking_fallback(tool)
                else:
                    logger.warning("Schema linking tool not found")
                    return self._execute_schema_linking_fallback(tool)
            except Exception as e:
                logger.warning(f"Schema linking tool initialization failed: {e}")
                return self._execute_schema_linking_fallback(tool)

    def _execute_schema_linking_fallback(self, tool: SchemaLineageTool) -> SchemaLinkingResult:
        # Fallback: directly get tables from current database
        logger.info("直接从数据库获取表")
        try:
            # Get database connector through db_manager
            from dataengineer.tools.db_tools.db_manager import db_manager_instance

            db_manager = db_manager_instance(self.agent_config.datasource_configs)

            # Get current datasource and database connection
            current_datasource = self.agent_config.current_datasource
            database_name = self.input.database_name if hasattr(self.input, "database_name") else ""

            # Get database connector
            connector = db_manager.get_conn(current_datasource, database_name)

            return tool.get_schems_by_db(connector=connector, input_param=self.input)

        except Exception as e:
            logger.warning(f"Schema linking failed: {e}")
            return SchemaLinkingResult(
                success=False,
                error=f"Schema linking failed: {e}",
                schema_count=0,
                value_count=0,
                table_schemas=[],
                table_values=[],
            )

    def _search_external_knowledge(self, user_query: str, subject_path: Optional[List[str]] = None) -> str:
        """根据用户查询与学科路径检索相关外部知识。

        参数：
            user_query：用户的自然语言查询语句
            subject_path：学科层级路径（例如：['金融', '营收', '第一季度']）

        返回值：
            格式化后的相关知识条目字符串，无结果或发生错误时返回空字符串       """
        try:
            # 初始化外部知识库
            knowledge_rag = ExtKnowledgeRAG(self.agent_config)

            # 检查 ext_knowledge 表是否存在
            if knowledge_rag.get_knowledge_size() == 0:
                logger.debug("External knowledge store is empty, skipping search")
                return ""

            #执行语义搜索
            search_results = knowledge_rag.query_knowledge(query_text=user_query, subject_path=subject_path, top_n=5)

            # 格式化搜索结果
            if search_results:
                knowledge_items = []
                for result in search_results:
                    knowledge_items.append(f"- {result['search_text']}: {result['explanation']}")

                formatted_knowledge = "\n".join(knowledge_items)
                logger.info(f"Found {len(knowledge_items)} relevant knowledge entries")
                return formatted_knowledge
            else:
                logger.debug("No relevant external knowledge found")
                return ""

        except Exception as e:
            logger.warning(f"Failed to search external knowledge: {str(e)}")
            return ""

    def _combine_knowledge(self, original: str, enhanced: str) -> str:
        """结合原始知识与检索得到的知识。

        参数：
            original：来自SQL任务的原始外部知识
            enhanced：通过搜索获取的知识

        返回值：
            合并后的知识字符串
        """
        parts = []
        if original:
            parts.append(original)
        if enhanced:
            parts.append(f"Relevant Business Knowledge:\n{enhanced}")

        return "\n\n".join(parts)

    async def _schema_linking_stream(
        self, action_history_manager: Optional[ActionHistoryManager] = None
    ) -> AsyncGenerator[ActionHistory, None]:
        """Execute schema linking with streaming support and action history tracking."""
        try:
            # External knowledge search action
            knowledge_action = ActionHistory(
                action_id="external_knowledge_search",
                role=ActionRole.WORKFLOW,
                messages="Searching external knowledge base for relevant business context",
                action_type="knowledge_search",
                input={
                    "query": self.input.input_text if hasattr(self.input, "input_text") else "",
                    "database_name": self.input.database_name if hasattr(self.input, "database_name") else "",
                },
                status=ActionStatus.PROCESSING,
            )
            yield knowledge_action

            # Execute external knowledge search
            try:
                enhanced_knowledge = self._search_external_knowledge(
                    self.input.input_text if hasattr(self.input, "input_text") else "",
                    None,  # subject_path - would need to get from workflow if available
                )
                knowledge_action.status = ActionStatus.SUCCESS
                knowledge_action.output = {
                    "knowledge_found": bool(enhanced_knowledge),
                    "knowledge_length": len(enhanced_knowledge) if enhanced_knowledge else 0,
                }
            except Exception as e:
                knowledge_action.status = ActionStatus.FAILED
                knowledge_action.output = {"error": str(e)}
                logger.warning(f"External knowledge search failed: {e}")

            # Schema linking action
            schema_action = ActionHistory(
                action_id="schema_linking",
                role=ActionRole.WORKFLOW,
                messages="Analyzing database schema and linking relevant tables",
                action_type="schema_linking",
                input={
                    "input_text": self.input.input_text if hasattr(self.input, "input_text") else "",
                    "database_name": self.input.database_name if hasattr(self.input, "database_name") else "",
                    "matching_rate": self.input.matching_rate if hasattr(self.input, "matching_rate") else "medium",
                },
                status=ActionStatus.PROCESSING,
            )
            yield schema_action

            # Execute schema linking - reuse existing logic
            try:
                result = self._execute_schema_linking()

                schema_action.status = ActionStatus.SUCCESS
                schema_action.output = {
                    "success": result.success,
                    "tables_found": len(result.table_schemas) if result.table_schemas else 0,
                    "values_found": len(result.table_values) if result.table_values else 0,
                }

                # Store result for later use
                self.result = result

            except Exception as e:
                schema_action.status = ActionStatus.FAILED
                schema_action.output = {"error": str(e)}
                logger.error(f"Schema linking error: {str(e)}")
                raise

        except Exception as e:
            logger.error(f"Schema linking streaming error: {str(e)}")
            raise
