from datetime import datetime, timezone as dt_timezone
from typing import Optional

import commands.event.event_helper as event_helper
import commands.event.startgg.startgg_api as startgg_api
import commands.event.timezone_helper as timezone_helper
import commands.schedule.schedule_helper as schedule_helper
import database.claims as claims
import database.dynamodb_utils as db_helper
import utils.deferred_dispatch as deferred_dispatch
import utils.message_helper as message_helper
import utils.permissions_helper as permissions_helper
import utils.queue_role_removal as queue_role_removal
from aws_services import AWSServices
from commands.event.event_helper import EventRecord
from commands.models.discord_event import DiscordEvent
from commands.models.response_message import ResponseMessage
from database.models.event_data import EventData

NO_PARTICIPANT_ROLE_WARNING = (
    "\n⚠️ No participant role is set for this event. "
    "Use `/event-update` or `/set-default-participant-role` to add one."
)

INVALID_STARTGG_LINK_MESSAGE = (
    "😖 Sorry! This start.gg event link is not valid. "
    "Make sure it is a link to an event in a tournament like this: "
    "https://www.start.gg/tournament/midweek-melting/event/mbaacc-double-elim"
)

INVALID_END_TIME_MESSAGE = (
    "😖 Sorry! I couldn't read that end time. "
    "Use the format `2026-03-19 21:30` (24-hour time) and pick a timezone from the list."
)

DEFAULT_EVENT_LOCATION = "Online"

# Keeps the whole reply under Discord's 2000-character message limit.
NO_DISCORD_NAMES_CHAR_BUDGET = 1100


def _duplicate_event_message(existing: EventData, update_command: str) -> str:
    """Explain that an identical event already exists instead of creating a second one."""
    return (
        f"⚠️ **{existing.event_name}** already exists on this server, so I didn't create a second one.\n"
        f"If a previous attempt looked like it failed, it actually went through. "
        f"Use `{update_command}` to change it, or `/event-delete` to remove it first."
    )


def _create_in_flight_message(event_name: str) -> str:
    """Explain that an identical create is already running in another invocation."""
    return (
        f"⏳ I'm already creating **{event_name}** right now — hang tight rather than running it again. "
        "Check the channel in a moment."
    )


def _build_register_description(event_url: str) -> str:
    """Builds the standard event description pointing at a start.gg registration link."""
    return f"Register here: {event_url}"


def _to_discord_ts(utc_iso: str) -> str:
    """Formats a UTC ISO 8601 string as a Discord timestamp, falling back to the raw string in backticks."""
    timestamp = message_helper.get_discord_timestamp(utc_iso)
    if timestamp is None:
        print(f"[event] Failed to parse timestamp {utc_iso!r}")
        return f"`{utc_iso}`"
    return timestamp


def _is_past_time(utc_iso: str) -> bool:
    """Returns True if the given UTC ISO 8601 time is before the current time."""
    try:
        dt = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
        return dt < datetime.now(dt_timezone.utc)
    except (ValueError, TypeError):
        print(f"[event] Failed to parse timestamp {utc_iso!r}")
        return False


