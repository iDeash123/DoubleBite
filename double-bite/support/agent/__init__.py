from typing import Any

__all__ = [
    'SUPPORT_AGENT_TOOLS',
    'SYSTEM_PROMPT',
    'GeminiSupportAgent',
    'execute_agent_tool',
]


def __getattr__(name: str) -> Any:
    if name == 'GeminiSupportAgent':
        from .client import GeminiSupportAgent

        return GeminiSupportAgent
    if name == 'SYSTEM_PROMPT':
        from .prompts import SYSTEM_PROMPT

        return SYSTEM_PROMPT
    if name in ('SUPPORT_AGENT_TOOLS', 'execute_agent_tool'):
        from . import tools

        return getattr(tools, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
