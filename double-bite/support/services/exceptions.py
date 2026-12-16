from dataclasses import dataclass
from typing import Any

from support.models import ChatMessage, ChatSession, SupportTicket


class SupportDeskError(Exception):
    pass


class SessionNotFoundError(SupportDeskError):
    pass


class OperatorPermissionError(SupportDeskError):
    pass


class InvalidSessionStateError(SupportDeskError):
    pass


class SessionOwnershipConflictError(SupportDeskError):
    def __init__(self, message: str, *, owner: Any = None) -> None:
        super().__init__(message)
        self.owner = owner


class InvalidMessageError(SupportDeskError):
    pass


@dataclass(frozen=True)
class DeskActionResult:
    session: ChatSession
    ticket: SupportTicket | None = None
    system_message: ChatMessage | None = None