def _shift_end_time(old_start_utc: Optional[str], old_end_utc: Optional[str], new_start_utc: str) -> Optional[str]:
    """Shift the end time forward by the same delta as the start, preserving the event's duration.

    start.gg only exposes a start time, so when an event is rescheduled there we keep the original
    duration by moving the stored end time by the same amount the start moved. Falls back to the
    original end time if either bound is missing or unparseable.
    """
    if not old_start_utc or not old_end_utc:
        return old_end_utc
    try:
        old_start = datetime.fromisoformat(old_start_utc.replace("Z", "+00:00"))
        old_end = datetime.fromisoformat(old_end_utc.replace("Z", "+00:00"))
        new_start = datetime.fromisoformat(new_start_utc.replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        print(f"[event] Failed to shift end time from start={old_start_utc!r} end={old_end_utc!r}")
        return old_end_utc
    new_end = new_start + (old_end - old_start)
    return new_end.strftime("%Y-%m-%dT%H:%M:%SZ")


def _sync_schedule_message(server_id: str, aws_services: AWSServices) -> None:
    """Rebuild the posted schedule message from DynamoDB after a refresh-driven reschedule.

    Best-effort: no-op if the server has no tracked schedule message. Mirrors the schedule sync
    that `/event-update` performs so a refresh-driven reschedule doesn't leave a stale timestamp.
    """
    server_config = db_helper.get_server_config_or_fail(server_id, aws_services.dynamodb_table)
    if isinstance(server_config, ResponseMessage):
        return
    schedule_helper.sync_schedule(server_id, server_config, aws_services.dynamodb_table)


def create_event(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Creates a Discord scheduled event from user input and persists it. Organizer only."""
    server_id = event.get_server_id()
    server_config = db_helper.get_server_config_or_fail(server_id, aws_services.dynamodb_table)
    if isinstance(server_config, ResponseMessage):
        return server_config
    error_message = permissions_helper.require_organizer_role(server_config, event)
    if error_message:
        return error_message

    participant_role = (
        event.get_command_input_value("participant_role")
        or server_config.default_participant_role
    )
    no_role_warning = NO_PARTICIPANT_ROLE_WARNING if not participant_role else ""

    timezone = event.get_command_input_value("timezone")

    event_name = event.get_command_input_value("event_name")
    start_time_utc = timezone_helper.to_utc_iso(event.get_command_input_value("start_time"), timezone)

    duplicate = event_helper.find_duplicate_event(
        server_id, aws_services.dynamodb_table, event_name=event_name, start_time_utc=start_time_utc
    )
    if duplicate:
        return ResponseMessage(content=_duplicate_event_message(duplicate, "/event-update"))
    identity = event_helper.build_event_identity(event_name, start_time_utc)
    if not claims.try_claim_event_create(server_id, identity, aws_services.dynamodb_table):
        return ResponseMessage(content=_create_in_flight_message(event_name))

    # The claim covers only this create's in-flight window. Released whether the
    # create succeeds or fails; after that, find_duplicate_event stops a repeat.
    try:
        # Checked again now the claim is held: closes the gap between another
        # invocation's put and its release, which the first check can miss.
        duplicate = event_helper.find_duplicate_event(
            server_id, aws_services.dynamodb_table, event_name=event_name, start_time_utc=start_time_utc
        )
        if duplicate:
            return ResponseMessage(content=_duplicate_event_message(duplicate, "/event-update"))
        event_helper.create_event_record(
            server_id=server_id,
            record=EventRecord(
                name=event_name,
                location=event.get_command_input_value("event_location"),
                start_time_utc=start_time_utc,
                end_time_utc=timezone_helper.to_utc_iso(event.get_command_input_value("end_time"), timezone),
                description=event.get_command_input_value("event_description"),
                participant_role=participant_role,
                should_post_reminder=server_config.should_always_remind or False
            ),
            table=aws_services.dynamodb_table
        )
    finally:
        claims.release_event_create_claim(server_id, identity, aws_services.dynamodb_table)

    schedule_helper.sync_schedule(server_id, server_config, aws_services.dynamodb_table)
    return ResponseMessage(content=f"Event '{event_name}' created successfully.{no_role_warning}")


def update_event(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Updates an existing event's details and returns a summary of the changes. Organizer only."""
    server_id = event.get_server_id()
    server_config = db_helper.get_server_config_or_fail(server_id, aws_services.dynamodb_table)
    if isinstance(server_config, ResponseMessage):
        return server_config
    error_message = permissions_helper.require_organizer_role(server_config, event)
    if error_message:
        return error_message

    event_id = event.get_command_input_value("event_name")

    event_data_result = db_helper.get_server_event_data_or_fail(server_id, event_id, aws_services.dynamodb_table)
    if isinstance(event_data_result, ResponseMessage):
        return event_data_result

    # Collect inputs — None means "not provided by user"
    new_name = event.get_command_input_value("new_name")
    location_input = event.get_command_input_value("event_location")
    timezone = event.get_command_input_value("timezone")
    start_time_input = event.get_command_input_value("start_time")
    end_time_input = event.get_command_input_value("end_time")
    participant_role_input = event.get_command_input_value("participant_role")

    if (start_time_input or end_time_input) and not timezone:
        return ResponseMessage(content="❌ A timezone is required when providing a start time or end time.")

    # Resolve final values — fall back to stored values for fields not provided
    name = new_name or event_data_result.event_name or event_id
    location = location_input or event_data_result.event_location
    new_start_time_utc = timezone_helper.to_utc_iso(start_time_input, timezone) if start_time_input else None
    end_time_utc = timezone_helper.to_utc_iso(end_time_input, timezone) if end_time_input else event_data_result.end_time
    # For updates, only change participant_role if explicitly provided — don't apply server default
    participant_role = participant_role_input if participant_role_input else event_data_result.participant_role

    # Detect past start time — warn but don't change it; proceed with other fields
    start_time_changed = new_start_time_utc is not None and new_start_time_utc != event_data_result.start_time
    start_time_in_past = start_time_changed and _is_past_time(new_start_time_utc)
    start_time_utc = (new_start_time_utc if start_time_changed and not start_time_in_past
                      else event_data_result.start_time)

    start_time_updated = event_helper.update_event_record(
        server_id=server_id,
        event_id=event_data_result.event_id or event_id,
        record=EventRecord(
            name=name,
            location=location,
            start_time_utc=start_time_utc,
            end_time_utc=end_time_utc,
            description=event.get_command_input_value("event_description"),
            participant_role=participant_role
        ),
        table=aws_services.dynamodb_table
    )

    if (new_name and new_name != event_data_result.event_name) or (start_time_changed and not start_time_in_past):
        # Rebuild from DynamoDB (already written above) rather than rewriting the
        # matching line: name matching cannot tell two same-named events apart.
        schedule_helper.sync_schedule(server_id, server_config, aws_services.dynamodb_table)

    # Build change summary — only report fields that were provided AND differ from stored
    changes = []
    if new_name and new_name != event_data_result.event_name:
        changes.append(f"📝 Name: `{event_data_result.event_name}` → `{new_name}`")
    if location_input and location_input != event_data_result.event_location:
        changes.append(f"📍 Location updated to `{location_input}`")
    if start_time_in_past:
        changes.append(f"⚠️ Start time not updated — {_to_discord_ts(new_start_time_utc)} is in the past")
    elif start_time_changed:
        if start_time_updated:
            changes.append(f"🕒 Start time updated to {_to_discord_ts(new_start_time_utc)}")
        else:
            changes.append("⚠️ Start time unchanged — event is already active on Discord")
    if end_time_input and end_time_utc != event_data_result.end_time:
        changes.append(f"🔚 End time updated to {_to_discord_ts(end_time_utc)}")
    if participant_role_input and participant_role_input != event_data_result.participant_role:
        changes.append("🎭 Participant role updated")

    no_role_warning = NO_PARTICIPANT_ROLE_WARNING if not participant_role else ""
    startgg_start_note = (
        "\nℹ️ This event is linked to start.gg — use `/event-refresh-startgg` to sync the start time from there."
        if event_data_result.startgg_url and start_time_input else ""
    )

    if not changes:
        return ResponseMessage(content=f"✅ Event updated (no changes detected).{no_role_warning}")

    change_summary = "\n".join(f"• {c}" for c in changes)
    return ResponseMessage(content=f"✅ Event updated:\n{change_summary}{startgg_start_note}{no_role_warning}")


def configure_event_reminder(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Configures the reminder announcement settings for an event. Organizer only."""
    server_id = event.get_server_id()
    server_config = db_helper.get_server_config_or_fail(server_id, aws_services.dynamodb_table)
    if isinstance(server_config, ResponseMessage):
        return server_config
    error_message = permissions_helper.require_organizer_role(server_config, event)
    if error_message:
        return error_message

    event_id = event.get_command_input_value("event_name")
    event_data_result = db_helper.get_server_event_data_or_fail(server_id, event_id, aws_services.dynamodb_table)
    if isinstance(event_data_result, ResponseMessage):
        return event_data_result

    send_reminder = event.get_command_input_value("send_reminder")
    announcement_role = event.get_command_input_value("announcement_role")
    announcement_channel = event.get_command_input_value("announcement_channel")

    update_expr = f"SET {EventData.Keys.SHOULD_POST_REMINDER} = :spr"
    expr_values = {":spr": send_reminder}

    if send_reminder:
        update_expr += f", {EventData.Keys.DID_POST_REMINDER} = :dpr"
        expr_values[":dpr"] = False

    if announcement_role is not None:
        update_expr += f", {EventData.Keys.REMINDER_ROLE_ID} = :role"
        expr_values[":role"] = announcement_role

    if announcement_channel is not None:
        update_expr += f", {EventData.Keys.REMINDER_CHANNEL_ID} = :ch"
        expr_values[":ch"] = announcement_channel

    aws_services.dynamodb_table.update_item(
        Key={"PK": db_helper.build_server_pk(server_id), "SK": EventData.Keys.SK_EVENT_PREFIX + (event_data_result.event_id or event_id)},
        UpdateExpression=update_expr,
        ExpressionAttributeValues=expr_values
    )

    reminder_label = "On" if send_reminder else "Off"
    role_note = f" Reminder will ping {message_helper.get_role_ping(announcement_role)}." if announcement_role else ""
    channel_note = f" Reminder will post in {message_helper.get_channel_mention(announcement_channel)}." if announcement_channel else ""
    return ResponseMessage(content=f"✅ Reminder for **{event_data_result.event_name}** set to **{reminder_label}**.{role_note}{channel_note}")


def delete_event(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Deletes an event from Discord and DynamoDB and removes it from the schedule. Organizer only."""
    error_message = permissions_helper.verify_has_organizer_role(event, aws_services)
    if error_message:
        return error_message

    server_id = event.get_server_id()
    server_config = db_helper.get_server_config_or_fail(server_id, aws_services.dynamodb_table)
    if isinstance(server_config, ResponseMessage):
        return server_config

    event_id = event.get_command_input_value("event_name")

    event_data_result = db_helper.get_server_event_data_or_fail(server_id, event_id, aws_services.dynamodb_table)
    if isinstance(event_data_result, ResponseMessage):
        return event_data_result

    # Queue participant role removals before deleting the record — once the record
    # is gone the scheduled cleanup can no longer recover who is holding the role.
    role_removal_note = ""
    if event_data_result.participant_role and event_data_result.checked_in:
        queue_role_removal.enqueue_remove_role_jobs(
            server_id=server_id,
            user_ids=list(event_data_result.checked_in.keys()),
            role_id=event_data_result.participant_role,
            sqs_queue=aws_services.remove_role_sqs_queue
        )
        role_removal_note = " Participant role removals have been queued 🫡"

    event_helper.delete_event_record(
        server_id=server_id,
        event_id=event_data_result.event_id or event_id,
        table=aws_services.dynamodb_table
    )

    # Rebuild from DynamoDB rather than deleting the matching schedule line:
    # when two events share a name, a text match removes both entries.
    schedule_helper.sync_schedule(server_id, server_config, aws_services.dynamodb_table)

    return ResponseMessage(content=f"Event deleted successfully.{role_removal_note}")


def create_event_startgg(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Creates an event from a start.gg link and imports its registered participants. Organizer only."""
    server_id = event.get_server_id()
    server_config = db_helper.get_server_config_or_fail(server_id, aws_services.dynamodb_table)
    if isinstance(server_config, ResponseMessage):
        return server_config
    error_message = permissions_helper.require_organizer_role(server_config, event)
    if error_message:
        return error_message

    event_url = event.get_command_input_value("event_link")
    if not startgg_api.is_valid_startgg_url(event_url):
        return ResponseMessage(content=INVALID_STARTGG_LINK_MESSAGE)

    # Parse the end time here even though the worker is what uses it: once the work
    # is queued, a bad value can only be reported as a followup minutes later.
    timezone = event.get_command_input_value("timezone")
    try:
        timezone_helper.to_utc_iso(event.get_command_input_value("end_time"), timezone)
    except (ValueError, TypeError, KeyError):
        return ResponseMessage(content=INVALID_END_TIME_MESSAGE)

    # Reject an obvious repeat before queueing. This cannot catch a create that is
    # still in flight — the worker claims the creation for that — but it gives the
    # organizer an immediate answer in the common case.
    duplicate = event_helper.find_duplicate_event(
        server_id, aws_services.dynamodb_table, startgg_url=event_url
    )
    if duplicate:
        return ResponseMessage(content=_duplicate_event_message(duplicate, "/event-update-startgg"))

    # Everything past this point queries start.gg (up to 20 pages at a 10s timeout
    # each) before it creates anything, which cannot fit in Discord's 3s deadline.
    return deferred_dispatch.dispatch_with_loading_message(
        "event-create-startgg", "Creating the event and importing participants from start.gg...", event, aws_services
    )


def update_event_startgg(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Links an event to a start.gg event and syncs its details and registrants. Organizer only."""
    server_id = event.get_server_id()
    server_config = db_helper.get_server_config_or_fail(server_id, aws_services.dynamodb_table)
    if isinstance(server_config, ResponseMessage):
        return server_config
    error_message = permissions_helper.require_organizer_role(server_config, event)
    if error_message:
        return error_message

    event_id = event.get_command_input_value("event_name")
    event_data_result = db_helper.get_server_event_data_or_fail(server_id, event_id, aws_services.dynamodb_table)
    if isinstance(event_data_result, ResponseMessage):
        return event_data_result

    event_url = event.get_command_input_value("event_link")
    if not event_url or not startgg_api.is_valid_startgg_url(event_url):
        return ResponseMessage(content=INVALID_STARTGG_LINK_MESSAGE)

    startgg_event = startgg_api.query_startgg_event(event_url)

    if not startgg_event.start_time_utc:
        return ResponseMessage(
            content="😔 Could not retrieve the start time from this start.gg event. "
                    "Please update the event manually with `/event-update`."
        )

    timezone = event.get_command_input_value("timezone")
    end_time_utc = timezone_helper.to_utc_iso(event.get_command_input_value("end_time"), timezone) or event_data_result.end_time

    # Resolve participant_role: input → existing event role only
    participant_role = (
        event.get_command_input_value("participant_role")
        or event_data_result.participant_role
    )
    no_role_warning = NO_PARTICIPANT_ROLE_WARNING if not participant_role else ""

    # Check if startgg's start time differs and is in the past — warn but don't block
    start_time_changed = startgg_event.start_time_utc != event_data_result.start_time
    start_time_in_past = start_time_changed and _is_past_time(startgg_event.start_time_utc)
    start_time_for_update = (event_data_result.start_time if start_time_in_past
                             else startgg_event.start_time_utc)

    resolved_event_id = event_data_result.event_id or event_id
    start_time_updated = event_helper.update_event_record(
        server_id=server_id,
        event_id=resolved_event_id,
        record=EventRecord(
            name=startgg_event.event_name,
            # StartggEvent.from_dict guarantees a non-empty location (defaults to "Online")
            location=startgg_event.location,
            start_time_utc=start_time_for_update,
            end_time_utc=end_time_utc,
            description=_build_register_description(event_url),
            participant_role=participant_role
        ),
        table=aws_services.dynamodb_table
    )

    total_count = len(startgg_event.participants) + len(startgg_event.no_discord_participants)
    no_discord_names = [p.display_name for p in startgg_event.no_discord_participants]

    all_participants_data = {p.user_id: p.to_dict() for p in startgg_event.participants}
    for p in startgg_event.no_discord_participants:
        all_participants_data[p.display_name] = p.to_dict()

    # Always write both URL and full registrants list
    aws_services.dynamodb_table.update_item(
        Key={"PK": db_helper.build_server_pk(server_id), "SK": EventData.Keys.SK_EVENT_PREFIX + resolved_event_id},
        UpdateExpression=f"SET {EventData.Keys.STARTGG_URL} = :startgg_url, {EventData.Keys.REGISTERED} = :startgg_registered",
        ExpressionAttributeValues={":startgg_url": event_url, ":startgg_registered": all_participants_data}
    )

    no_discord_report = _build_no_discord_report(no_discord_names)

    changes = []
    if start_time_in_past:
        changes.append(f"⚠️ Start time not updated — {_to_discord_ts(startgg_event.start_time_utc)} is in the past")
    elif start_time_changed:
        if start_time_updated:
            changes.append(f"🕒 Start time updated to {_to_discord_ts(startgg_event.start_time_utc)}")
        else:
            changes.append(f"⚠️ Start time in start.gg ({_to_discord_ts(startgg_event.start_time_utc)}) differs but could not be updated — event is already active on Discord")
    changes.append(f"👥 Registered list synced with {total_count} participant(s)")
    change_summary = "\n".join(f"• {c}" for c in changes)

    return ResponseMessage(
        content=f"✅ Event **{startgg_event.event_name}** updated from start.gg:\n{change_summary}{no_discord_report}{no_role_warning}"
    )


def event_refresh_startgg(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Refreshes an event's registrants (and start time) from its linked start.gg event. Organizer only."""
    error_message = permissions_helper.verify_has_organizer_role(event, aws_services)
    if error_message:
        return error_message

    server_id = event.get_server_id()
    event_id = event.get_command_input_value("event_name")

    event_data_result = db_helper.get_server_event_data_or_fail(server_id, event_id, aws_services.dynamodb_table)
    if isinstance(event_data_result, ResponseMessage):
        return event_data_result

    if not event_data_result.startgg_url:
        return ResponseMessage(
            content="😔 This event has no start.gg link. "
                    "Use `/event-update-startgg` to link a start.gg event first."
        )

    summary = refresh_event_from_startgg(server_id, event_id, event_data_result, aws_services)
    return ResponseMessage(content=summary)


def sync_registrants_from_startgg(server_id, event_id, event_data_result, aws_services):
    """Replace an event's registrant list with the current start.gg entrants and return the queried StartggEvent.

    Only the registrant list is touched. Always writes the list, even when it is empty.
    The caller must ensure the event has a start.gg link before calling.

    MIRROR: jobs/deferred_worker/event_commands.py sync_registrants_from_startgg
    """
    startgg_event = startgg_api.query_startgg_event(event_data_result.startgg_url)

    all_participants_data = {p.user_id: p.to_dict() for p in startgg_event.participants}
    for p in startgg_event.no_discord_participants:
        all_participants_data[p.display_name] = p.to_dict()

    aws_services.dynamodb_table.update_item(
        Key={"PK": db_helper.build_server_pk(server_id), "SK": EventData.Keys.SK_EVENT_PREFIX + (event_data_result.event_id or event_id)},
        UpdateExpression=f"SET {EventData.Keys.REGISTERED} = :startgg_registered",
        ExpressionAttributeValues={":startgg_registered": all_participants_data}
    )
    print(f"[event] Synced {len(all_participants_data)} registrant(s) from start.gg event_id={event_data_result.event_id or event_id} server={server_id}")
    return startgg_event


def refresh_event_from_startgg(server_id, event_id, event_data_result, aws_services) -> str:
    """Sync an event's registrant list (and start time) from start.gg and persist the changes.

    Writes the latest registrants to DynamoDB and updates the Discord event start time if it
    changed. Returns a human-readable summary of what changed. The caller must ensure the event
    has a start.gg link before calling.
    """
    startgg_event = sync_registrants_from_startgg(server_id, event_id, event_data_result, aws_services)
    total_count = len(startgg_event.participants) + len(startgg_event.no_discord_participants)
    no_discord_names = [p.display_name for p in startgg_event.no_discord_participants]

    changes = []

    if startgg_event.start_time_utc:
        start_time_changed = startgg_event.start_time_utc != event_data_result.start_time
        if start_time_changed:
            if _is_past_time(startgg_event.start_time_utc):
                changes.append(f"⚠️ Start time not updated — {_to_discord_ts(startgg_event.start_time_utc)} is in the past")
            else:
                resolved_event_id = event_data_result.event_id or event_id
                # Reschedule: shift the end forward by the same delta so the duration is preserved.
                new_end_time = _shift_end_time(
                    event_data_result.start_time, event_data_result.end_time, startgg_event.start_time_utc
                )
                start_time_updated = event_helper.update_event_record(
                    server_id=server_id,
                    event_id=resolved_event_id,
                    record=EventRecord(
                        name=event_data_result.event_name or event_id,
                        location=event_data_result.event_location or DEFAULT_EVENT_LOCATION,
                        start_time_utc=startgg_event.start_time_utc,
                        end_time_utc=new_end_time,
                        description=_build_register_description(event_data_result.startgg_url),
                        participant_role=event_data_result.participant_role
                    ),
                    table=aws_services.dynamodb_table
                )
                if start_time_updated:
                    changes.append(f"🕒 Start time updated to {_to_discord_ts(startgg_event.start_time_utc)}")
                    if new_end_time and new_end_time != event_data_result.end_time:
                        changes.append(f"🔚 End time shifted to {_to_discord_ts(new_end_time)} (duration preserved)")
                    _sync_schedule_message(server_id, aws_services)
                else:
                    changes.append(f"⚠️ Start time in start.gg ({_to_discord_ts(startgg_event.start_time_utc)}) differs but could not be updated — event is already active on Discord")

    changes.append(f"👥 Registered list updated with {total_count} participant(s)")

    no_discord_report = _build_no_discord_report(no_discord_names)
    change_summary = "\n".join(f"• {c}" for c in changes)

    return f"👍 Event refreshed from start.gg:\n{change_summary}{no_discord_report}"


def events_list(event: DiscordEvent, aws_services: AWSServices) -> ResponseMessage:
    """Lists all active events for the server. Organizer only."""
    error_message = permissions_helper.verify_has_organizer_role(event, aws_services)
    if error_message:
        return error_message

    server_id = event.get_server_id()
    events = db_helper.get_events_for_server(server_id, aws_services.dynamodb_table)

    if not events:
        return ResponseMessage(
            content="ℹ️ No events found for this server."
        )

    lines = ["📅 **Events:**"]
    for i, (name, _event_id) in enumerate(events, 1):
        lines.append(f"{i}. {name}")

    return ResponseMessage(content="\n".join(lines))


def _build_no_discord_report(no_discord_names: list) -> str:
    if not no_discord_names:
        return ""
    name_lines = message_helper.cap_lines([f"* {name}" for name in no_discord_names], NO_DISCORD_NAMES_CHAR_BUDGET)
    participant_list_markdown = "\n".join(name_lines)
    return (
        "\n**I found these start.gg users do not have Discord linked**\n"
        "---\n"
        f"{participant_list_markdown}\n"
        "\n*Please ensure the correct Discord account is linked and set to public on their start.gg profile.*"
    )
