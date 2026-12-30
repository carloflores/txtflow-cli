"""Safe, user-facing error types.

Error messages must never contain API keys or message bodies. Raw HTTP response
text and request payloads are deliberately not attached to these exceptions.
"""

from __future__ import annotations


class TxtFlowError(Exception):
    """Base class for errors that are safe to show to a user or MCP client."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


class ConfigError(TxtFlowError):
    """Missing or invalid environment configuration."""


class OnboardingError(TxtFlowError):
    """A safe CLI connect/disconnect flow failure."""


class ValidationError(TxtFlowError):
    """Invalid local input. No request was sent."""


class ApiError(TxtFlowError):
    """TxtFlow returned a non-success HTTP response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: str = "http_error",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.retry_after = retry_after


class RetryExhaustedError(ApiError):
    """A retryable HTTP response persisted through all bounded attempts."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: str,
        attempts: int,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            code=code,
            retry_after=retry_after,
        )
        self.attempts = attempts


class IdempotencyConflictError(ApiError):
    """A replay (HTTP 200) returned a message that does not match this request."""

    def __init__(self) -> None:
        super().__init__(
            "This idempotency key was already used for a different message. "
            "No new SMS was sent; do not reuse this key.",
            status_code=409,
            code="idempotency_key_mismatch",
        )


class RequestTimeoutError(TxtFlowError):
    """A request timed out after all bounded attempts."""

    def __init__(self, message: str, *, attempts: int = 1) -> None:
        super().__init__(message)
        self.attempts = attempts


class NetworkError(TxtFlowError):
    """The connection failed or was interrupted without a usable HTTP response."""


class ResponseError(TxtFlowError):
    """TxtFlow returned a response that does not match the documented contract."""
