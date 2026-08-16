from openai import APIConnectionError, APIError, APITimeoutError, AuthenticationError, RateLimitError

ERROR_TYPE_BY_EXCEPTION = (
    (RateLimitError, "rate_limit"),
    (APITimeoutError, "timeout"),
    (AuthenticationError, "auth"),
    (APIConnectionError, "connection"),
    (APIError, "provider"),
)


def classify_llm_error(error: Exception) -> str:
    for exception_class, error_type in ERROR_TYPE_BY_EXCEPTION:
        if isinstance(error, exception_class):
            return error_type

    return "generic"


def get_user_error_message(
    error: Exception,
    error_messages: dict[str, str],
) -> str:
    error_type = classify_llm_error(error)
    return error_messages.get(error_type) or error_messages["generic"]
