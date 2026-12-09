# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
# See http://www.apache.org/licenses/LICENSE-2.0 for details.

from typing import AsyncGenerator, Dict, Optional

from dataengineer.agent.node import Node
from dataengineer.agent.reflect import evaluate_with_model
from dataengineer.agent.workflow import Workflow
from dataengineer.configuration.node_type import NodeType
from dataengineer.schemas.action_history import ActionHistory, ActionHistoryManager, ActionRole, ActionStatus
from dataengineer.schemas.node_models import STRATEGY_LIST, ReflectionInput, ReflectionResult, SQLContext, StrategyType
from dataengineer.utils.column_sampler import reconcile_sql_literals
from dataengineer.utils.env import get_env_int
from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)

# Bounds for the candidate-table block added to the evaluation prompt. The block exists so the
# evaluator can compare "what was retrieved" against "what was used" - it is not a schema dump,
# so both the number of tables and the length of each entry are capped.
_MAX_CANDIDATE_TABLES = 12
_MAX_CHARS_PER_CANDIDATE = 300


class ReflectNode(Node):
    def update_context(self, workflow: Workflow) -> Dict:
        """将反思结果更新至工作流上下文。"""
        result = self.result
        try:
            workflow.reflection_round += 1
            # Intermediate products of a strategy must not survive into the next round: a stale
            # document set or keyword list would silently feed the wrong context to generate_sql,
            # and a stale retrieval hint would bias the next retrieval. Cleared here, before this
            # round's own values are written below.
            workflow.context.document_result = None
            workflow.context.doc_search_keywords = []
            workflow.context.search_hint = ""
            if "keywords" in result.details:
                workflow.context.doc_search_keywords = result.details["keywords"]
            # Retrieval hint for a SCHEMA_LINKING re-run, written only when the model produced one.
            if result.details.get("search_hint"):
                workflow.context.search_hint = result.details["search_hint"]
                logger.info(f"Reflection search_hint: {workflow.context.search_hint}")

            last_record = workflow.context.sql_contexts[-1]
            if last_record.sql_query == self.input.sql_context[-1].sql_query:
                strategy = result.strategy
                if strategy not in STRATEGY_LIST:
                    error_msg = f"Unknown reflection strategy: {strategy}"
                    logger.error(error_msg)
                    return {"success": False, "message": error_msg}

                explanation = self.result.details.get("explanation", "")
                # A verified literal mismatch is a fact and outranks the model's verdict: SUCCESS
                # would ship a query whose filter provably cannot match.
                #
                # The override only rewrites the strategy when the model left it no repair of its
                # own. SIMPLE_REGENERATE *is* the model handing back corrected SQL in
                # details["sql"] - by the time this check runs the literal has already been
                # recovered, so overriding it swaps a concrete fix for a re-roll of the
                # generator. That is not hypothetical: on task 1 the judge diagnosed the wrong
                # filter column, wrote the corrected SQL, and it matched gold row for row - and
                # the override threw it away and re-ran SCHEMA_LINKING, which came back with an
                # extra projection column and failed. So: keep the model's repair, and still
                # append the fact to the explanation, where it stays available to the next round
                # if this repair does not hold.
                judge_supplied_sql = bool((self.result.details.get("sql") or "").strip())
                if getattr(self, "_value_check", "") and strategy != StrategyType.SCHEMA_LINKING:
                    explanation = f"{explanation}\n{self._value_check}".strip()
                    if judge_supplied_sql and strategy != StrategyType.SUCCESS:
                        logger.info(
                            f"[value-check] keeping {strategy}: the model already supplied corrected SQL"
                        )
                    else:
                        logger.warning(
                            f"[value-check] overriding reflection strategy {strategy} -> SCHEMA_LINKING"
                        )
                        # .value, not the enum member: StrategyType is a str subclass and
                        # yaml.safe_dump dispatches on exact type, so assigning the member here
                        # made Workflow.save() raise RepresenterError and kill the task on the way
                        # out - after the SQL had already been repaired. A plain string has no such
                        # problem.
                        strategy = StrategyType.SCHEMA_LINKING.value

                last_record.reflection_strategy = strategy
                last_record.reflection_explanation = explanation

                # change the workflow as needed
                strategy_result = self._execute_reflection_strategy(strategy, result.details, workflow)
                return strategy_result
            else:
                error_msg = "SQL query mismatch in reflection"
                logger.warning(f"{error_msg}: {last_record.sql_query}")
                return {"success": False, "message": error_msg}
        except Exception as e:
            logger.error(f"Failed to update reflection context: {str(e)}")
            return {"success": False, "message": f"Reflection context update failed: {str(e)}"}

    def setup_input(self, workflow: Workflow) -> Dict:
        next_input = ReflectionInput(
            task_description=workflow.task,
            sql_context=workflow.context.sql_contexts,
            candidate_tables=self._render_candidate_tables(workflow),
            value_check=self._check_sql_literals(workflow),
        )
        self.input = next_input
        return {"success": True, "message": "Node input appears valid", "suggestions": [next_input]}

    def _check_sql_literals(self, workflow: Workflow) -> str:
        """Verify the pending SQL's string literals against the database.

        Everything else reflection sees has to be reasoned about; this does not. A literal that
        does not occur in the column it is compared against means the filter can never match,
        which is worth knowing before asking a model to judge the query rather than after.

        Stored on the node because the verdict it informs is reached in update_context, one model
        call later.
        """
        self._value_check = ""
        try:
            sql_contexts = workflow.context.sql_contexts
            if not sql_contexts:
                return ""
            connector = self._sql_connector(workflow.task.database_name)
            cache_prefix = f"{self.agent_config.current_datasource}/{workflow.task.database_name}"
            self._value_check = reconcile_sql_literals(
                connector,
                sql_contexts[-1].sql_query,
                workflow.context.table_schemas,
                cache_prefix=cache_prefix,
                dialect=workflow.task.database_type,
            )
            if self._value_check:
                logger.warning("[value-check] verified literal mismatch in the pending SQL")
            return self._value_check
        except Exception as e:
            logger.warning(f"Deterministic value check unavailable, continuing without it: {e}")
            return ""

    def _render_candidate_tables(self, workflow: Workflow) -> str:
        """Render the "retrieved vs used" table comparison handed to the evaluator.

        Reflection sees only the task, the SQL and the execution result, so on its own it cannot
        tell a table that was never retrieved from one that was retrieved and then passed over -
        both look like "the SQL is wrong". This block supplies the missing half: the candidate set
        schema_linking produced (kept on the blackboard under `candidate_schemas`, which
        generate_sql does not overwrite) next to the tables the SQL actually uses.

        Returns an empty string when no snapshot exists, and the prompt omits the block entirely.
        """
        try:
            candidates = list(getattr(workflow.context, "candidate_schemas", None) or [])
            if not candidates:
                return ""

            used = [s.table_name for s in (getattr(workflow.context, "table_schemas", None) or [])]
            lines = []
            for schema in candidates[:_MAX_CANDIDATE_TABLES]:
                ddl = " ".join((schema.to_prompt() or "").split())
                if len(ddl) > _MAX_CHARS_PER_CANDIDATE:
                    ddl = f"{ddl[:_MAX_CHARS_PER_CANDIDATE]} ...[truncated]"
                lines.append(f"- {schema.table_name}: {ddl}")
            if len(candidates) > _MAX_CANDIDATE_TABLES:
                lines.append(f"- ... and {len(candidates) - _MAX_CANDIDATE_TABLES} more retrieved tables")

            used_text = ", ".join(used) if used else "(none recorded)"
            return (
                f"Tables retrieved by schema linking (candidate set, {len(candidates)}):\n"
                + "\n".join(lines)
                + f"\nTables actually used by the generated SQL: {used_text}"
            )
        except Exception as e:
            logger.warning(f"Failed to render candidate tables for reflection: {e}")
            return ""

    def execute(self):
        self.result = self._execute_reflect()

    async def execute_stream(
        self, action_history_manager: Optional[ActionHistoryManager] = None
    ) -> AsyncGenerator[ActionHistory, None]:
        """执行带流式支持的自省操作。"""
        async for action in self._reflect_stream(action_history_manager):
            yield action

    def _execute_reflect(self) -> ReflectionResult:
        if not self.model:
            # TODO: Add a manual evaluation function
            raise ValueError("模型需要具备反思能力")

        task = self.input.task_description

        if len(self.input.sql_context) == 0:
            return ReflectionResult(success=False, error="No SQL context provided", strategy="UNKNOWN", details={})

        # TODO: use all the sql_contexts to evaluate
        eval_result = evaluate_with_model(task, self.input, self.model, agent_config=self.agent_config)

        # Explicitly create ReflectionResult with required fields
        return ReflectionResult(
            success=eval_result.get("success", False),
            error=eval_result.get("error", ""),
            strategy=eval_result.get("strategy", "UNKNOWN"),
            details=eval_result.get("details", {}),
        )

    def _execute_reflection_strategy(
        self,
        strategy: str,
        details: Dict,
        workflow: Workflow,
    ) -> Dict:
        """
       执行推荐的优化策略。

        参数：
            node：反思节点
            workflow：待修改的工作流
            strategy：待执行的策略
            details：错误与原始SQL的相关详情

        返回值：
            策略执行结果        """
        strategy = strategy.upper()
        if strategy == StrategyType.SUCCESS:
            return {"success": True, "message": "go on to output"}

        max_round = get_env_int("MAX_REFLECTION_ROUNDS", 3)
        # Out of rounds means stop - not "hand it to reasoning". Reasoning is disabled (see
        # _execute_strategy), so forcing it on the last round would bounce back as a fresh
        # retrieval round and spend a round to arrive at the same place. Stopping here keeps the
        # round budget honest.
        if workflow.reflection_round >= max_round:
            logger.info(f"Max reflection rounds reached ({max_round}), exiting reflection")
            return {"success": True, "message": "Max reflection rounds reached"}
        if strategy in [
            StrategyType.DOC_SEARCH,
            StrategyType.SCHEMA_LINKING,
            StrategyType.SIMPLE_REGENERATE,
            StrategyType.REASONING,
        ]:
            return self._execute_strategy(details, workflow, strategy)
        else:
            return {"success": False, "message": f"Unknown strategy: {strategy}"}

    def _execute_strategy(self, details: Dict, workflow: Workflow, strategy: str) -> Dict:
        """
            执行反思策略以向工作流添加相关节点
            参数:
                node: 反思节点
                details: 关于错误和原始SQL的详细信息
            返回值:
                策略执行结果
        """

        try:
            # Normalise once so every comparison below is case-insensitive. The caller
            # (_execute_reflection_strategy) upper-cases first, but a lowercase "reasoning"
            # passed straight to this funnel used to slip past the guard below and insert the
            # reasoning sequence anyway - the guard has to hold on its own.
            strategy = strategy.upper()
            # REASONING is disabled. Its node fails on an OpenAI-compatible endpoint: the SDK's
            # beta Responses usage type requires `cache_write_tokens`, which DeepSeek never
            # returns, so the node raises a validation error and the whole task is scored as a
            # failure - even when the SQL was on its way to being repaired.
            # Every route into it funnels through here (the model's own choice, the deterministic
            # value check, the round limit, the DOC_SEARCH fallback), so one redirect covers all
            # of them. SCHEMA_LINKING is the substitute: re-retrieve and re-generate is the
            # "go look again" half of what reasoning did, and it is the only remaining strategy
            # that needs nothing extra from the model.
            if strategy == StrategyType.REASONING:
                logger.warning("REASONING strategy is disabled; using SCHEMA_LINKING instead")
                strategy = StrategyType.SCHEMA_LINKING

            # Preconditions. A missing required field used to be logged and then ignored: the
            # node sequence was inserted anyway, so execute_sql re-ran the previous query and
            # the reflection round was wasted. Fall back instead of inserting a no-op sequence.
            if strategy == StrategyType.SIMPLE_REGENERATE and not (self.result.details.get("sql") or "").strip():
                logger.warning(f"{strategy} produced no 'sql'; falling back to SCHEMA_LINKING")
                return self._execute_strategy(details, workflow, StrategyType.SCHEMA_LINKING)
            if strategy == StrategyType.DOC_SEARCH and not workflow.context.doc_search_keywords:
                logger.warning(f"{strategy} has no keywords to search with; falling back to SCHEMA_LINKING")
                return self._execute_strategy(details, workflow, StrategyType.SCHEMA_LINKING)

            if strategy == StrategyType.SIMPLE_REGENERATE:
                new_record = SQLContext(
                    sql_query=self.result.details.get("sql", ""),
                    explanation=self.result.details.get("explanation", ""),
                )
                workflow.context.sql_contexts.append(new_record)

            current_position = workflow.current_node_index
            strategy = strategy.lower()
            nodes_added = []
            reflection_nodes = workflow._global_config.reflection_nodes(strategy).copy()
            reflection_nodes.reverse()
            for node_type in reflection_nodes:
                new_node = Node.new_instance(
                    node_id=f"reflect_{workflow.reflection_round}_{node_type}",
                    description=NodeType.NODE_TYPE_DESCRIPTIONS.get(node_type, ""),
                    node_type=node_type,
                    input_data=None,
                    agent_config=workflow._global_config,
                    tools=workflow.tools,
                )
                workflow.add_node(new_node, current_position + 1)
                nodes_added.insert(0, new_node.id)

            return {
                "success": True,
                "message": f"Added {strategy} workflow sequence",
                "workflow_modified": True,
                "nodes_added": nodes_added,
            }
        except Exception as e:
            logger.error(f"Error during {strategy} workflow modification: {e}")
            return {"success": False, "message": f"{strategy} workflow modification failed: {str(e)}"}

    async def _reflect_stream(
        self, action_history_manager: Optional[ActionHistoryManager] = None
    ) -> AsyncGenerator[ActionHistory, None]:
        """Execute reflection with streaming support and action history tracking."""
        if not self.model:
            logger.error("Model not available for reflection")
            return

        try:
            # Reflection analysis action
            reflection_action = ActionHistory(
                action_id="reflection_analysis",
                role=ActionRole.WORKFLOW,
                messages="Analyzing SQL execution results and determining next steps",
                action_type="reflection_analysis",
                input={
                    "sql_contexts_count": len(self.input.sql_context) if hasattr(self.input, "sql_context") else 0,
                    "task_description": (
                        getattr(self.input.task_description, "task", "")
                        if hasattr(self.input, "task_description")
                        else ""
                    ),
                },
                status=ActionStatus.PROCESSING,
            )
            yield reflection_action

            # Execute reflection analysis
            result = self._execute_reflect()

            reflection_action.status = ActionStatus.SUCCESS if result.success else ActionStatus.FAILED
            reflection_action.output = {
                "success": result.success,
                "strategy": result.strategy,
                "has_details": bool(result.details),
                "error": result.error if hasattr(result, "error") and result.error else None,
            }

            # Store result for later use
            self.result = result

            # Yield the updated action with final status
            yield reflection_action

        except Exception as e:
            logger.error(f"Reflection streaming error: {str(e)}")
            raise
