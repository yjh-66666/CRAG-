import argparse
import os
import time
from typing import AsyncGenerator, Callable, Dict, Optional

from dataengineer.agent.evaluate import evaluate_result, setup_node_input
from dataengineer.agent.plan import generate_workflow
from dataengineer.agent.workflow import Workflow
from dataengineer.configuration.agent_config import AgentConfig
from dataengineer.configuration.node_type import NodeType
from dataengineer.schemas.action_history import ActionHistory, ActionHistoryManager, ActionRole, ActionStatus
from dataengineer.schemas.base import BaseResult
from dataengineer.schemas.node_models import SqlTask
from dataengineer.utils.loggings import get_logger
from dataengineer.utils.traceable_utils import get_trace_url, optional_traceable

logger = get_logger(__name__)

# Node types whose failure the workflow routes around instead of stopping on.
#
# `execute_sql` is the only one: the reflection station exists to repair a broken query, and it
# can only do that if it is reached. `ExecuteSQLNode.update_context` records the error on the
# SQL context unconditionally and `reflect.evaluate_with_model` feeds that error to the
# evaluator, so a failed execution is already a first-class input to the next node. Stopping
# here discarded it and threw away the only mechanism that could have recovered the run - a
# query that errors is the case reflection is most able to fix, not the one to bail out on.
# Recovery is still bounded by max_steps and by MAX_REFLECTION_ROUNDS.
RECOVERABLE_NODE_FAILURES = frozenset({NodeType.TYPE_EXECUTE_SQL})


