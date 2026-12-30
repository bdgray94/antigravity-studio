import logging
from typing import Dict, Type, List, Any
from backend.agent_base import BaseAgent
from backend.cloud_reviewer import CloudReviewer

logger = logging.getLogger(__name__)

class AgentRegistry:
    """Registry for different agent types."""
    _agents: Dict[str, Type[BaseAgent]] = {}

    @classmethod
    def register(cls, name: str):
        def wrapper(agent_cls: Type[BaseAgent]):
            cls._agents[name] = agent_cls
            return agent_cls
        return wrapper

    @classmethod
    def get_agent_class(cls, name: str) -> Type[BaseAgent]:
        if name not in cls._agents:
            raise ValueError(f"Agent '{name}' is not registered.")
        return cls._agents[name]

# Register agents
AgentRegistry.register("cloud_reviewer")(CloudReviewer)

class AgentService:
    """Service to manage and execute different types of agents."""
    
    def __init__(self, config: Any):
        self.config = config
        self.active_agents: Dict[str, BaseAgent] = {}

    def get_agent(self, agent_name: str, **kwargs) -> BaseAgent:
        """Factory method to instantiate an agent."""
        agent_class = AgentRegistry.get_agent_class(agent_name)
        agent_instance = agent_class(**kwargs)
        self.active_agents[agent_name] = agent_instance
        return agent_instance

    def execute_task(self, agent_name: str, task_description: str) -> Any:
        """Executes a task using the specified agent."""
        if agent_name not in self.active_agents:
            agent = self.get_agent(agent_name)
            self.active_agents[agent_name] = agent
        
        agent = self.active_agents[agent_name]
        logger.info(f"Executing task with {agent_name}...")
        return agent._execute_turn(task_description)

    def get_all_agents(self) -> List[BaseAgent]:
        """Returns all currently active agents."""
        return list(self.active_agents.values())

# Example usage (for testing/verification)
if __name__ == "__main__":
    # This part is for local testing and should be removed or guarded in production
    config = {}
    service = AgentService(config)
    # Example: service.execute_task("cloud_reviewer", "Review this code...")
