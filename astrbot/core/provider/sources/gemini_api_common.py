import os


def gemini_api_version() -> str | None:
    """Keep the Developer API on v1beta by default for preview models.

    Returns:
        The explicit API version override, the Developer API default, or None
        for an Enterprise (Vertex AI) deployment.
    """
    api_version = os.getenv("GOOGLE_GENAI_API_VERSION")
    if api_version:
        return api_version
    enterprise = os.getenv(
        "GOOGLE_GENAI_USE_ENTERPRISE", os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "")
    )
    if enterprise.lower() in {"true", "1"}:
        return None
    return "v1beta"
