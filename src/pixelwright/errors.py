"""Errors shared by the runtime launcher and the MCP tools."""


class PixelwrightError(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}

    def result(self) -> dict:
        return {"ok": False, "error": {"code": self.code, "message": str(self), "details": self.details}}
