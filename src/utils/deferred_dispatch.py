"""Hand a slash command's work to the deferred worker Lambda.

Discord discards an interaction response that arrives later than 3 seconds. Any
command whose work can exceed that budget calls `dispatch_with_loading_message`:
it enqueues the real work and returns a loading reply only the caller can see.
The worker posts the result as a followup and then removes the loading reply,
so the channel shows a single message per command.
"""
import json
import time

from aws_services import AWSServices
from commands.models.discord_event import DiscordEvent
from commands.models.response_message import ResponseMessage

LOADING_PREFIX = "⏳ "


def dispatch(command_name: str, event: DiscordEvent, aws_services: AWSServices) -> None:
    """Enqueue a command's interaction payload for the deferred worker.

    :param command_name: Slash command name the worker dispatches on.
    :param event: The Discord interaction being deferred — its token is what the
                  worker posts the followup to, so the whole body is passed along.
    :param aws_services: Shared AWS service clients.
    """
    payload = json.dumps({
        "command_name": command_name,
        "event_body": event.event_body,
        "enqueued_at": time.time(),
    })
    aws_services.deferred_worker_sqs_queue.send_message(MessageBody=payload)
    print(f"[deferred] dispatched {command_name!r} to the deferred worker")


def dispatch_with_loading_message(
    command_name: str, loading_text: str, event: DiscordEvent, aws_services: AWSServices
) -> ResponseMessage:
    """Enqueue a command for the deferred worker and build its loading reply.

    Every deferred command answers through this so the loading reply is always
    ephemeral, which is what lets the worker delete it once the result is posted.

    :param command_name: Slash command name the worker dispatches on.
    :param loading_text: What the caller sees while waiting, e.g. "Reporting score...".
    :return: The ephemeral loading reply to return from the command handler.
    """
    dispatch(command_name, event, aws_services)
    return ResponseMessage(content=f"{LOADING_PREFIX}{loading_text}").with_ephemeral()
