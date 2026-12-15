import unittest
from unittest.mock import Mock, patch

import commands.models.message_flags as message_flags
import commands.startgg.startgg_commands as startgg_commands
from commands.models.response_message import ResponseMessage


class TestStartggConnect(unittest.TestCase):
    """Tests /startgg-connect: organizer-only, and the OAuth link is never shown to the channel."""

    def _event(self):
        event = Mock()
        event.get_server_id.return_value = "server-1"
        event.get_user_id.return_value = "user-1"
        event.get_channel_id.return_value = "channel-1"
        return event

    @patch("commands.startgg.startgg_commands.permissions_helper.verify_has_organizer_role")
    def test_non_organizer_is_rejected_and_no_oauth_state_is_written(self, mock_verify):
        rejection = ResponseMessage(content="organizers only")
        mock_verify.return_value = rejection
        aws_services = Mock()

        response = startgg_commands.startgg_connect(self._event(), aws_services)

        self.assertIs(response, rejection)
        aws_services.dynamodb_table.put_item.assert_not_called()

    @patch("commands.startgg.startgg_commands.constants")
    @patch("commands.startgg.startgg_commands.permissions_helper.verify_has_organizer_role")
    def test_oauth_link_reply_is_ephemeral(self, mock_verify, mock_constants):
        mock_verify.return_value = None
        mock_constants.STARTGG_OAUTH_CLIENT_ID = "client-id"
        mock_constants.STARTGG_OAUTH_REDIRECT_URI = "https://example.test/callback"

        response = startgg_commands.startgg_connect(self._event(), Mock())

        self.assertIn("start.gg/oauth/authorize", response.content)
        self.assertTrue(response.flags & message_flags.EPHEMERAL)
        self.assertTrue(response.to_dict()["data"]["flags"] & message_flags.EPHEMERAL)


if __name__ == "__main__":
    unittest.main()
