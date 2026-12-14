"""Deferred handler for `/startgg-report-score`.

All of the score-report work lives here: the bot Lambda only acknowledges the
command and enqueues it. Looking up the set and reporting it are two start.gg
calls, and a player who is not yet in the event's registrant list adds a
registrant sync on top, so none of it fits inside Discord's 3-second deadline.
"""
import logging
import re

import db_helper
import event_commands
import worker_startgg_api as startgg_api

logger = logging.getLogger()

_SCORE_PATTERN = re.compile(r"^(\d+)-(\d+)$")

_SUPPRESS_NOTIFICATIONS = 1 << 12

_OAUTH_TOKEN_KEY = "oauth_token_startgg"

_INVALID_SCORE_MSG = "Invalid score format. Use `<winner score>-<loser score>`, e.g. `2-1`, or `dq`."
_AUTH_REQUIRED_MSG = (
    "A start.gg organizer account must be linked to this server before scores can be reported. "
    "Contact an organizer to authenticate via `/startgg-connect`."
)
_AUTH_EXPIRED_MSG = (
    "The start.gg authentication for this server has expired or is no longer valid. "
    "Contact an organizer to re-authenticate via `/startgg-connect`."
)
_PERMISSION_MSG = (
    "❌ The connected start.gg account does not have permission to report scores for this tournament. "
    "The account must be an organizer or TO for the event on start.gg. "
    "Contact an organizer to re-authenticate via `/startgg-connect` using the correct account."
)
_NOT_LINKED_MSG = "This event is not linked to a start.gg event."


def _user_ping(user_id: str) -> str:
    """MIRROR: src/utils/message_helper.py get_user_ping."""
    return f"<@{user_id}>"


def _silent_reply(content: str) -> dict:
    """A followup payload whose mentions render but notify nobody."""
    return {
        "content": content,
        "allowed_mentions": {"parse": []},
        "flags": _SUPPRESS_NOTIFICATIONS,
    }


def parse_score(score_str: str) -> tuple[int, int] | None:
    """Parses a '<winner>-<loser>' score string into (winner_games, loser_games), or None if invalid."""
    score_match = _SCORE_PATTERN.match(score_str.strip())
    if not score_match:
        return None
    return int(score_match.group(1)), int(score_match.group(2))


def build_set_game_data(winner_games: int, loser_games: int, winner_entrant_id, loser_entrant_id) -> list[dict]:
    """Builds the per-game start.gg gameData list: the winner takes games 1..winner_games, the loser the rest."""
    game_data = []
    for game_num in range(1, winner_games + loser_games + 1):
        game_winner_id = winner_entrant_id if game_num <= winner_games else loser_entrant_id
        game_data.append({"winnerId": game_winner_id, "gameNum": game_num})
    return game_data


def _is_reportable(player_info: dict | None) -> bool:
    """True if the player is in the registrant list with a start.gg entrant ID."""
    return bool(player_info and player_info.get("external_id"))


def _unreportable_player_message(player_info: dict | None, player_name: str) -> str | None:
    """Returns an error message if the player is missing or has no start.gg entrant ID, else None."""
    if not player_info:
        return (
            f"**{player_name}** is not registered for this event. "
            "If they are registered on start.gg, they need to link their Discord account on their start.gg profile, "
            "then try reporting again."
        )
    if not player_info.get("external_id"):
        return (
            f"**{player_name}** does not have a start.gg entrant ID. "
            "Their Discord account is not linked on start.gg. "
            "Have them link their Discord on start.gg, then try reporting again."
        )
    return None


def handle_startgg_report_score(event_body: dict, aws_services) -> dict | str:
    """Report a set result (or DQ) between two registered players to start.gg."""
    table = aws_services.dynamodb_table
    server_id = event_body["guild_id"]
    event_ref = db_helper.get_command_input(event_body, "event_name")
    winner_id = db_helper.get_command_input(event_body, "winner")
    loser_id = db_helper.get_command_input(event_body, "loser")
    score_str = db_helper.get_command_input(event_body, "score") or ""

    is_dq = score_str.strip().lower() == "dq"
    winner_games = loser_games = 0
    if not is_dq:
        parsed_score = parse_score(score_str)
        if parsed_score is None:
            return _INVALID_SCORE_MSG
        winner_games, loser_games = parsed_score

    server_config = db_helper.get_server_config(server_id, table)
    if not server_config:
        return db_helper.SERVER_CONFIG_MISSING

    oauth_token = server_config.get(_OAUTH_TOKEN_KEY)
    if not oauth_token:
        return _AUTH_REQUIRED_MSG

    event_item = db_helper.get_event(server_id, event_ref, table)
    if not event_item:
        return db_helper.EVENT_MISSING

    event_id = event_item.get("event_id") or event_ref
    startgg_url = event_item.get("startgg_url")
    event_slug = startgg_api.extract_startgg_slug(startgg_url)
    if not event_slug:
        return _NOT_LINKED_MSG

    try:
        registered = event_item.get("registered") or {}

        # A player added on start.gg (or who linked Discord) after the last import is
        # not in the saved list yet. Sync once on a miss rather than on every report.
        if not (_is_reportable(registered.get(winner_id)) and _is_reportable(registered.get(loser_id))):
            logger.info(f"[startgg] Reported player not matched; syncing registrants event_id={event_id} server={server_id}")
            registered = event_commands.sync_registrants_from_startgg(
                server_id, event_id, startgg_url, table
            )

        winner_info = registered.get(winner_id)
        loser_info = registered.get(loser_id)
        winner_name = winner_info.get("display_name") if winner_info else _user_ping(winner_id)
        loser_name = loser_info.get("display_name") if loser_info else _user_ping(loser_id)

        player_error = (
            _unreportable_player_message(winner_info, winner_name)
            or _unreportable_player_message(loser_info, loser_name)
        )
        if player_error:
            return player_error

        winner_entrant_id = winner_info["external_id"]
        loser_entrant_id = loser_info["external_id"]

        found_set = startgg_api.find_set_between_players(event_slug, [winner_entrant_id, loser_entrant_id])
        if found_set is None:
            return (
                f"Could not find an open set between **{winner_name}** and **{loser_name}** on start.gg. "
                "The set may not have been called yet, or these players are not matched in the current bracket."
            )

        set_id, is_completed = found_set
        if is_completed:
            return (
                f"The set between **{winner_name}** and **{loser_name}** has already been reported on start.gg. "
                "No changes were made. Contact your organizer if there is an issue with the recorded result."
            )

        game_data = [] if is_dq else build_set_game_data(winner_games, loser_games, winner_entrant_id, loser_entrant_id)
        startgg_api.report_set(set_id, winner_entrant_id, game_data, oauth_token, is_dq=is_dq)
    except startgg_api.StartggAuthError:
        return _AUTH_EXPIRED_MSG
    except startgg_api.StartggPermissionError:
        return _PERMISSION_MSG
    except startgg_api.StartggReportError as e:
        return f"❌ {e}"
    except startgg_api.StartggUnavailableError as e:
        return str(e)

    logger.info(f"[startgg] Reported set_id={set_id} event_id={event_id} server={server_id}")
    result_str = f"{_user_ping(loser_id)} DQ" if is_dq else score_str.strip()
    return _silent_reply(
        f"Score reported on start.gg: {_user_ping(winner_id)} def. {_user_ping(loser_id)} ({result_str})"
    )
