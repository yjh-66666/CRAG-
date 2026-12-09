
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, AsyncGenerator, Dict, List, Optional

from agents import Tool
from datus_db_core import BaseSqlConnector

from dataengineer.configuration.agent_config import AgentConfig
from dataengineer.configuration.node_type import NodeType
from dataengineer.models.base import LLMBaseModel
from dataengineer.schemas.action_history import ActionHistory, ActionHistoryManager
from dataengineer.schemas.chat_agentic_node_models import ChatNodeInput, ChatNodeResult
from dataengineer.schemas.date_parser_node_models import DateParserInput, DateParserResult
from dataengineer.schemas.explore_agentic_node_models import ExploreNodeInput, ExploreNodeResult
from dataengineer.schemas.feedback_agentic_node_models import FeedbackNodeInput, FeedbackNodeResult
from dataengineer.schemas.fix_node_models import FixInput
from dataengineer.schemas.gen_sql_agentic_node_models import GenSQLNodeInput, GenSQLNodeResult
from dataengineer.schemas.node_models import (
    BaseInput,
    BaseResult,
    ExecuteSQLInput,
    ExecuteSQLResult,
    GenerateSQLInput,
    GenerateSQLResult,
    OutputInput,
    OutputResult,
    ReflectionResult,
)
from dataengineer.schemas.reason_sql_node_models import ReasoningResult
from dataengineer.schemas.schema_linking_node_models import SchemaLinkingInput, SchemaLinkingResult
from dataengineer.tools.db_tools.db_manager import db_manager_instance
from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)

if TYPE_CHECKING:
    from dataengineer.agent.workflow import Workflow


