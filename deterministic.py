import re

def get_deterministic_response(
    prompt: str,
    *,
    enabled: bool,
    responses: list[dict],
) -> str | None:
    if not enabled:
        return None

    normalized_prompt = prompt.strip().lower()
    if not normalized_prompt:
        return None

    for response in responses:
        patterns = response.get("patterns", [])
        reply = response.get("response", "")
        if reply and any(
            re.search(rf"\b{re.escape(pattern.lower())}\b", normalized_prompt)
            for pattern in patterns
        ):
            return reply

    return None