class WorkflowRunner:
    """封装工作流生命周期管理，使每个执行器能够独立运行。"""

    def __init__(
        self,
        args: argparse.Namespace,
        agent_config: AgentConfig,
        *,
        pre_run_callable: Optional[Callable[[], Dict]] = None,
        run_id: Optional[str] = None,
    ):
        self.args = args
        self.global_config = agent_config
        self.workflow: Optional[Workflow] = None
        self.workflow_ready = False
        self._pre_run = pre_run_callable
        # Generate run_id if not provided (format: YYYYMMDD_HHMMSS)
        self.run_id = run_id

    def initialize_workflow(self, sql_task: SqlTask):
        """生成一份新的工作流程方案."""
        plan_type = getattr(self.args, "workflow", None) or self.global_config.workflow_plan

        self.workflow = generate_workflow(
            task=sql_task,
            plan_type=plan_type,
            agent_config=self.global_config,
        )

        if hasattr(self.args, "plan_mode"):
            self.workflow.metadata["plan_mode"] = self.args.plan_mode
            self.workflow.metadata["auto_execute_plan"] = True

        self.workflow.display()
        logger.info("Initial workflow generated")

    def resume_workflow(self, config: argparse.Namespace):
        """从检查点文件恢复工作流程."""
        logger.info(f"从配置恢复工作流程: {config}")

        try:
            self.workflow = Workflow.load(config.load_cp)
            self.workflow.global_config = self.global_config
            self.workflow.resume()
            self.workflow.display()
            logger.info(f"Resume workflow from {config.load_cp} successfully")
        except Exception as exc:
            logger.error(f"无法恢复工作流，原因来自 {config.load_cp}: {exc}")
            raise

    def is_complete(self):
        if self.workflow is None:
            return True
        return self.workflow.is_complete()

    def init_or_load_workflow(self, sql_task: Optional[SqlTask]):
        if self.args.load_cp:
            self.workflow_ready = False
            self.workflow = None
            self.resume_workflow(self.args)
        elif sql_task:
            self.workflow_ready = False
            self.workflow = None
            self.initialize_workflow(sql_task)
        elif not self.workflow_ready:
            logger.error("工作流初始化失败。需要一个sql_task或者从检查点加载。")
            return None

        if not self.workflow:
            logger.error("工作流初始化失败，即将退出。")
            return None

        self.workflow_ready = True
        return True

    def _prepare_first_node(self):
        if not self.workflow:
            return
        if self.workflow.current_node_index == 0:
            self.workflow.get_current_node().complete(BaseResult(success=True))
            next_node = self.workflow.advance_to_next_node()
            setup_node_input(next_node, self.workflow)

    def _finalize_workflow(self, step_count: int) -> Dict:
        """持久化工作流状态并返回最终结果元数据。"""
        if not self.workflow:
            return {}

        self.workflow.display()
        file_name = self.workflow.task.id
        timestamp = int(time.time())

        # 使用新的分层目录结构: {trajectory_dir}/{datasource}/{run_id}/
        trajectory_dir = self.global_config.get_trajectory_run_dir(self.run_id)
        os.makedirs(trajectory_dir, exist_ok=True)

        trace_url = get_trace_url()
        if trace_url:
            self.workflow.metadata["trace_url"] = trace_url

        save_path = f"{trajectory_dir}/{file_name}_{timestamp}.yaml"
        self.workflow.save(save_path)
        logger.info(f"工作流已保存至 {save_path}")
        final_result = self.workflow.get_final_result()
        logger.info(f"工作流执行已完成。 Steps:{step_count}")

        return {
            "final_result": final_result,
            "save_path": save_path,
            "steps": step_count,
            "run_id": self.run_id,
        }

    def _ensure_prerequisites(self, sql_task: Optional[SqlTask], check_storage: bool) -> bool:
        if check_storage:
            self.global_config.check_init_storage_config("database")
            self.global_config.check_init_storage_config("metrics")

        if not self.init_or_load_workflow(sql_task):
            return False

        if self._pre_run:
            self._pre_run()

        return True

    def _create_action_history(
        self, action_id: str, messages: str, action_type: str, input_data: dict = None
    ) -> ActionHistory:
        return ActionHistory(
            action_id=action_id,
            role=ActionRole.WORKFLOW,
            messages=messages,
            action_type=action_type,
            input=input_data or {},
            status=ActionStatus.PROCESSING,
        )

    def _update_action_status(self, action: ActionHistory, success: bool, output_data: dict = None, error: str = None):
        if success:
            action.status = ActionStatus.SUCCESS
            action.output = output_data or {}
        else:
            action.status = ActionStatus.FAILED
            action.output = {"error": error or "Unknown error"}
            if output_data:
                action.output.update(output_data)

    @optional_traceable(name="agent")
    def run(self, sql_task: Optional[SqlTask] = None, check_storage: bool = False) -> Dict:
        """同步执行该工作流."""
        logger.info("Starting agent execution")
        if not self._ensure_prerequisites(sql_task, check_storage):
            return {}

        step_count = 0    #循环步数
        max_steps = self.args.max_steps or 20
        self._prepare_first_node()

        while self.workflow and not self.workflow.is_complete() and step_count < max_steps:
            current_node = self.workflow.get_current_node()
            if not current_node:
                logger.warning("No more tasks to execute. Exiting.")
                break

            logger.info(f"正在执行任务: {current_node.description}")
            current_node.run()

            if current_node.status == "failed":
                if current_node.type == NodeType.TYPE_PARALLEL:
                    try:
                        has_any_success = False
                        if current_node.result and hasattr(current_node.result, "child_results"):
                            for v in current_node.result.child_results.values():
                                ok = v.get("success", False) if isinstance(v, dict) else getattr(v, "success", False)
                                if ok:
                                    has_any_success = True
                                    break
                        if has_any_success:
                            logger.warning("并行节点局部故障，继续执行选择")
                        else:
                            logger.warning(f"并行节点全部失败: {current_node.description}")
                            break
                    except Exception:
                        logger.warning(f"节点执行失败: {current_node.description}")
                        break
                elif current_node.type in RECOVERABLE_NODE_FAILURES:
                    logger.warning(f"节点执行失败，交由后续节点处理: {current_node.description}")
                else:
                    logger.warning(f"节点执行失败: {current_node.description}")
                    break

            evaluation = evaluate_result(current_node, self.workflow)
            logger.debug(f"评估结果为 {current_node.type}: {evaluation}")
            if not evaluation["success"]:
                logger.error(f"Setting {current_node.type} 状态变为失败，原因为评估失败")
                current_node.status = "failed"
                break

            self.workflow.advance_to_next_node()
            step_count += 1

        if step_count >= max_steps:
            logger.warning(f"工作流执行达到最大步骤数后已停止: {max_steps}")

        metadata = self._finalize_workflow(step_count)
        return metadata.get("final_result", {})

    @optional_traceable(name="agent_stream")
    async def run_stream(
        self,
        sql_task: Optional[SqlTask] = None,
        check_storage: bool = False,
        action_history_manager: Optional[ActionHistoryManager] = None,
    ) -> AsyncGenerator[ActionHistory, None]:
        """流式工作流执行进度。"""
        logger.info("开始流式执行智能体")
        max_steps = getattr(self.args, "max_steps", 100)
        init_action = self._create_action_history(
            action_id="workflow_initialization",
            messages="Initializing workflow and checking prerequisites",
            action_type="workflow_init",
            input_data={
                "has_sql_task": bool(sql_task),
                "check_storage": check_storage,
                "load_from_checkpoint": bool(self.args.load_cp),
            },
        )
        yield init_action

        try:
            if not self._ensure_prerequisites(sql_task, check_storage):
                self._update_action_status(init_action, success=False, error="工作流初始化失败")
                return

            self._update_action_status(
                init_action,
                success=True,
                output_data={
                    "workflow_ready": True,
                    "total_nodes": len(self.workflow.nodes) if self.workflow else 0,
                    "current_node_index": self.workflow.current_node_index if self.workflow else 0,
                },
            )

        except Exception as e:
            self._update_action_status(init_action, success=False, error=str(e))
            logger.error(f"工作流初始化失败: {e}")
            return

        step_count = 0
        self._prepare_first_node()

        while self.workflow and not self.workflow.is_complete() and step_count < max_steps:
            current_node = self.workflow.get_current_node()
            if not current_node:
                logger.warning("没有更多任务可执行。正在退出。")
                break

            node_start_action = self._create_action_history(
                action_id=f"node_execution_{current_node.id}",
                messages=f"Executing node: {current_node.description}",
                action_type="node_execution",
                input_data={
                    "node_id": current_node.id,
                    "node_type": current_node.type,
                    "description": current_node.description,
                    "step_count": step_count,
                },
            )
            yield node_start_action

            try:
                logger.info(f"Executing task: {current_node.description}")

                async for node_action in current_node.run_stream(action_history_manager):
                    yield node_action

                if current_node.status == "failed":
                    self._update_action_status(
                        node_start_action, success=False, error=f"节点执行失败: {current_node.description}"
                    )
                    # See RECOVERABLE_NODE_FAILURES. The action still reports the failure; the
                    # workflow simply does not stop here, so the else-branch below must not run
                    # and overwrite the status it just set.
                    if current_node.type in RECOVERABLE_NODE_FAILURES:
                        logger.warning(f"节点执行失败，交由后续节点处理: {current_node.description}")
                    else:
                        logger.warning(f"节点执行失败: {current_node.description}")
                        break
                else:
                    self._update_action_status(
                        node_start_action,
                        success=True,
                        output_data={
                            "node_completed": True,
                            "execution_successful": True,
                        },
                    )

            except Exception as e:
                self._update_action_status(node_start_action, success=False, error=str(e))
                logger.error(f"Node execution error: {e}")
                break

            try:
                evaluation = evaluate_result(current_node, self.workflow)
                logger.debug(f"Evaluation result: {evaluation}")

                if not evaluation["success"]:
                    current_node.status = "failed"
                    break

            except Exception as e:
                logger.error(f"Evaluation error: {e}")
                break

            self.workflow.advance_to_next_node()
            step_count += 1

        completion_action = self._create_action_history(
            action_id="workflow_completion",
            messages="Finalizing workflow execution and saving results",
            action_type="workflow_completion",
            input_data={
                "steps_completed": step_count,
                "max_steps_reached": step_count >= max_steps,
                "workflow_complete": self.workflow.is_complete() if self.workflow else False,
            },
        )
        yield completion_action

        try:
            metadata = self._finalize_workflow(step_count)
            self._update_action_status(
                completion_action,
                success=True,
                output_data={
                    "workflow_saved": True,
                    "save_path": metadata.get("save_path"),
                    "steps_completed": step_count,
                    "final_result_available": bool(metadata.get("final_result")),
                },
            )

        except Exception as e:
            self._update_action_status(completion_action, success=False, error=str(e))
            logger.error(f"Workflow completion error: {e}")

        yield completion_action

        if step_count >= max_steps:
            logger.warning(f"Workflow execution stopped after reaching max steps: {max_steps}")
