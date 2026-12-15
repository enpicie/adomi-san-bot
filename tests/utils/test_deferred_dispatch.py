import json
import unittest
from unittest.mock import Mock

import commands.models.message_flags as message_flags
import utils.deferred_dispatch as deferred_dispatch


def _make_event():
    event = Mock()
    event.event_body = {"token": "interaction-token", "application_id": "app1"}
    return event


class TestDispatchWithLoadingMessage(unittest.TestCase):
    """Every deferred command answers through this one function."""

    def test_enqueues_the_command_with_its_interaction_body(self):
        aws = Mock()
        event = _make_event()

        deferred_dispatch.dispatch_with_loading_message("league-join", "Adding you...", event, aws)

        aws.deferred_worker_sqs_queue.send_message.assert_called_once()
        payload = json.loads(aws.deferred_worker_sqs_queue.send_message.call_args.kwargs["MessageBody"])
        self.assertEqual(payload["command_name"], "league-join")
        self.assertEqual(payload["event_body"], event.event_body)

    def test_loading_reply_carries_the_given_text(self):
        result = deferred_dispatch.dispatch_with_loading_message("league-join", "Adding you...", _make_event(), Mock())

        self.assertEqual(result.content, "⏳ Adding you...")

    def test_loading_reply_is_ephemeral_so_the_worker_can_clear_it_unseen(self):
        result = deferred_dispatch.dispatch_with_loading_message("league-join", "Adding you...", _make_event(), Mock())

        self.assertTrue(result.to_dict()["data"]["flags"] & message_flags.EPHEMERAL)


if __name__ == "__main__":
    unittest.main()
