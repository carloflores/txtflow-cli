"""TxtFlow CLI and MCP stdio server for single, approved SMS sends and status checks."""

from .client import TxtFlowClient, doctor_from_env
from .config import TxtFlowConfig, load_config
from .errors import (
    ApiError,
    ConfigError,
    IdempotencyConflictError,
    NetworkError,
    RequestTimeoutError,
    ResponseError,
    RetryExhaustedError,
    TxtFlowError,
    ValidationError,
)
from .models import Message, SendResult, WaitResult

__version__ = "0.1.0"

__all__ = [
    "ApiError",
    "ConfigError",
    "IdempotencyConflictError",
    "Message",
    "NetworkError",
    "RequestTimeoutError",
    "ResponseError",
    "RetryExhaustedError",
    "SendResult",
    "TxtFlowClient",
    "TxtFlowConfig",
    "TxtFlowError",
    "ValidationError",
    "WaitResult",
    "__version__",
    "doctor_from_env",
    "load_config",
]
