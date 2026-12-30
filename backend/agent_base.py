from abc import ABC, abstractmethod
from typing import List, Any, Dict

class BaseAgent(ABC):
    """Abstract Base Class for all agents."""

    def __init__(self, config: Dict[str, Any]):
        self.config = config

    @abstractmethod
    def get_system_prompt(self) -> str:
        """Returns the system prompt for this agent."""
        pass

    @abstractmethod
    def get_tools(self) -> List[Dict[str, Any]]:
        """Returns the list of tools available to this agent."""
        pass

    @abstractmethod
    def _execute_turn(self, task_description: str) -> Any:
        """Executes a single turn of the agent's logic."""
        pass
