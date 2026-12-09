# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
# See http://www.apache.org/licenses/LICENSE-2.0 for details.

from typing import AsyncGenerator, Dict, Optional

from dataengineer.agent.node import Node
from dataengineer.agent.workflow import Workflow
from dataengineer.schemas.action_history import ActionHistory, ActionHistoryManager
from dataengineer.schemas.base import BaseResult


class BeginNode(Node):
    def update_context(self, workflow: Workflow) -> Dict:
        pass

    def setup_input(self, workflow: Workflow) -> Dict:
        return {"success": True, "message": "Start node, no input needed"}

    def execute(self) -> BaseResult:
        pass

    async def execute_stream(
        self, action_history_manager: Optional[ActionHistoryManager] = None
    ) -> AsyncGenerator[ActionHistory, None]:
        """起始节点没有流式输出，仅为常规执行。"""
        # 起始节点不会产生任何动作
        self.execute()
        return
        yield  # 这让它成为一个生成器，但实际上永远不会产生返回值
