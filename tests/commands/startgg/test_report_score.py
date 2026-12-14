import json
import unittest
from unittest.mock import Mock

import commands.models.message_flags as message_flags
import commands.startgg.startgg_commands as startgg_commands


def _make_event():
    event = Mock()
    event.event_body = {"token": "interaction-token"}
    return event


class TestReportScoreCommand(unittest.TestCase):
    """The bot-side /startgg-report-score only hands off to the deferred worker.

    The report flow itself is tested in tests/deferred_worker/test_worker_startgg_report.py.
    """

    def test_dispatches_to_the_deferred_worker(self):
        aws = Mock()

        startgg_commands.report_score(_make_event(), aws)

        aws.deferred_worker_sqs_queue.send_message.assert_called_once()
        payload = json.loads(aws.deferred_worker_sqs_queue.send_message.call_args.kwargs["MessageBody"])
        self.assertEqual(payload["command_name"], "startgg-report-score")

    def test_loading_reply_is_ephemeral_so_the_channel_shows_one_message(self):
        result = startgg_commands.report_score(_make_event(), Mock())

        self.assertIn("Reporting score", result.content)
        self.assertTrue(result.flags & message_flags.EPHEMERAL)

    def test_does_no_lookups_before_dispatching(self):
        aws = Mock()

        startgg_commands.report_score(_make_event(), aws)

        aws.dynamodb_table.get_item.assert_not_called()


if __name__ == "__main__":
    unittest.main()
