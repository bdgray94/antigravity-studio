from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional

class BaseAgent(ABC):
    """
    Abstract Base Class for all agents in the Antigravity Studio.
    Provides a unified interface for agent lifecycle management, tool execution,
    and prompt construction.
    """

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.session_id: Optional[str] = None

    @abstractmethod
    def get_system_prompt(self) -> str:
        """Returns the system prompt defining the agent's persona and instructions."""
        pass

    @abstractmethod
    def get_tools(self) -> List[Dict[str, Any]]:
        """Returns a list of tool definitions available to this agent."""
        pass

    def run_turn(self, user_input: str, context: Dict[str, Any]) -> Dict[str, Any]:
        """
        The main entry point for an agent's turn. 
        Handles the high-level flow of receiving input, processing it, and returning a response.
        """
        # This will be implemented by subclasses or provide a default flow
        return self._execute_turn(user_input, context)

    @abstractmethod
    def _execute_turn(self, user_input: str, context: Dict[str, Any]) -> Dict[str, Any]:
        """
        Internal method to execute the core logic of a turn.
        Subclasses must implement this to define specific agent behavior.
        """
        pass

    def update_session(self, session_id: str):
        """Updates the current session ID for the agent."""
        self.session_id = session_id
