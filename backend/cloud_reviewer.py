from backend.agent_base import BaseAgent
import logging
from typing import List, Any, Dict

logger = logging.getLogger(__name__)

class CloudReviewer(BaseAgent):
    """Agent for reviewing code and providing feedback."""

    def get_system_prompt(self) -> str:
        return "You are a helpful code reviewer..."

    def get_tools(self) -> List[Dict[str, Any]]:
        return []

    def _execute_turn(self, task_description: str) -> Any:
        logger.info(f"CloudReviewer executing: {task_description}")
        # Implementation logic here
        return {"status": "success", "message": "Review completed"}
