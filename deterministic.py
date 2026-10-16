from config import settings


def get_deterministic_response(prompt: str) -> str | None:
    if not settings.deterministic_enabled:
        return None

    normalized_prompt = " ".join(prompt.lower().split())
    if not normalized_prompt:
        return None

    for response in settings.deterministic_responses:
        patterns = response.get("patterns", [])
        reply = response.get("response", "")
        if reply and any(
            normalized_prompt == " ".join(str(pattern).lower().split())
            for pattern in patterns
        ):
            return reply

    return None
