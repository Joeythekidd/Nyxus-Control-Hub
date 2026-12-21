"""Structured domain exceptions for nyxus-board."""

from __future__ import annotations

from typing import Any


class BoardError(Exception):
    """Base error with stable machine-readable code for CLI, socket, and MCP."""

    code: str = "BOARD_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.details:
            payload["details"] = self.details
        return payload


class NotFoundError(BoardError):
    code = "NOT_FOUND"


class ConflictError(BoardError):
    code = "CONFLICT"


class ValidationError(BoardError):
    code = "VALIDATION_ERROR"


class PermissionDeniedError(BoardError):
    code = "PERMISSION_DENIED"


class OwnerTTYRequiredError(PermissionDeniedError):
    code = "OWNER_TTY_REQUIRED"


class HeadLeaseError(PermissionDeniedError):
    code = "HEAD_LEASE_ERROR"


class StateTransitionError(ConflictError):
    code = "INVALID_STATE_TRANSITION"


class GateViolationError(PermissionDeniedError):
    code = "GATE_VIOLATION"


class LockViolationError(PermissionDeniedError):
    code = "LOCK_VIOLATION"


class DeletionBlockedError(LockViolationError):
    code = "DELETION_BLOCKED"


class StrikeLockoutError(PermissionDeniedError):
    code = "STRIKE_LOCKOUT"


class SpecialistViolationError(PermissionDeniedError):
    code = "SPECIALIST_VIOLATION"


class StderrSuppressionError(ValidationError):
    code = "STDERR_SUPPRESSED"


class TransportError(BoardError):
    code = "TRANSPORT_ERROR"


class DependencyError(ValidationError):
    """A task's depends_on list is invalid (unknown id, other project, self, cycle, superseded)."""

    code = "DEPENDENCY_ERROR"


class TaskStagedError(StateTransitionError):
    """The task is still STAGED: its dependencies have not all LANDED yet."""

    code = "TASK_STAGED"


class LanePausedError(PermissionDeniedError):
    """The Owner paused this lane: nothing is handed out until it is resumed."""

    code = "LANE_PAUSED"