class Node(ABC):
    """
    表示工作流中的单个节点。
    """

    @classmethod
    def new_instance(
        cls,
        node_id: str,
        description: str,
        node_type: str,
        input_data: BaseInput = None,
        agent_config: Optional[AgentConfig] = None,
        tools: Optional[List[Tool]] = None,
        node_name: Optional[str] = None,
        is_subagent: bool = False,
    ):
        from dataengineer.agent.node import (
            BeginNode,
            ChatAgenticNode,
            CompareNode,
            DateParserNode,
            DocSearchNode,
            ExecuteSQLNode,
            FixNode,
            GenerateSQLNode,
            GenSQLAgenticNode,
            HitlNode,
            OutputNode,
            ParallelNode,
            ReasonSQLNode,
            ReflectNode,
            SchemaLinkingNode,
            SearchMetricsNode,
            SelectionNode,
            SubworkflowNode,
        )

        if node_type == NodeType.TYPE_SCHEMA_LINKING:
            return SchemaLinkingNode(node_id, description, node_type, input_data, agent_config)
        elif node_type == NodeType.TYPE_GENERATE_SQL:
            return GenerateSQLNode(node_id, description, node_type, input_data, agent_config, tools)
        elif node_type == NodeType.TYPE_EXECUTE_SQL:
            return ExecuteSQLNode(node_id, description, node_type, input_data, agent_config, tools)
        elif node_type == NodeType.TYPE_REASONING:
            return ReasonSQLNode(node_id, description, node_type, input_data, agent_config, tools)
        elif node_type == NodeType.TYPE_DOC_SEARCH:
            return DocSearchNode(node_id, description, node_type, input_data, agent_config)
        elif node_type == NodeType.TYPE_OUTPUT:
            return OutputNode(node_id, description, node_type, input_data, agent_config)
        elif node_type == NodeType.TYPE_FIX:
            return FixNode(node_id, description, node_type, input_data, agent_config)
        elif node_type == NodeType.TYPE_REFLECT:
            return ReflectNode(node_id, description, node_type, input_data, agent_config, tools)
        elif node_type == NodeType.TYPE_HITL:
            return HitlNode(node_id, description, node_type, input_data, agent_config)
        elif node_type == NodeType.TYPE_BEGIN:
            return BeginNode(node_id, description, node_type, input_data, agent_config)
        elif node_type == NodeType.TYPE_SEARCH_METRICS:
            return SearchMetricsNode(node_id, description, node_type, input_data, agent_config)
        elif node_type == NodeType.TYPE_PARALLEL:
            return ParallelNode(node_id, description, node_type, input_data, agent_config, tools)
        elif node_type == NodeType.TYPE_SELECTION:
            return SelectionNode(node_id, description, node_type, input_data, agent_config, tools)
        elif node_type == NodeType.TYPE_SUBWORKFLOW:
            return SubworkflowNode(node_id, description, node_type, input_data, agent_config, tools)
        elif node_type == NodeType.TYPE_COMPARE:
            return CompareNode(node_id, description, node_type, input_data, agent_config, tools)
        elif node_type == NodeType.TYPE_DATE_PARSER:
            return DateParserNode(node_id, description, node_type, input_data, agent_config)
        elif node_type == NodeType.TYPE_CHAT:
            return ChatAgenticNode(
                node_id,
                description,
                node_type,
                input_data,
                agent_config,
                tools,
                execution_mode="workflow",
                is_subagent=is_subagent,
            )
        elif node_type == NodeType.TYPE_GENSQL:
            return GenSQLAgenticNode(
                node_id,
                description,
                node_type,
                input_data,
                agent_config,
                tools,
                node_name,
                execution_mode="workflow",
                is_subagent=is_subagent,
            )
        elif node_type == NodeType.TYPE_GEN_REPORT:
            from dataengineer.agent.node.gen_report_agentic_node import GenReportAgenticNode

            return GenReportAgenticNode(
                node_id,
                description,
                node_type,
                input_data,
                agent_config,
                tools,
                node_name,
                execution_mode="workflow",
                is_subagent=is_subagent,
            )
        elif node_type == NodeType.TYPE_EXPLORE:
            from dataengineer.agent.node.explore_agentic_node import ExploreAgenticNode

            return ExploreAgenticNode(
                node_id,
                description,
                node_type,
                input_data,
                agent_config,
                tools,
                node_name,
                is_subagent=is_subagent,
            )
        elif node_type == NodeType.TYPE_GEN_TABLE:
            from dataengineer.agent.node.gen_table_agentic_node import GenTableAgenticNode

            node = GenTableAgenticNode(
                agent_config=agent_config,
                execution_mode="workflow",
                node_id=node_id,
                node_name=node_name,
                is_subagent=is_subagent,
            )
            if input_data is not None:
                node.input = input_data
            return node
        elif node_type == NodeType.TYPE_GEN_JOB:
            from dataengineer.agent.node.gen_job_agentic_node import GenJobAgenticNode

            node = GenJobAgenticNode(agent_config=agent_config, execution_mode="workflow", is_subagent=is_subagent)
            if input_data is not None:
                node.input = input_data
            return node
        elif node_type == NodeType.TYPE_GEN_SKILL:
            from dataengineer.agent.node.gen_skill_agentic_node import SkillCreatorAgenticNode

            return SkillCreatorAgenticNode(
                node_id,
                description,
                node_type,
                input_data,
                agent_config,
                tools,
                node_name,
                is_subagent=is_subagent,
            )
        elif node_type == NodeType.TYPE_GEN_DASHBOARD:
            from dataengineer.agent.node.gen_dashboard_agentic_node import GenDashboardAgenticNode

            node = GenDashboardAgenticNode(
                agent_config=agent_config,
                execution_mode="workflow",
                node_id=node_id,
                node_name=node_name,
                is_subagent=is_subagent,
            )
            if input_data is not None:
                node.input = input_data
            return node
        elif node_type == NodeType.TYPE_SCHEDULER:
            from dataengineer.agent.node.scheduler_agentic_node import SchedulerAgenticNode

            node = SchedulerAgenticNode(
                agent_config=agent_config,
                execution_mode="workflow",
                node_id=node_id,
                node_name=node_name,
                is_subagent=is_subagent,
            )
            if input_data is not None:
                node.input = input_data
            return node
        elif node_type == NodeType.TYPE_FEEDBACK:
            from dataengineer.agent.node.feedback_agentic_node import FeedbackAgenticNode

            node = FeedbackAgenticNode(agent_config=agent_config, execution_mode="workflow")
            if input_data is not None:
                node.input = input_data
            return node
        else:
            raise ValueError(f"Invalid node type: {node_type}")

    def __init__(
        self,
        node_id: str,
        description: str,
        node_type: str,
        input_data: BaseInput = None,
        agent_config: Optional[AgentConfig] = None,
        tools: Optional[List[Tool]] = None,
    ):
        """
       初始化一个节点及其元数据。

        参数：
            node_id：节点的唯一标识符
            description：节点的可读描述文本
            node_type：节点类型（例如：sql_generation、data_validation）
            input_data：节点的输入数据        """
        if node_type not in NodeType.ACTION_TYPES and node_type not in NodeType.CONTROL_TYPES:
            raise ValueError(f"Invalid node type: {node_type}")

        self.id = node_id
        self.description = description
        self.type = node_type
        self.input = input_data
        self.status = "pending"  # pending, running, completed, failed
        self.result = None
        self.start_time = None
        self.end_time = None
        self.dependencies = []  # IDs of nodes that must complete before this one
        self.metadata = {}
        self.agent_config = agent_config
        self.model = None
        self.tools = tools

    def _initialize(self):
        """初始化该节点的模型，负责在节点执行前确保 self.model 就绪"""
        model_name = None
        nodes_config = {}

        # Check if model is already initialized (e.g., by AgenticNode or subworkflow config)
        if self.model and isinstance(self.model, LLMBaseModel):
            # Model already initialized, skip re-initialization
            logger.debug(f"节点对应的模型已完成初始化 {self.type}, skipping _initialize")
            return
        elif self.model:
            # self.model 存放一个模型名称字符串
            model_name = self.model
        else:
            # 回退至智能代理配置
            nodes_config = self.agent_config.nodes
            if self.type in nodes_config:
                node_config = nodes_config[self.type]
                model_name = node_config.model
                node_input = node_config.input
                # 如果self.input为None，则直接使用node_input
                if self.input is None:
                    self.input = node_input
                # 否则，将node_input中的非空值用作默认值
                elif node_input is not None:
                    for attr, value in node_input.__dict__.items():
                        if value is not None:
                            setattr(self.input, attr, value)

        llm_model = LLMBaseModel.create_model(model_name=model_name, agent_config=self.agent_config)
        logger.info(
            f"正在初始化模型类型: {llm_model.model_config.type}"
            f", model name {llm_model.model_config.model} for node {self.type}"
        )

        if (
            hasattr(llm_model, "set_context")
            and hasattr(self, "workflow")
            and self.workflow
            and llm_model.model_config.save_llm_trace
        ):
            llm_model.set_context(workflow=self.workflow, current_node=self)

        self.model = llm_model

    @abstractmethod
    def update_context(self, workflow: "Workflow") -> Dict:
        pass

    @abstractmethod
    def setup_input(self, workflow: "Workflow") -> Dict:
        pass

    def start(self):
        """
        将该节点标记为已启动。
        """
        self.status = "running"
        self.start_time = time.time()

    def complete(self, result: BaseResult):
        """
        将该节点标记为已完成，并附带执行结果。

        参数：
            result: 节点执行的结果
        """
        final_status = "completed" if result.success else "failed"
        logger.debug(f"Node.complete: type={self.type}, result.success={result.success}, final_status={final_status}")
        self.status = final_status
        self.result = result
        self.end_time = time.time()

    def fail(self, error: str = None):
        """
       将该节点标记为失败，并附带错误信息。

        参数：
            error：用于说明失败原因的错误信息       """
        self.status = "failed"
        if error:
            self.result = BaseResult(success=False, error=error)
        self.end_time = time.time()

    @abstractmethod
    def execute(self) -> BaseResult:
        pass

    @abstractmethod
    async def execute_stream(
        self, action_history_manager: Optional[ActionHistoryManager] = None
    ) -> AsyncGenerator[ActionHistory, None]:
        """
        执行支持流式输出的节点。

        每个子类都应实现该方法，以调用其对应的 _stream() 方法。

        参数：
            action_history_manager：用于跟踪操作历史的管理器

        生成器输出：
            ActionHistory：节点执行过程中的进度更新信息        """

    def run(self):
        """根据节点类型执行该节点并更新状态。"""
        try:
            self._initialize()
            self.start()

            if self.type in NodeType.ACTION_TYPES or self.type in NodeType.CONTROL_TYPES:
                self.execute()

                # REFLECT类型始终执行成功，其余类型需检查结果
                logger.debug(
                    f"节点运行检查结果: type={self.type}, result_type={type(self.result)}, "
                    f"结果不为空={self.result is not None}, "
                    f"执行成功={getattr(self.result, 'success', 'N/A')}"
                )
                if self.type == NodeType.TYPE_REFLECT or (self.result is not None and self.result.success):
                    logger.info(f"节点.run 调用完成回调 {self.type}")
                    self.complete(self.result)
                else:
                    logger.error(f"{self.type} 节点执行失败: {self.result}")
                    self.fail(f"{self.type} 节点执行失败: {self.result}")
            else:
                raise ValueError(f"I无效的节点类型: {self.type}")
        except Exception as e:
            logger.error(f"节点执行失败: {str(e)}")
            self.fail(str(e))

        return self.result

    async def run_async(self):
        return self.run()

    async def run_stream(self, action_history_manager: Optional[ActionHistoryManager] = None):
        """根据节点类型和更新状态，执行支持流式输出的节点。"""
        try:
            self._initialize()
            self.start()

            if self.type in NodeType.ACTION_TYPES or self.type in NodeType.CONTROL_TYPES:
                # Execute with streaming and collect results
                async for action in self.execute_stream(action_history_manager):
                    yield action

                # REFLECT类型始终执行成功，其余类型需检查结果
                if self.type == NodeType.TYPE_REFLECT or (self.result is not None and self.result.success):
                    self.complete(self.result)
                else:
                    logger.error(f"{self.type} node execution failed: {self.result}")
                    self.fail(f"{self.type} node execution failed: {self.result}")
            else:
                raise ValueError(f"Invalid node type: {self.type}")
        except Exception as e:
            logger.error(f"节点流式执行失败: {str(e)}")
            self.fail(str(e))

    def add_dependency(self, node_id: str):
        """
      向该节点添加一项依赖。

        参数：
            node_id：必须在本节点之前完成的节点的ID        """
        if node_id not in self.dependencies:
            self.dependencies.append(node_id)

    def _sql_connector(self, database_name: str = "") -> BaseSqlConnector:
        return db_manager_instance(self.agent_config.datasource_configs).get_conn(
            self.agent_config.current_datasource,
            database_name,
        )

    def to_dict(self) -> Dict:
        """
       将该节点转换为字典形式。

        返回：
            该节点的字典形式        """
        return {
            "id": self.id,
            "description": self.description,
            "type": self.type,
            "input": (
                dict(self.input) if isinstance(self.input, BaseInput) else self.input
            ),  # try to use BaseInput for all input data
            "status": self.status,
            "result": dict(self.result) if isinstance(self.result, BaseResult) else self.result,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "dependencies": self.dependencies,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, node_dict: Dict[str, Any], agent_config: Optional[AgentConfig] = None) -> Node:
        """从字典表示创建一个节点实例。"""
        # 根据节点类型转换输入数据
        input_data = node_dict["input"]
        if isinstance(input_data, dict):
            try:
                if node_dict["type"] == NodeType.TYPE_SCHEMA_LINKING:
                    input_data = SchemaLinkingInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_GENERATE_SQL:
                    input_data = GenerateSQLInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_EXECUTE_SQL:
                    input_data = ExecuteSQLInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_OUTPUT:
                    input_data = OutputInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_FIX:
                    input_data = FixInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_DATE_PARSER:
                    input_data = DateParserInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_CHAT:
                    input_data = ChatNodeInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_GENSQL:
                    input_data = GenSQLNodeInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_GEN_REPORT:
                    from dataengineer.schemas.gen_report_agentic_node_models import GenReportNodeInput

                    input_data = GenReportNodeInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_EXPLORE:
                    input_data = ExploreNodeInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_GEN_DASHBOARD:
                    from dataengineer.schemas.gen_dashboard_agentic_node_models import GenDashboardNodeInput

                    input_data = GenDashboardNodeInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_SCHEDULER:
                    from dataengineer.schemas.scheduler_agentic_node_models import SchedulerNodeInput

                    input_data = SchedulerNodeInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_GEN_TABLE:
                    from dataengineer.schemas.semantic_agentic_node_models import SemanticNodeInput

                    input_data = SemanticNodeInput(**input_data)
                elif node_dict["type"] == NodeType.TYPE_FEEDBACK:
                    input_data = FeedbackNodeInput(**input_data)
            except Exception as e:
                logger.warning(f"转换输入数据失败 {node_dict['type']}: {e}")
                input_data = None

        # 创建节点实例
        node = cls.new_instance(
            node_id=node_dict["id"],
            description=node_dict["description"],
            node_type=node_dict["type"],
            input_data=input_data,
            agent_config=agent_config,
        )

        # 根据节点类型转换结果数据
        result_data = node_dict["result"]
        if isinstance(result_data, dict):
            try:
                # 待办：使用工厂模式创建结果数据
                if node_dict["type"] == NodeType.TYPE_SCHEMA_LINKING:
                    result_data = SchemaLinkingResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_GENERATE_SQL:
                    result_data = GenerateSQLResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_EXECUTE_SQL:
                    result_data = ExecuteSQLResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_OUTPUT:
                    result_data = OutputResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_REFLECT:
                    result_data = ReflectionResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_REASONING:
                    result_data = ReasoningResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_DATE_PARSER:
                    result_data = DateParserResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_CHAT:
                    result_data = ChatNodeResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_GENSQL:
                    result_data = GenSQLNodeResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_GEN_REPORT:
                    from dataengineer.schemas.gen_report_agentic_node_models import GenReportNodeResult

                    result_data = GenReportNodeResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_EXPLORE:
                    result_data = ExploreNodeResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_GEN_DASHBOARD:
                    from dataengineer.schemas.gen_dashboard_agentic_node_models import GenDashboardNodeResult

                    result_data = GenDashboardNodeResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_SCHEDULER:
                    from dataengineer.schemas.scheduler_agentic_node_models import SchedulerNodeResult

                    result_data = SchedulerNodeResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_GEN_TABLE:
                    from dataengineer.schemas.semantic_agentic_node_models import SemanticNodeResult

                    result_data = SemanticNodeResult(**result_data)
                elif node_dict["type"] == NodeType.TYPE_FEEDBACK:
                    result_data = FeedbackNodeResult(**result_data)
                elif "success" in result_data:
                    result_data = BaseResult(**result_data)
            except Exception as e:
                logger.warning(f"转换结果数据失败 {node_dict['type']}: {e}")
                result_data = None

        # 设置附加属性
        node.status = node_dict["status"]
        node.result = result_data
        node.start_time = node_dict["start_time"]
        node.end_time = node_dict["end_time"]
        node.dependencies = node_dict["dependencies"]
        node.metadata = node_dict["metadata"]

        return node
