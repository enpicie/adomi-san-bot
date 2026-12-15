import logging

import requests

import worker_discord_api as discord_api

logger = logging.getLogger()

DISCORD_MESSAGE_LIMIT = 2000
_TRUNCATION_MARKER = "\n…(message trimmed to fit Discord's limit)"


def _fit_to_discord_limit(content: str) -> str:
    """Trim content that Discord would reject outright, so the user still gets a reply."""
    if len(content) <= DISCORD_MESSAGE_LIMIT:
        return content
    logger.warning(f"[followup] trimming followup from {len(content)} to {DISCORD_MESSAGE_LIMIT} characters")
    return content[:DISCORD_MESSAGE_LIMIT - len(_TRUNCATION_MARKER)] + _TRUNCATION_MARKER


def send_followup(application_id: str, interaction_token: str, content: str, *, allowed_mentions: dict = None, flags: int = 0) -> bool:
    """POST a followup message to the Discord interaction webhook. Returns True if Discord accepted it."""
    url = f"{discord_api.DISCORD_API_BASE}/webhooks/{application_id}/{interaction_token}"
    payload = {"content": _fit_to_discord_limit(content)}
    if allowed_mentions is not None:
        payload["allowed_mentions"] = allowed_mentions
    if flags:
        payload["flags"] = flags
    resp = requests.post(url, json=payload, timeout=10)
    if resp.ok:
        logger.info(f"[followup] followup sent OK status={resp.status_code}")
    else:
        logger.error(f"[followup] followup failed status={resp.status_code} body={resp.text}")
    return resp.ok


def delete_loading_message(application_id: str, interaction_token: str) -> None:
    """Delete the command's original loading reply now that the result has been posted.

    Best-effort: the loading reply is ephemeral, so if this fails the caller is
    simply left with a stale loading line that only they can see.
    """
    url = f"{discord_api.DISCORD_API_BASE}/webhooks/{application_id}/{interaction_token}/messages/@original"
    try:
        resp = requests.delete(url, timeout=10)
    except requests.RequestException as e:
        logger.warning(f"[followup] loading message delete failed: {type(e).__name__}")
        return
    if resp.ok:
        logger.info(f"[followup] loading message deleted status={resp.status_code}")
    else:
        logger.warning(f"[followup] loading message delete failed status={resp.status_code} body={resp.text}")


def finish_interaction(application_id: str, interaction_token: str, content) -> None:
    """Post a deferred command's result, then clear its loading reply.

    :param content: The result text, or a dict of send_followup keyword arguments
                    (content, allowed_mentions, flags).
    """
    if isinstance(content, dict):
        sent = send_followup(application_id, interaction_token, **content)
    else:
        sent = send_followup(application_id, interaction_token, content)

    # Keep the loading reply if the result never arrived, so the caller is not left with nothing.
    if sent:
        delete_loading_message(application_id, interaction_token)
