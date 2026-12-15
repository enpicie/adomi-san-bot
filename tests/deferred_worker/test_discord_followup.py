# Env vars and the worker sys.path entry are set in tests/deferred_worker/__init__.py.
import unittest
from unittest.mock import patch

import requests

import discord_followup


class TestFinishInteraction(unittest.TestCase):
    """A deferred command ends with its result posted and its loading reply cleared."""

    def setUp(self):
        self.post = patch.object(discord_followup.requests, "post").start()
        self.delete = patch.object(discord_followup.requests, "delete").start()
        self.post.return_value.ok = True
        self.delete.return_value.ok = True
        self.addCleanup(patch.stopall)

    def test_posts_result_then_deletes_the_original_loading_reply(self):
        discord_followup.finish_interaction("app1", "token", "✅ done")

        self.assertEqual(self.post.call_args.kwargs["json"]["content"], "✅ done")
        self.delete.assert_called_once()
        self.assertTrue(self.delete.call_args.args[0].endswith("/webhooks/app1/token/messages/@original"))

    def test_dict_result_passes_mentions_and_flags_through(self):
        discord_followup.finish_interaction(
            "app1", "token", {"content": "hi", "allowed_mentions": {"parse": []}, "flags": 4096}
        )

        sent = self.post.call_args.kwargs["json"]
        self.assertEqual(sent, {"content": "hi", "allowed_mentions": {"parse": []}, "flags": 4096})
        self.delete.assert_called_once()

    def test_loading_reply_is_kept_when_the_result_could_not_be_posted(self):
        self.post.return_value.ok = False

        discord_followup.finish_interaction("app1", "token", "✅ done")

        self.delete.assert_not_called()

    def test_failed_delete_does_not_raise(self):
        self.delete.side_effect = requests.Timeout()

        discord_followup.finish_interaction("app1", "token", "✅ done")

    def test_rejected_delete_does_not_raise(self):
        self.delete.return_value.ok = False

        discord_followup.finish_interaction("app1", "token", "✅ done")


if __name__ == "__main__":
    unittest.main()
