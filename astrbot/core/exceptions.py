class AstrBotError(Exception):
    """Base exception for all AstrBot errors."""


class ProviderNotFoundError(AstrBotError):
    """Raised when a specified provider is not found."""


class EmptyModelOutputError(AstrBotError):
    """Raised when the model response contains no usable assistant output."""


class ProviderResponseError(AstrBotError):
    """Raised when an upstream provider returns a terminal error response."""


class LLMContentFilteredError(ProviderResponseError):
    """Raised when a provider blocks request or response content by policy.

    Callers must treat this as terminal for the provider that raised it: the
    request is never retried on the same provider, and the user-visible error
    never repeats the provider's raw moderation text.
    """


class LLMTransientError(AstrBotError):
    """Raised for provider failures that are safe to retry with backoff."""


class UnsupportedStructuredOutputError(AstrBotError):
    """Raised when a provider cannot map a native structured-output request."""


class ToolCallArgumentError(AstrBotError):
    """Raised when tool call arguments are malformed or truncated."""


class KnowledgeBaseUploadError(AstrBotError):
    """Raised when knowledge base upload fails with a user-facing message."""

    def __init__(
        self,
        *,
        stage: str,
        user_message: str,
        details: dict | None = None,
    ) -> None:
        super().__init__(user_message)
        self.stage = stage
        self.user_message = user_message
        self.details = details or {}

    def __str__(self) -> str:
        return self.user_message
