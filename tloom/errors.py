"""Domain errors returned by the orchestrator core."""

from __future__ import annotations


class CoreError(Exception):
    def __init__(self, message: str, code: str = "invalid", status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
