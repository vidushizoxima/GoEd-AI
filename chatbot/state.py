from dataclasses import dataclass
from typing import TypedDict


@dataclass
class AgentState:
    prompt: str = None


class AgentContext(TypedDict):
    session_id: str