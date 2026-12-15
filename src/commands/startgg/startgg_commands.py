import secrets
import time

import constants
from aws_services import AWSServices
from commands.models.discord_event import DiscordEvent
from commands.models.response_message import ResponseMessage
import commands.event.startgg.startgg_api as startgg_api
import database.dynamodb_utils as db_helper
from database.models.oauth_state import OAuthState
import utils.deferred_dispatch as deferred_dispatch
import utils.message_helper as message_helper
import utils.permissions_helper as permissions_helper

_STARTGG_OAUTH_BASE_URL = "https://start.gg/oauth/authorize"

# Keeps the /startgg-notify-unlinked reply under Discord's 2000-character message limit.
UNLINKED_NAMES_CHAR_BUDGET = 1500


def startgg_connect(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Generates a start.gg OAuth link so an organizer can connect their account to this server."""
    error_message = permissions_helper.verify_has_organizer_role(event, aws_services)
    if error_message:
        return error_message

    client_id = constants.STARTGG_OAUTH_CLIENT_ID
    redirect_uri = constants.STARTGG_OAUTH_REDIRECT_URI
    if not client_id or not redirect_uri:
        return ResponseMessage(content="😔 start.gg OAuth is not configured for this bot. Contact the bot administrator.")

    nonce = secrets.token_urlsafe(32)
    server_id = event.get_server_id()
    discord_user_id = event.get_user_id()

    pk = f"{OAuthState.Keys.PK_PREFIX}{nonce}"
    print(f"[startgg] Writing OAuth state — PK={pk!r}, table={aws_services.dynamodb_table.name!r}, server_id={server_id!r}, discord_user_id={discord_user_id!r}")
    aws_services.dynamodb_table.put_item(Item={
        "PK": pk,
        "SK": OAuthState.Keys.SK,
        OAuthState.Keys.DISCORD_USER_ID: discord_user_id,
        OAuthState.Keys.SERVER_ID: server_id,
        OAuthState.Keys.CHANNEL_ID: event.get_channel_id(),
        OAuthState.Keys.EXPIRES_AT: int(time.time()) + OAuthState.Keys.TTL_SECONDS,
    })
    print(f"[startgg] OAuth state written successfully — PK={pk!r}")

    oauth_url = (
        f"{_STARTGG_OAUTH_BASE_URL}"
        f"?response_type=code"
        f"&client_id={client_id}"
        f"&scope=user.identity+tournament.manager+tournament.reporter"
        f"&redirect_uri={redirect_uri}"
        f"&state={nonce}"
    )

    return ResponseMessage(
        content=(
            f"🔗 Click this [start.gg OAuth Link]({oauth_url}) to connect your start.gg account to this server.\n\n"
            f"*This link expires in 10 minutes. Once authorized, scores can be reported via `/startgg-report-score`.*"
            " Only one organizer needs to connect their start.gg account to enable reporting in this server."
        )
    # Ephemeral: the link authorizes whoever clicks it, so only the organizer who asked may see it.
    ).with_suppressed_embeds().with_ephemeral()


def notify_unlinked(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Lists start.gg participants for an event who have not linked Discord on their profile. Organizer only."""
    error_message = permissions_helper.verify_has_organizer_role(event, aws_services)
    if error_message:
        return error_message

    server_id = event.get_server_id()
    event_id = event.get_command_input_value("event_name")

    event_data = db_helper.get_server_event_data_or_fail(server_id, event_id, aws_services.dynamodb_table)
    if isinstance(event_data, ResponseMessage):
        return event_data

    if not event_data.startgg_url:
        return ResponseMessage(content="❌ This event is not linked to a start.gg event.")

    try:
        startgg_event = startgg_api.query_startgg_event(event_data.startgg_url)
    except Exception as e:
        print(f"[startgg] notify_unlinked: error querying event: {e}")
        return ResponseMessage(content="❌ Failed to fetch participant data from start.gg. Check the event link and try again.")

    lines = []
    for participant in startgg_event.no_discord_participants:
        lines.append(f"- {participant.display_name}")

    if not lines:
        return ResponseMessage(content="✅ All start.gg participants have Discord linked on their profile.")

    return ResponseMessage(
        content=(
            f"⚠️ **{len(lines)} participant(s) do not have Discord linked on start.gg:**\n"
            + "\n".join(message_helper.cap_lines(lines, UNLINKED_NAMES_CHAR_BUDGET))
            + "\n\nTo link Discord: go to your start.gg profile → **Edit Profile** → **Connections** → connect Discord "
            "and ensure **Display on profile** is enabled."
            + "\nScore reporting requires start.gg and Discord to be linked correctly."
        )
    )


def report_score(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Dispatches a job to report a set result (or DQ) to start.gg.

    All of the work, including input validation, runs in jobs/deferred_worker/worker_startgg_report.py.
    """
    return deferred_dispatch.dispatch_with_loading_message(
        "startgg-report-score", "Reporting score...", event, aws_services
    )
