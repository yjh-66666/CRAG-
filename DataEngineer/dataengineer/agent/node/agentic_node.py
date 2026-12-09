# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
# See http://www.apache.org/licenses/LICENSE-2.0 for details.

"""
Agentic Node Architecture for DataEngineer-agent.

This module provides a new agentic node system that supports session-based,
streaming interactions with tool integration and action history management.
"""

from __future__ import annotations

import asyncio
import uuid
from abc import abstractmethod
from typing import TYPE_CHECKING, Any, AsyncGenerator, Awaitable, Callable, Dict, List, Optional

from agents import Tool
from agents.extensions.memory import AdvancedSQLiteSession
from agents.mcp import MCPServerStdio

from dataengineer.agent.node.node import Node
from dataengineer.cli.execution_state import ExecutionInterrupted, InteractionBroker, InterruptController
from dataengineer.configuration.agent_config import AgentConfig
from dataengineer.models.base import LLMBaseModel
from dataengineer.prompts.prompt_manager import get_prompt_manager
from dataengineer.schemas.action_history import ActionHistory, ActionHistoryManager, ActionRole, ActionStatus
from dataengineer.schemas.base import BaseInput, BaseResult
from dataengineer.utils.exceptions import DataEngineerException, ErrorCode
from dataengineer.utils.loggings import get_logger

if TYPE_CHECKING:
    from dataengineer.agent.workflow import Workflow
    from dataengineer.schemas.token_usage import TokenUsage
    from dataengineer.tools.permission.permission_manager import PermissionManager
    from dataengineer.tools.skill_tools.skill_manager import SkillManager

logger = get_logger(__name__)


_LANGUAGE_NAME_MAP: Dict[str, str] = {
    "en": "English",
    "zh": "Chinese",
    "zh-cn": "Chinese",
    "zh-tw": "Traditional Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "pt": "Portuguese",
    "ru": "Russian",
    "it": "Italian",
}


def _resolve_language_name(code: str) -> str:
    """Map a language code (e.g. ``"zh"``) to a human-readable name.

    Unknown codes are returned as-is so operators can plug in custom values
    without a code change.
    """
    if not code:
        return "English"
    return _LANGUAGE_NAME_MAP.get(code.strip().lower(), code)


class AgenticNode(Node):
    """
    Base agentic node that provides session-based, streaming interactions
    with tool integration and automatic context management.
    """

    DEFAULT_SUBAGENTS = "explore"

    # Default skill patterns injected into ``<available_skills>`` when the user's
    # ``agent.yml`` does not override ``skills:`` for this node. Subclasses declare
    # the skills their workflow expects so every built-in subagent works out of
    # the box without forcing users to wire each skill manually. Set to an explicit
    # empty string in yml to opt out of the defaults.
    DEFAULT_SKILLS: Optional[str] = None

    # When True, this node's ``SkillFuncTool`` loads skills in *authoring* mode:
    # ``allowed_agents`` scoping on ``load_skill`` is bypassed so the agent can
    # read any skill by name (used by ``gen_skill`` for edit/optimize flows).
    # Visibility in ``<available_skills>`` is still filtered normally.
    SKILL_AUTHORING_MODE: bool = False

    def __init__(
        self,
        node_id: str,
        description: str,
        node_type: str,
        input_data: BaseInput = None,
        agent_config: Optional[AgentConfig] = None,
        tools: Optional[List[Tool]] = None,
        mcp_servers: Optional[Dict[str, MCPServerStdio]] = None,
        scope: Optional[str] = None,
        is_subagent: bool = False,
        memory_enabled: Optional[bool] = None,
    ):
        """
       初始化智能代理节点。

        参数：
            node_id：节点的唯一标识符
            description：节点的可读描述文本
            node_type：节点类型（例如：'chat'、'gensql'）
            input_data：节点的输入数据
            agent_config：代理配置
            tools：该节点可使用的函数工具列表
            mcp_servers：该节点可使用的MCP服务字典
            scope：用于目录隔离的可选会话作用域
            is_subagent：为True时，跳过子代理任务工具的初始化（用于强制限制两层调用深度）
            memory_enabled：是否需要将自动记忆模块注入该节点的系统提示词。当为``None``（默认值）时，由``has_memory(self.get_node_name())``决定——内置子代理（gen_sql、gen_report、feedback等）默认为``False``；仅``chat``以及用户自定义子代理默认为``True``。可传入明确布尔值进行强制修改。
        """
        # Initialize Node base class
        super().__init__(node_id, description, node_type, input_data, agent_config, tools)

        # AgenticNode-specific attributes
        self.scope = scope
        self.mcp_servers = mcp_servers or {}
        self.actions: List[ActionHistory] = []
        self.session_id: Optional[str] = None
        self._session: Optional[AdvancedSQLiteSession] = None
        self.ephemeral: bool = False  # When True, use in-memory session (no SQLite persistence)
        # 通过``model``属性延迟填充，这样``/model``切换
        # 会在下次访问时生效，而无需重新构建节点。
        #    ``_pinned_model``之所以存在，是因为父类:class:`Node`会直接
        # 执行``self.model = None`` / ``self.model = llm_model``赋值；
        # 属性的setter会将这些赋值操作转发到此处。
        self._agent_config_ref: Optional[AgentConfig] = None
        self._node_model_name: Optional[str] = None
        self._pinned_model: Optional[LLMBaseModel] = None
        # 上一节点的名称（由调用方外部设置，例如代理切换时的命令行工具）。
        # 需要调用方上下文的节点（例如会注入调用方MEMORY.md文件的反馈模块），
        # 将读取该值，而非从会话ID前缀进行推断。未发生切换时该值为``None``。

        self.caller_node_name: Optional[str] = None

        # 是否将记忆上下文注入该节点的系统提示词。
        # 调用方未显式设置时，由 has_memory() 函数解析得出。

        from dataengineer.utils.memory_loader import has_memory

        self.memory_enabled: bool = memory_enabled if memory_enabled is not None else has_memory(self.get_node_name())

        # Permission and skill management
        self.permission_manager: Optional["PermissionManager"] = None
        self.skill_manager: Optional["SkillManager"] = None
        self.skill_func_tool = None
        self.ask_user_tool = None
        self.sub_agent_task_tool = None
        self._is_subagent = is_subagent
        self._permission_callback: Optional[Callable[[str, str, Dict[str, Any]], Awaitable[bool]]] = None

        # ActionBus - merges tool sub-actions into the main action stream
        from dataengineer.schemas.action_bus import ActionBus

        self.action_bus = ActionBus()

        # Proxy tool channel - used in print mode with --proxy_tools
        from dataengineer.tools.proxy.tool_result_channel import ToolResultChannel

        self.tool_channel = ToolResultChannel()

        # Proxy tool patterns - stored when apply_proxy_tools() is called, inherited by sub-agents
        self.proxy_tool_patterns: Optional[List[str]] = None

        # Shared tool_name -> category registry (used by PermissionHooks & proxy_tool)
        from dataengineer.tools.registry.tool_registry import ToolRegistry

        self.tool_registry = ToolRegistry()

        # Parse node configuration from agent.yml (available to all agentic nodes)
        self.node_config = self._parse_node_config(agent_config, self.get_node_name())

        # Setup permission manager (after node_config is available)
        self._setup_permission_manager()

        # Setup skill manager (after permission_manager is available)
        self._setup_skill_manager()

        # Setup skill func tools for non-chat nodes when explicitly configured
        self._setup_skill_func_tools()

        # 延迟解析模型，使``/model``能够在运行时切换激活目标，
        # 而无需重新构建每个节点。节点专属的覆盖配置
        #（``agent.agentic_nodes.<name>.model``）——如果存在——仍会优先生效，
        # 因为``_resolve_model_name()``会将其转发至
        # :meth:`LLMBaseModel.create_model`；否则解析器每次调用时都会回退使用``agent_config.active_model()``。
        self._agent_config_ref = agent_config
        self._node_model_name = self.node_config.get("model") if agent_config else None

        self.interaction_broker = InteractionBroker()
        self.interrupt_controller = InterruptController()

    @property
    def model(self) -> Optional[LLMBaseModel]:
        """返回该节点当前处于激活状态的 :class:`LLMBaseModel`。
        每次访问时都会读取 :meth:`AgentConfig.active_model`，因此运行时的 ``/model`` 切换无需重新创建节点即可生效。
        核心逻辑由 :meth:`LLMBaseModel.create_model` 的进程级 LRU 缓存处理——相同配置的调用时间复杂度为 O(1)。
        通过显式执行 ``self.model = ...`` 赋值（由父类 :class:`Node` 初始化器以及注入模拟对象的测试代码使用），
        会经由下方的设值方法锁定实例；被锁定的值优先级高于惰性解析，直至通过 ``self.model = None`` 显式清除。"""
        if self._pinned_model is not None:
            return self._pinned_model
        if self._agent_config_ref is None:
            return None
        return LLMBaseModel.create_model(
            agent_config=self._agent_config_ref,
            model_name=self._node_model_name,
            scope=self.scope,
        )

    @model.setter
    def model(self, value: Optional[LLMBaseModel]) -> None:
        """固定（或清除）此节点所使用的模型实例。
        父类 :class:`Node` 在自身的 ``__init__`` 方法中将 ``self.model`` 赋值为 ``None``，
        并在 ``_initialize`` 方法内部将 ``self.model`` 赋值为 llm_model。由于此处将 ``model`` 声明为属性，若没有设置器，这些赋值操作将会触发异常。
        将值存储在 ``_pinned_model`` 中，既保留了针对旧版调用方的现有约定，同时当调用方清除固定状态时，``/model`` 的切换配置仍可生效。
        """
        self._pinned_model = value

    @property
    def context_length(self) -> Optional[int]:
        """当前模型的上下文窗口，每次访问时刷新。
        供``/compact``命令/自动压缩启发逻辑使用，该逻辑会将当前令牌使用量除以模型的上下文上限。
        当正在使用的模型未公布窗口大小时，回退为``None``（而非0），可使这些启发逻辑保持不生效状态。  """
        current = self.model
        if current is None:
            return None
        try:
            return current.context_length()
        except Exception:
            return None

    def get_node_name(self) -> str:
        """
        获取该智能节点的模板名称。如果需要自定义特殊名称，请重写此方法

        默认实现从类名中提取名称：
        - ChatAgenticNode → "chat"
        - GenerateAgenticNode → "generate"

        返回值：
            用于拼接完整模板文件名、并在agent.yml中使用的节点名称        """
        class_name = self.__class__.__name__
        # Remove "AgenticNode" suffix and convert to lowercase
        if class_name.endswith("AgenticNode"):
            template_name = class_name[:-11]  # Remove "AgenticNode" (11 characters)
        else:
            template_name = class_name

        return template_name.lower()

    def get_node_class_name(self) -> str:
        """此节点底层类的标准标识符。
        当子代理以自定义ID注册时（例如由`GenDashboardAgenticNode`提供后端支持的`my_dashboard`），``get_node_name()``可能会返回一个实例专属别名。诸如``SkillMetadata.allowed_agents``这类作用域机制需要稳定的类级别标识符，这样基于标准类名（``gen_dashboard``）编写的白名单依旧可以作用于该类的所有别名。
        解析优先级：
        1. 如果子类进行了声明，则取``type(self).NODE_NAME``——这是推荐写法，``gen_dashboard``、``gen_table``、``scheduler``、``gen_skill``等均采用该方式。
        2. 如未声明，则通过基础的``AgenticNode.get_node_name``从类名推导得出（例如``ExploreAgenticNode`` → ``explore``）。这是为支持别名的子类设置的兜底逻辑，适用于尚未添加``NODE_NAME``的子类：**绝对不能回退使用``self.get_node_name()``**，因为该方法的重写实现会返回别名。

    返回：
        不受任何别名影响的稳定类级别标识符。"""
        node_class = getattr(type(self), "NODE_NAME", None)
        if node_class:
            return node_class
        return AgenticNode.get_node_name(self)

    def _get_system_prompt(
        self, conversation_summary: Optional[str] = None, prompt_version: Optional[str] = None
    ) -> str:
        """
        使用提示管理器（PromptManager）获取该智能节点的系统提示词。
        模板名称遵循格式：{get_node_name()}_system_{version}
    参数：
        conversation_summary：可选，来自上一轮会话压缩后的会话摘要
        prompt_version：可选，要使用的提示词版本，会覆盖智能体配置的版本
    返回值：
        从模板加载得到的系统提示词字符串        """
        # Get prompt version from parameter, fallback to agent config, then use default
        version = prompt_version
        if version is None and self.agent_config and hasattr(self.agent_config, "prompt_version"):
            version = self.agent_config.prompt_version

        root_path = "."
        if self.agent_config and hasattr(self.agent_config, "project_root"):
            root_path = self.agent_config.project_root

        # Construct template name: {template_name}_system_{version}
        template_name = f"{self.get_node_name()}_system"

        try:
            # Use prompt manager to render the template
            base_prompt = get_prompt_manager(agent_config=self.agent_config).render_template(
                template_name=template_name,
                version=version,
                # Add common template variables
                agent_config=self.agent_config,
                datasource=getattr(self.agent_config, "current_datasource", None) if self.agent_config else None,
                workspace_root=root_path,  # DEPRECATED: Use semantic_model_dir or sql_summary_dir instead
                # Add conversation summary if available
                conversation_summary=conversation_summary,
            )

        except FileNotFoundError as e:
            # Template not found - throw DataEngineerException
            raise DataEngineerException(
                code=ErrorCode.COMMON_TEMPLATE_NOT_FOUND,
                message_args={"template_name": template_name, "version": version or "latest"},
            ) from e
        except Exception as e:
            # Other template errors - wrap in DataEngineerException
            logger.error(f"Template loading error for '{template_name}': {e}")
            raise DataEngineerException(
                code=ErrorCode.COMMON_CONFIG_ERROR,
                message_args={"config_error": f"Template loading failed for '{template_name}': {str(e)}"},
            ) from e

        return self._finalize_system_prompt(base_prompt)

    def _finalize_system_prompt(self, base_prompt: str, memory_node_name_override: Optional[str] = None) -> str:
        """
        通过注入技能上下文、记忆上下文并确保技能工具可用，完成系统提示词的最终处理。
        所有子类在重写 _get_system_prompt() 方法的末尾均应调用本方法，确保无论模板以何种方式渲染，技能与记忆都能被正确注入。

    参数：
        base_prompt：已完成渲染的模板提示词
        memory_node_name_override：如传入该参数，则以此节点名称注入记忆，而非使用``self.get_node_name()``。由FeedbackAgenticNode使用，用于注入调用方的记忆（反馈节点自身不具备记忆）。

    返回值：
        追加了技能XML以及记忆上下文的提示词       """
        # Inject AGENTS.md project context if present in cwd
        agents_md = self._load_agents_md()
        if agents_md:
            base_prompt = base_prompt + "\n\n" + agents_md

        # Ensure skill tools are in self.tools (lazy injection after subclass setup_tools()).
        self._ensure_skill_tools_in_tools()

        # Inject available skills XML into system prompt when skill_func_tool is active.
        if self.skill_func_tool:
            skills_xml = self._get_available_skills_context()
            if skills_xml:
                base_prompt = base_prompt + "\n\n" + skills_xml

        # Inject memory context for eligible nodes.
        base_prompt = self._inject_memory_context(base_prompt, override_node_name=memory_node_name_override)

        # Inject response language policy so every agentic node — including
        # sub-agents invoked via ``task`` — honors the configured output language.
        base_prompt = self._inject_response_language(base_prompt)

        return base_prompt

    def _inject_response_language(self, base_prompt: str) -> str:
        """追加由``agent_config.language``驱动的语言指令。
        当``language``未设置（为``None``或为空）时，该操作不执行，由模型自行决定响应语言。
        在YAML文件中或通过聊天API设置语言代码（例如``"en"``/``"zh"``）后，可通过一个追加钩子将所有AgenticNode的输出语言固定为该语言。   """
        language_raw = getattr(self.agent_config, "language", None)
        if not language_raw or not str(language_raw).strip():
            return base_prompt
        language_code = str(language_raw).strip()
        try:
            language_section = get_prompt_manager(agent_config=self.agent_config).render_template(
                template_name="response_language",
                version=None,
                language_code=language_code,
                language_name=_resolve_language_name(language_code),
            )
        except Exception as e:
            logger.warning(f"Failed to render response_language template: {e}")
            return base_prompt
        if language_section and language_section.strip():
            base_prompt = base_prompt + "\n\n" + language_section
        return base_prompt

    def _inject_memory_context(self, base_prompt: str, override_node_name: Optional[str] = None) -> str:
        """将记忆上下文注入系统提示词。

    注入规则：
        - 当传入``override_node_name``（反馈链路场景）：无条件执行注入，目标为该节点的记忆目录。反馈功能通过该机制挂载调用方的记忆，即便调用方本身默认未开启记忆功能。
        - 其他情况：仅当``self.memory_enabled``为真时才执行注入。内置子智能体（gen_sql、gen_report等）默认关闭记忆，以此保证提示词内容聚焦；``chat``以及自定义子智能体默认开启记忆。

    参数：
        base_prompt：用于追加记忆上下文的原始提示词。
        override_node_name：传入该参数时，将以此节点名称查询记忆，而非调用``self.get_node_name()``。支持注入其他节点的记忆（例如反馈节点注入其调用方的记忆）。        """
        from dataengineer.utils.memory_loader import get_memory_dir, load_memory_context

        if override_node_name:
            node_name = override_node_name
        else:
            if not self.memory_enabled:
                return base_prompt
            node_name = self.get_node_name()

        try:
            workspace_root = self._resolve_workspace_root()

            memory_content = load_memory_context(workspace_root, node_name)
            memory_dir = get_memory_dir(workspace_root, node_name)

            memory_section = get_prompt_manager(agent_config=self.agent_config).render_template(
                template_name="memory_context",
                version=None,
                has_memory=True,
                memory_content=memory_content,
                memory_dir=memory_dir,
            )

            if memory_section.strip():
                base_prompt = base_prompt + "\n\n" + memory_section
        except Exception as e:
            logger.warning(f"Failed to inject memory context for node '{node_name}': {e}")
        return base_prompt

    def _load_agents_md(self) -> str:
        """从当前工作目录加载 AGENTS.md 作为项目上下文。

返回前200行内容，并用<project_context>标签包裹。
如果文件不存在则返回空字符串——不具备该文件，所有功能也可正常运行。  """
        import os

        agents_md_path = os.path.join(os.getcwd(), "AGENTS.md")
        if not os.path.exists(agents_md_path):
            return ""

        try:
            with open(agents_md_path, encoding="utf-8") as f:
                lines = f.readlines()
            if not lines:
                return ""
            # Keep first 200 lines to stay within reasonable context budget
            max_lines = 200
            content = "".join(lines[:max_lines])
            if len(lines) > max_lines:
                content += f"\n... ({len(lines) - max_lines} more lines, see AGENTS.md for full content)"
            return f"<project_context>\n{content}\n</project_context>"
        except Exception as e:
            logger.debug(f"Failed to load AGENTS.md: {e}")
            return ""

    def _generate_session_id(self) -> str:
        """Generate a unique session ID."""
        return f"{self.get_node_name()}_session_{str(uuid.uuid4())[:8]}"

    def _get_or_create_session(self) -> tuple[AdvancedSQLiteSession, Optional[str]]:
        """
       获取或创建该节点的会话。

        返回值：
            由（会话，摘要）组成的元组。由于压缩操作会将摘要直接持久化保存至会话历史，摘要字段当前始终为 None；
            保留该返回类型是为了兼容现有会解析两个返回值的调用位置。
                          """
        if self._session is None:
            if self.session_id is None:
                self.session_id = self._generate_session_id()
                logger.info(f"Generated new session ID: {self.session_id}")

            if self.model:
                if self.ephemeral:
                    # In-memory session for sub-agents — no SQLite persistence
                    self._session = AdvancedSQLiteSession(
                        session_id=self.session_id,
                        db_path=":memory:",
                        create_tables=True,
                    )
                    logger.debug(f"Created ephemeral in-memory session: {self.session_id}")
                else:
                    self._session = self.model.create_session(self.session_id)
                    logger.debug(f"Created session: {self.session_id}")

        return self._session, None

    async def _count_session_tokens(self) -> int:
        """
        估算当前上下文窗口的令牌使用量。

    返回最近一次执行操作中上次API调用的输入令牌数，该数值代表上下文窗口内实际的会话规模。
    若获取失败，则回退使用会话用量表中最后一轮的总令牌数。

    返回值：
        估算得到的上下文窗口令牌使用量"""
        # 主要操作：从最近的根助手动作中获取 last_call_input_tokens。
        # 限定为根层级动作（深度 == 0），避免来自子智能体的子级/工具调用
        # 混入父会话的上下文预估结果。
        for action in reversed(self.actions):
            # Stop at the last root-level user message to scope to the current turn
            if action.role == ActionRole.USER and action.depth == 0:
                break
            if (
                action.role == ActionRole.ASSISTANT
                and action.depth == 0
                and isinstance(action.output, dict)
                and isinstance(action.output.get("usage"), dict)
            ):
                usage = action.output["usage"]
                last_call = usage.get("last_call_input_tokens", 0)
                if last_call > 0:
                    return last_call
                # Fallback within action: use input_tokens (still per-turn, not cumulative sum)
                input_tokens = usage.get("input_tokens", 0)
                if input_tokens > 0:
                    return input_tokens
                break

        # Fallback: get the latest turn's total_tokens from turn_usage table
        if self._session and hasattr(self._session, "get_turn_usage"):
            try:
                turn_usage = await self._session.get_turn_usage()
                if turn_usage:
                    # turn_usage is a list of per-turn records; use the last one
                    last_turn = turn_usage[-1] if isinstance(turn_usage, list) else turn_usage
                    if isinstance(last_turn, dict):
                        return last_turn.get("total_tokens", 0)
            except Exception as e:
                logger.debug(f"Failed to get turn usage for token counting: {e}")

        return 0

    async def _manual_compact(self) -> dict:
        """
        通过总结对话历史手动压缩会话。

        生成当前会话的大语言模型摘要，清空该会话的历史记录，随后将一组`用户标记 + 助手摘要`写回**同一个会话**，让后续的大语言模型请求以及界面历史读取操作，将该摘要视作新的可见对话轮次。会话ID以及对应的数据库文件会予以保留，不会创建新会话。

    返回：
        包含成功状态、摘要内容以及摘要令牌数的字典      """
        if self.ephemeral:
            # Ephemeral in-memory sessions don't need compaction — just reset
            self._session = None
            self.session_id = None
            logger.debug("Skipped compaction for ephemeral session")
            return {"success": False, "summary": "", "summary_token": 0}

        try:
            model = self.model
        except Exception as exc:
            logger.warning("Cannot compact: model resolution failed: %s", exc)
            return {"success": False, "summary": "", "summary_token": 0}
        if not model:
            logger.warning("Cannot compact: no model available")
            return {"success": False, "summary": "", "summary_token": 0}

        # 仅已知会话ID时，延迟实例化SQLite会话。
        # 该情况发生在调用.resume之后，resume会设置self.session_id，但
        # 在首次执行调用前，self._session仍为None。
        if self._session is None and self.session_id:
            self._get_or_create_session()

        if not self._session:
            logger.warning("Cannot compact: no session available")
            return {"success": False, "summary": "", "summary_token": 0}

        try:
            logger.info(f"Starting manual compacting for session {self.session_id}")

            # 1. Generate summary using LLM with existing session
            summarization_prompt = (
                "Summarize our conversation up to this point. The summary should be a concise yet comprehensive "
                "overview of all key topics, questions, answers, and important details discussed. This summary "
                "will replace the current chat history to conserve tokens, so it must capture everything "
                "essential to understand the context and continue our conversation effectively as if no "
                "information was lost."
            )

            try:
                result = await self.model.generate_with_tools(
                    prompt=summarization_prompt,
                    session=self._session,
                    max_turns=1,
                    temperature=0.3,
                    max_tokens=2000,
                    agent_name=self.get_node_name(),
                )
                summary = result.get("content", "")
                summary_token = result.get("usage", {}).get("output_tokens", 0)
                logger.debug(f"Generated summary: {len(summary)} characters, {summary_token} tokens")
            except Exception as e:
                logger.error(f"Failed to generate summary with LLM: {e}")
                return {"success": False, "summary": "", "summary_token": 0}

            # 2. Persist summary back into the session: clear the existing history
            #    and append a user/assistant pair so the summary becomes the new
            #    visible turn. Subsequent LLM requests will pick it up as context
            #    via the OpenAI Agents SDK session, and UI history reads will
            #    surface the summary instead of an empty session.
            try:
                await self._session.clear_session()
                await self._session.add_items(
                    [
                        {
                            "type": "message",
                            "role": "user",
                            "content": "[Previous conversation was compacted to save context. Summary below.]",
                        },
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": summary}],
                        },
                    ]
                )
            except Exception as persist_err:
                logger.error(f"Failed to persist compact summary: {persist_err}")
                return {"success": False, "summary": "", "summary_token": 0}

            logger.info(
                f"Manual compacting completed. Session {self.session_id} cleared and "
                f"summary persisted ({len(summary)} chars, {summary_token} output tokens)"
            )
            return {"success": True, "summary": summary, "summary_token": summary_token}

        except Exception as e:
            logger.error(f"Manual compacting failed: {e}")
            return {"success": False, "summary": "", "summary_token": 0}

    async def _auto_compact(self) -> bool:
        """
        Automatically compact when session approaches token limit (~90%).

        Returns:
            True if compacting was triggered and successful, False otherwise
        """
        try:
            model = self.model
        except Exception:
            return False
        if not model or not self.context_length:
            return False

        try:
            current_tokens = await self._count_session_tokens()

            if current_tokens > (self.context_length * 0.9):
                logger.info(f"Auto-compacting triggered: {current_tokens}/{self.context_length} tokens")
                try:
                    result = await self._manual_compact()
                    return result.get("success", False)
                except Exception as e:
                    logger.error(f"Auto-compact manual compaction failed: {e}")
                    return False

            return False

        except Exception as e:
            logger.error(f"Auto-compact check failed: {e}")
            return False

    def _parse_node_config(self, agent_config: Optional[AgentConfig], node_name: str) -> dict:
        """
        从agent.yml中解析节点配置。

        参数：
            agent_config：智能体配置
            node_name：节点配置的名称

        返回：
            包含节点配置的字典        """
        if not agent_config or not hasattr(agent_config, "agentic_nodes"):
            return {}

        nodes_config = agent_config.agentic_nodes
        if node_name not in nodes_config:
            logger.debug(f"Node configuration '{node_name}' not found in agent.yml, using default configuration")
            return {}

        node_config = nodes_config[node_name]

        # Extract configuration attributes
        config = {}

        # Basic node config attributes
        if isinstance(node_config, dict):
            config["model"] = node_config.get("model")
        elif hasattr(node_config, "model"):
            config["model"] = node_config.model

        # Check direct attributes on node_config
        direct_attributes = [
            "system_prompt",
            "agent_description",
            "prompt_version",
            "prompt_language",
            "tools",
            "mcp",
            "skills",  # AgentSkills pattern filter (e.g., "sql-*, data-*")
            "permissions",  # Node-specific permission overrides
            "hooks",
            "rules",
            "max_turns",
            "workspace_root",
            "scoped_context",
            "scoped_kb_path",
            "adapter_type",
            "semantic_adapter",
            "sql_file_threshold",
            "sql_preview_lines",
            "bi_platform",
            "scheduler_service",
            "subagents",
        ]
        for attr in direct_attributes:
            # Handle both dict and object access patterns
            if attr not in config:
                value = None
                if isinstance(node_config, dict):
                    value = node_config.get(attr)
                elif hasattr(node_config, attr):
                    value = getattr(node_config, attr)

                if value is not None:
                    config[attr] = value

        # Normalize rules: convert dict items to strings (YAML parsing issue workaround)
        if "rules" in config and isinstance(config["rules"], list):
            normalized_rules = []
            for rule in config["rules"]:
                if isinstance(rule, dict):
                    # Convert dict to string format "key: value"
                    rule_str = ", ".join(f"{k}: {v}" for k, v in rule.items())
                    normalized_rules.append(rule_str)
                else:
                    normalized_rules.append(str(rule))
            config["rules"] = normalized_rules

        logger.info(f"Parsed node configuration for '{node_name}': {config}")
        return config

    def _setup_permission_manager(self) -> None:
        """
        初始化工具、MCP以及技能的统一权限管理器。

        该权限管理器读取 agent.yml 中的全局配置与节点专属覆盖配置，通过允许、拒绝、询问三个级别管控对工具/MCP/技能的访问权限。        """
        if not self.agent_config or not hasattr(self.agent_config, "permissions_config"):
            return

        permissions_config = self.agent_config.permissions_config
        if not permissions_config:
            return

        try:
            from dataengineer.tools.permission.permission_manager import PermissionManager

            # Get node-specific permission overrides from node_config
            node_permissions = self.node_config.get("permissions", {})

            self.permission_manager = PermissionManager(
                global_config=permissions_config,
                node_overrides={self.get_node_name(): node_permissions} if node_permissions else {},
            )
            # Forward existing callback to permission manager
            if self._permission_callback:
                self.permission_manager.set_permission_callback(self._permission_callback)
            logger.debug(f"Permission manager initialized for node '{self.get_node_name()}'")

        except Exception as e:
            logger.exception("Failed to setup permission manager")
            raise DataEngineerException(
                code=ErrorCode.COMMON_CONFIG_ERROR,
                message_args={"config_error": f"Permission manager init failed: {e}"},
            ) from e

    def _setup_skill_manager(self) -> None:
        """
        从智能体配置初始化技能管理器。

        该技能管理器负责协调智能体技能集成中的技能发现、权限校验
        以及内容加载工作。       """
        if not self.agent_config or not hasattr(self.agent_config, "skills_config"):
            return

        skills_config = self.agent_config.skills_config
        if not skills_config:
            return

        try:
            from dataengineer.tools.skill_tools.skill_manager import SkillManager

            self.skill_manager = SkillManager(
                config=skills_config,
                permission_manager=self.permission_manager,
            )
            logger.debug(
                f"Skill manager initialized for node '{self.get_node_name()}' "
                f"with {self.skill_manager.get_skill_count()} skills"
            )

        except Exception as e:
            logger.error(f"Failed to setup skill manager: {e}")

    def _setup_skill_func_tools(self) -> None:
        """
            当在智能节点（agentic_nodes）中显式配置时，初始化技能功能工具。

    仅当节点配置（node_config）中显式设置了`skills`才会生效。
    对话智能节点（ChatAgenticNode）会在自身的`setup_tools()`方法中覆盖技能初始化逻辑，因此该逻辑主要服务于其他智能节点子类（生成报告、生成指标等）。

    如果技能管理器尚未创建（例如 agent.yml 中不存在全局`skills:`配置段），
    则使用默认的技能配置（SkillConfig）创建一个实例，行为与对话智能节点保持一致。

    注意：此处仅创建技能功能工具实例（self.skill_func_tool）。
    实际工具会通过`_ensure_skill_tools_in_tools()`延迟注入到 self.tools，
    该方法由`_get_system_prompt()`调用。这样可以避免子类的`setup_tools()`
    在初始化完成后将 self.tools 重置为空列表所引发的时序问题。        """
        skill_patterns_str = self.node_config.get("skills")
        if skill_patterns_str is None:
            # Fall back to the subclass-declared defaults so built-in subagents
            # work out of the box. An explicit empty string in yml opts out.
            skill_patterns_str = type(self).DEFAULT_SKILLS
            if skill_patterns_str:
                # Persist the resolved pattern so <available_skills> filtering
                # and any downstream reader sees the same value.
                self.node_config["skills"] = skill_patterns_str
        if not skill_patterns_str:
            return

        try:
            # Create skill_manager with defaults if not already initialized
            # (e.g. when agent.yml has no global 'skills:' section)
            if not self.skill_manager:
                from dataengineer.tools.skill_tools.skill_manager import SkillManager

                self.skill_manager = SkillManager(
                    permission_manager=self.permission_manager,
                )
                logger.info(
                    f"Created default SkillManager for node '{self.get_node_name()}' "
                    f"with {self.skill_manager.get_skill_count()} skills"
                )

            from dataengineer.tools.skill_tools.skill_func_tool import SkillFuncTool

            self.skill_func_tool = SkillFuncTool(
                manager=self.skill_manager,
                node_name=self.get_node_name(),
                node_class=self.get_node_class_name(),
                authoring_mode=self.SKILL_AUTHORING_MODE,
            )
            logger.info(
                f"Skill func tools activated for node '{self.get_node_name()}' with pattern '{skill_patterns_str}'"
            )
        except Exception as e:
            logger.error(f"Failed to setup skill func tools: {e}")

    @staticmethod
    def _merge_skill_patterns(existing_skills: Any, injected_skills: List[str]) -> str:
        """将运行时注入的技能模式合并到用户的配置列表中。

    具备平台感知能力的子智能体（``scheduler``、``gen_dashboard`` 等）需要
    基于配置追加 ``{platform}-*`` 技能，同时不能覆盖用户在 yml 文件中的 ``skills:`` 配置项。该辅助函数合并这两处来源数据，
    进行去重，并返回标准的逗号分隔字符串，供 ``_setup_skill_func_tools`` 使用。

    参数：
        existing_skills：``node_config["skills"]`` 的值，可以是逗号分隔字符串、模式列表，或是 ``None``。
        injected_skills：子类需要确保启用的技能名称。

    返回值：
        逗号分隔的模式字符串，注入的技能追加在用户定义的模式之后，且已去除重复项（保留首次出现的内容）。       """
        merged_patterns: List[str] = []

        if isinstance(existing_skills, str):
            merged_patterns.extend([pattern.strip() for pattern in existing_skills.split(",") if pattern.strip()])
        elif isinstance(existing_skills, list):
            merged_patterns.extend(
                [pattern.strip() for pattern in existing_skills if isinstance(pattern, str) and pattern.strip()]
            )

        for skill in injected_skills:
            if skill not in merged_patterns:
                merged_patterns.append(skill)

        return ", ".join(merged_patterns)

    def _setup_ask_user_tool(self):
        """配置询问用户工具，使智能体能够提出澄清问题。

        创建由该节点的交互代理提供支持的AskUserTool。
        子类在其``setup_tools()``方法中调用该方法；工具会
        被自动追加至``self.tools``。
        """
        try:
            from dataengineer.tools.func_tool.ask_user_tools import AskUserTool

            broker = self._get_or_create_broker()
            self.ask_user_tool = AskUserTool(broker=broker)
            if self.tools is not None:
                self.tools.extend(self.ask_user_tool.available_tools())
            logger.debug("Setup ask_user tool")
        except Exception as e:
            logger.error(f"Failed to setup ask_user tool: {e}")
            self.ask_user_tool = None

    def _setup_sub_agent_task_tool(self):
        """基于子智能体配置或节点默认设置，初始化子智能体任务工具。
        当``is_subagent``为True（由子智能体任务工具创建的节点）时会跳过该操作，
        以此强制严格的两级深度——子智能体节点不会拥有自身的任务工具。"""
        if self._is_subagent:
            return

        from dataengineer.schemas.agent_models import SubAgentConfig

        subagents_str = self.node_config.get("subagents")
        if subagents_str is None:
            subagents_str = self.DEFAULT_SUBAGENTS

        parsed = SubAgentConfig(subagents=subagents_str).subagent_list
        if not parsed:
            return  # Empty = no task tool

        if parsed == ["*"]:
            allowed = None  # None = SubAgentTaskTool discovers all types
        else:
            allowed = parsed

        try:
            from dataengineer.tools.func_tool.sub_agent_task_tool import SubAgentTaskTool

            self.sub_agent_task_tool = SubAgentTaskTool(
                agent_config=self.agent_config,
                allowed_subagents=allowed,
                parent_node_name=self.get_node_name(),
            )
            self.sub_agent_task_tool.set_action_bus(self.action_bus)
            self.sub_agent_task_tool.set_interaction_broker(self.interaction_broker)
            self.sub_agent_task_tool.set_parent_node(self)
        except Exception as e:
            logger.error(f"Failed to setup SubAgent task tool: {e}")
            self.sub_agent_task_tool = None

    def _ensure_skill_tools_in_tools(self) -> None:
        """
            确保技能功能工具存在于 self.tools 中。

    采用延迟调用方式（由 _get_system_prompt 触发），以此规避时序问题：该问题表现为基类的 __init__ 执行完毕后，子类的 setup_tools() 会将 self.tools 重置为空列表。

    具备幂等性——可多次安全调用。
        """
        if not self.skill_func_tool:
            return

        skill_tool_names = {t.name for t in self.skill_func_tool.available_tools()}
        existing_names = {t.name for t in (self.tools or [])}

        if skill_tool_names.issubset(existing_names):
            return  # Already added

        if self.tools is None:
            self.tools = []
        self.tools.extend(self.skill_func_tool.available_tools())
        logger.info(
            f"Skill tools injected into node '{self.get_node_name()}': "
            f"{[t.name for t in self.skill_func_tool.available_tools()]}"
        )

    def set_permission_callback(self, callback: Callable[[str, str, Dict[str, Any]], Awaitable[bool]]) -> None:
        """
        设置ASK权限提示的回调函数。

    该回调会在工具/技能执行前需要用户确认时被调用（ASK权限等级）。

    参数：
        callback：异步函数(tool_category, tool_name, context) -> 布尔值
                用户批准则返回True，否则返回False      """
        self._permission_callback = callback
        # Forward to permission manager if it exists
        if self.permission_manager:
            self.permission_manager.set_permission_callback(callback)
        logger.debug(f"Permission callback set for node '{self.get_node_name()}'")

    def _get_available_skills_context(self) -> str:
        """
            生成用于系统提示注入的<available_skills>XML上下文。

    返回列出大语言模型可通过load_skill工具使用的技能的XML代码块。
    拥有DENY权限的技能会被过滤。

    返回值：
        用于系统提示注入的XML字符串，无技能时返回空字符串  """
        if not self.skill_manager:
            return ""

        # Get skill patterns from node config (e.g., "sql-*, data-*")
        skill_patterns_str = self.node_config.get("skills", "")
        skill_patterns = None
        if skill_patterns_str:
            skill_patterns = self.skill_manager.parse_skill_patterns(skill_patterns_str)

        return self.skill_manager.generate_available_skills_xml(
            node_name=self.get_node_name(),
            patterns=skill_patterns,
            node_class=self.get_node_class_name(),
        )

    def _get_tool_category(self, tool_name: str) -> str:
        """
       根据工具名称确定工具类别，用于权限校验。

        参数：
            tool_name：工具的名称

        返回值：
            工具类别字符串："db_tools"、"mcp"、"skills" 或 "tools" """
        # Check for skill-related tools
        if tool_name == "load_skill" or tool_name.startswith("skill_"):
            return "skills"

        # Check for database tools
        if tool_name.startswith("db_") or tool_name in [
            "list_tables",
            "describe_table",
            "execute_ddl",
            "execute_write",
            "transfer_query_result",
            "execute_sql",
            "get_sample_data",
        ]:
            return "db_tools"

        # Check for MCP tools (usually have mcp_ prefix or are in mcp_servers)
        mcp_tool_names = set()
        for server_name in self.mcp_servers.keys():
            mcp_tool_names.add(f"{server_name}_")
        for mcp_prefix in mcp_tool_names:
            if tool_name.startswith(mcp_prefix):
                return "mcp"

        # Default to generic tools category
        return "tools"

    def setup_input(self, workflow: "Workflow") -> Dict:
        """
            从工作流上下文为智能代理节点设置输入。

    默认实现会从工作流上下文中提取通用字段，并填充到输入对象。子类可重写该方法以实现自定义逻辑。

    参数：
        workflow：包含上下文与任务的工作流实例

    返回值：
        包含执行成功状态与消息的字典 """
        if self.input is None:
            self.input = BaseInput()

        # Populate common fields from workflow context if input has these attributes
        if hasattr(self.input, "catalog"):
            self.input.catalog = workflow.task.catalog_name
        if hasattr(self.input, "database"):
            self.input.database = workflow.task.database_name
        if hasattr(self.input, "db_schema"):
            self.input.db_schema = workflow.task.schema_name
        if hasattr(self.input, "schemas"):
            self.input.schemas = workflow.context.table_schemas
        if hasattr(self.input, "metrics"):
            self.input.metrics = workflow.context.metrics

        return {"success": True, "message": f"Agentic node {self.type} input prepared"}

    def update_context(self, workflow: "Workflow") -> Dict:
        """
        用智能节点的结果更新工作流上下文。

        默认实现会在存在SQL结果时将其存储。
        子类可重写该方法以实现自定义上下文更新逻辑。

        参数：
            workflow：待更新的工作流实例

        返回值：
            包含成功状态与消息的字典      """
        if not self.result:
            return {"success": False, "message": "No result to update context"}

        result = self.result

        # Store SQL generation results if present
        if hasattr(result, "sql") and result.sql:
            from dataengineer.schemas.node_models import SQLContext

            new_record = SQLContext(
                sql_query=result.sql,
                explanation=getattr(result, "response", "") or getattr(result, "explanation", ""),
            )
            workflow.context.sql_contexts.append(new_record)

        return {"success": True, "message": "Agentic node context updated"}

    def execute(self) -> BaseResult:
        """
            用于智能体节点的同步执行包装器。

    智能体节点本身为异步类型，因此本包装器对异步方法进行封装，以提供节点基类所需的同步执行接口。

    返回：
        包含执行结果的BaseResult对象    """
        action_history_manager = ActionHistoryManager()

        async def _run_async():
            final_action = None
            async for action in self.execute_stream(action_history_manager):
                if action.status == ActionStatus.SUCCESS:
                    final_action = action
            return final_action

        try:
            # Get the final action from streaming execution
            final_action = asyncio.run(_run_async())

            # Extract result from final action output
            if final_action and final_action.output:
                output_data = final_action.output
                if isinstance(output_data, dict):
                    # Try to determine the result class from the subclass
                    result_class = self._get_result_class()
                    if result_class:
                        try:
                            self.result = result_class.model_validate(output_data)
                        except Exception as e:
                            logger.warning(f"Failed to validate result as {result_class.__name__}: {e}")
                            # Fallback: create a generic BaseResult
                            self.result = BaseResult(
                                success=output_data.get("success", True),
                                error=output_data.get("error"),
                            )
                    else:
                        # No specific result class, create generic BaseResult
                        self.result = BaseResult(
                            success=output_data.get("success", True),
                            error=output_data.get("error"),
                        )
                else:
                    # Output is already a BaseResult instance
                    self.result = output_data

            if not self.result:
                self.result = BaseResult(success=False, error="No result from execution")

            return self.result

        except Exception as e:
            logger.error(f"Agentic node execution error: {e}")
            self.result = BaseResult(success=False, error=str(e))
            return self.result

    def _get_result_class(self):
        """
        获取此节点类型对应的结果类。

    子类可重写该方法，以返回自身专用的结果类。
    默认实现会尝试依据通用命名规则进行推断。

    返回：
        结果类；若无法确定则返回 None"""
        # Try to import and return the appropriate result class
        class_name = self.__class__.__name__

        # Map node class names to result class names
        result_class_map = {
            "ChatAgenticNode": "ChatNodeResult",
            "GenSQLAgenticNode": "GenSQLNodeResult",
            "CompareAgenticNode": "CompareResult",
            "ExploreAgenticNode": "ExploreNodeResult",
        }

        result_class_name = result_class_map.get(class_name)
        if not result_class_name:
            return None

        try:
            # Try to import the result class from corresponding schema module
            if class_name == "ChatAgenticNode":
                from dataengineer.schemas.chat_agentic_node_models import ChatNodeResult

                return ChatNodeResult
            elif class_name == "GenSQLAgenticNode":
                from dataengineer.schemas.gen_sql_agentic_node_models import GenSQLNodeResult

                return GenSQLNodeResult
            elif class_name == "CompareAgenticNode":
                from dataengineer.schemas.compare_node_models import CompareResult

                return CompareResult
            elif class_name == "ExploreAgenticNode":
                from dataengineer.schemas.explore_agentic_node_models import ExploreNodeResult

                return ExploreNodeResult
        except ImportError as e:
            logger.debug(f"Could not import result class {result_class_name}: {e}")
            return None

        return None

    @abstractmethod
    async def execute_stream(
        self, action_history_manager: Optional[ActionHistoryManager] = None
    ) -> AsyncGenerator[ActionHistory, None]:
        """
        执行支持流式输出的智能体节点。

    该方法应由子类实现，用于提供具体业务逻辑，同时复用通用会话与工具管理能力。

    输入应从 `self.input` 获取，而非通过入参传入。

    参数：
        action_history_manager: 可选，用于跟踪的动作历史管理器

    生成返回：
        ActionHistory: 执行过程中的进度更新信息"""

    def _get_or_create_broker(self) -> "InteractionBroker":
        """
    获取或创建该节点的交互代理。

    重置该代理的 asyncio.Queue，使其绑定到当前事件循环。
    这一步是必要的，因为每次调用 asyncio.run() 都会创建一个新的事件循环，
    而 asyncio.Queue 在创建时就会完成绑定。如果不执行该重置操作，
    在多次调用 asyncio.run() 时复用同一个节点将会报错：
    “队列已绑定至其他事件循环”。

    返回：
        该节点对应的 InteractionBroker 实例"""
        self.interaction_broker.reset_queue()
        return self.interaction_broker

    async def execute_stream_with_interactions(
        self, action_history_manager: Optional[ActionHistoryManager] = None
    ) -> AsyncGenerator[ActionHistory, None]:
        """
    启用交互支持执行，将执行流与代理中介以及所有工具动作通道（例如子智能体任务动作）进行合并。

    当UI组件需要处理来自钩子的交互时，应当调用本方法，而非调用execute_stream()。

    可通过self.interrupt_controller实现优雅中断。发生中断时，会产出一个“interrupted”动作，并干净地终止执行。

    参数：
        action_history_manager：可选参数，用于追踪的动作历史管理器

    产出：
        ActionHistory：执行过程中的进度更新，包含交互动作以及工具子动作。"""
        self.interrupt_controller.reset()
        self.action_bus.reset()
        broker = self._get_or_create_broker()

        action_stream = self.execute_stream(action_history_manager)
        try:
            async for action in self.action_bus.merge(
                action_stream,
                broker.fetch(),
                on_primary_done=broker.close,
            ):
                self.interrupt_controller.check()
                yield action
        except ExecutionInterrupted:
            logger.info("Execution interrupted by user")
            yield ActionHistory.create_action(
                role=ActionRole.ASSISTANT,
                action_type="interrupted",
                messages="Execution interrupted. You can continue with additional information.",
                input_data={},
                status=ActionStatus.SUCCESS,
            )

    def clear_session(self) -> None:
        """Clear the current session."""
        if self.ephemeral:
            self._session = None
            logger.debug(f"Cleared ephemeral session: {self.session_id}")
            return
        if self.model and self.session_id:
            self.model.clear_session(self.session_id)
            self._session = None
            logger.info(f"Cleared session: {self.session_id}")

    def delete_session(self) -> None:
        """Delete the current session completely."""
        if self.ephemeral:
            self._session = None
            self.session_id = None
            logger.debug("Deleted ephemeral session")
            return
        if self.model and self.session_id:
            self.model.delete_session(self.session_id)
            self._session = None
            self.session_id = None
            logger.info("Deleted session")

    async def get_session_info(self) -> Dict[str, Any]:
        """
        Get information about the current session.

        Returns:
            Dictionary with session information
        """
        if not self.session_id:
            return {"session_id": None, "active": False}

        current_tokens = await self._count_session_tokens()

        return {
            "session_id": self.session_id,
            "active": self._session is not None,
            "token_count": current_tokens,
            "action_count": len(self.actions),
            "context_usage_ratio": current_tokens / self.context_length if self.context_length else 0,
            "context_remaining": self.context_length - current_tokens if self.context_length else 0,
            "context_length": self.context_length,
        }

    async def get_last_turn_usage(self) -> Optional[TokenUsage]:
        """Get token usage from the last assistant action that contains usage data."""
        from dataengineer.schemas.token_usage import TokenUsage as _TokenUsage

        for action in reversed(self.actions):
            # Stop at the last root-level user message to scope to the current turn
            if action.role == ActionRole.USER and action.depth == 0:
                break
            if (
                action.role == ActionRole.ASSISTANT
                and action.depth == 0
                and isinstance(action.output, dict)
                and isinstance(action.output.get("usage"), dict)
            ):
                usage_dict = action.output["usage"]
                return _TokenUsage.from_usage_dict(
                    usage_dict,
                    session_total_tokens=usage_dict.get("last_call_input_tokens", 0)
                    or usage_dict.get("input_tokens", 0),
                    context_length=self.context_length or 0,
                )
        return None

    def _resolve_workspace_root(self) -> str:
        """
       优先解析工作区根目录，优先级顺序：节点专属的``workspace_root`` >
       从``agent_config.project_root``（其默认值为启动时的当前工作目录）。

        若存在``~``符号，则将其展开为用户主目录。       """
        import os

        node_workspace_root = self.node_config.get("workspace_root")
        if node_workspace_root:
            workspace_root = node_workspace_root
            logger.debug(f"Using node-specific workspace_root: {workspace_root}")
        elif self.agent_config and hasattr(self.agent_config, "project_root"):
            workspace_root = self.agent_config.project_root
            logger.debug(f"Using project_root as workspace_root: {workspace_root}")
        else:
            workspace_root = os.getcwd()
            logger.debug(f"Using current directory as workspace_root: {workspace_root}")

        expanded_path = os.path.expanduser(workspace_root)
        if expanded_path != workspace_root:
            logger.debug(f"Expanded workspace_root from '{workspace_root}' to '{expanded_path}'")
        return expanded_path

    def _resolve_filesystem_strict(self) -> bool:
        """解析该节点文件系统工具的``strict``标志。
    读取``self.agent_config.filesystem_strict``（进程级默认值由应用程序接口/网关引导程序设置，或通过``agent.filesystem.strict`` /
      ``--filesystem-strict``命令行标志设置）。命令行模式下该值保持未设置状态，因此外部访问将回退至代理提示行为。      """
        if self.agent_config is None:
            return False
        return bool(self.agent_config.filesystem_strict)

    def _make_filesystem_tool(self, **kwargs):
        """构造一个内置该节点标识的``FilesystemFuncTool``。
        所有生产环境调用点均通过该辅助方法处理，因此``root_path``统一为``_resolve_workspace_root()``，
        ``current_node``与``get_node_name()``保持一致。路径策略模块需要这两项入参，才能将``.dataengineer/memory/{current_node}/**``判定为仅对该节点生效的白名单子目录。``strict``标志由``agent_config.filesystem_strict``解析得到，由此API/网关可以选择关闭交互式的外部提示弹窗。    """
        from dataengineer.tools.func_tool import FilesystemFuncTool

        root_path = kwargs.pop("root_path", None) or self._resolve_workspace_root()
        dataengineer_home = kwargs.pop("dataengineer_home", None)
        if dataengineer_home is None and self.agent_config is not None:
            path_manager = getattr(self.agent_config, "path_manager", None)
            if path_manager is not None:
                try:
                    dataengineer_home = str(path_manager.dataengineer_home)
                except Exception:
                    dataengineer_home = None
        strict = kwargs.pop("strict", None)
        if strict is None:
            strict = self._resolve_filesystem_strict()
        return FilesystemFuncTool(
            root_path=root_path,
            current_node=kwargs.pop("current_node", None) or self.get_node_name(),
            dataengineer_home=dataengineer_home,
            strict=strict,
            **kwargs,
        )

    def _make_filesystem_policy(self):
        """构建用于实例化``PermissionHooks``的:class:`FilesystemPolicy`。
        当该节点不存在``agent_config``，或是无法解析路径管理器时，返回``None``，因此调用方可将该策略作为可选启用项，
        并回退至重构前的类别级行为。"""
        if not self.agent_config:
            return None
        path_manager = getattr(self.agent_config, "path_manager", None)
        if path_manager is None:
            return None
        try:
            from pathlib import Path as _Path

            from dataengineer.tools.permission.permission_hooks import FilesystemPolicy

            return FilesystemPolicy(
                root_path=_Path(self._resolve_workspace_root()).resolve(strict=False),
                current_node=self.get_node_name(),
                dataengineer_home=_Path(path_manager.dataengineer_home),
                strict=self._resolve_filesystem_strict(),
            )
        except Exception as e:
            logger.debug(f"Failed to build FilesystemPolicy: {e}")
            return None
