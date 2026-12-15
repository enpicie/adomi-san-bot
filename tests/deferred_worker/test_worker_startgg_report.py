# Env vars and the worker sys.path entry are set in tests/deferred_worker/__init__.py.
import unittest
from unittest.mock import Mock, patch

import requests

import db_helper
import event_commands
import worker_startgg_api
import worker_startgg_report


_STARTGG_URL = "https://www.start.gg/tournament/t/event/e"


def _event_body(**inputs):
    options = [{"name": k, "value": v} for k, v in inputs.items()]
    return {
        "guild_id": "server123",
        "application_id": "app1",
        "token": "interaction-token",
        "data": {"name": "startgg-report-score", "options": options},
        "member": {"user": {"id": "winner_user"}, "roles": []},
    }


def _report_body(score="2-1"):
    return _event_body(event_name="111", winner="winner_user", loser="loser_user", score=score)


def _player(user_id, entrant_id):
    return {"display_name": user_id.title(), "user_id": user_id, "source": "startgg", "external_id": entrant_id}


_WINNER = _player("winner_user", "entrant-w")
_LOSER = _player("loser_user", "entrant-l")


def _aws():
    services = Mock()
    services.dynamodb_table = Mock()
    return services


class TestParseScore(unittest.TestCase):
    """parse_score turns '<winner>-<loser>' strings into (int, int) or None."""

    def test_valid_score_returns_int_tuple(self):
        self.assertEqual(worker_startgg_report.parse_score("2-1"), (2, 1))

    def test_zero_winner_games_still_parses(self):
        self.assertEqual(worker_startgg_report.parse_score("0-3"), (0, 3))

    def test_multi_digit_scores_parse(self):
        self.assertEqual(worker_startgg_report.parse_score("10-8"), (10, 8))

    def test_whitespace_padded_score_is_stripped_and_parses(self):
        self.assertEqual(worker_startgg_report.parse_score("  2-1  "), (2, 1))

    def test_malformed_scores_return_none(self):
        for bad in ("2 - 1", "a-b", "", "2-1-3", "-1-2", "21", "dq", "DQ", "2-1 extra"):
            with self.subTest(score=bad):
                self.assertIsNone(worker_startgg_report.parse_score(bad))


class TestBuildSetGameData(unittest.TestCase):
    """build_set_game_data builds the start.gg gameData list for a reported set."""

    def test_winner_games_come_first_then_loser_games(self):
        data = worker_startgg_report.build_set_game_data(2, 1, "entrant-w", "entrant-l")
        self.assertEqual([g["winnerId"] for g in data], ["entrant-w", "entrant-w", "entrant-l"])

    def test_game_numbers_are_sequential_starting_at_one(self):
        data = worker_startgg_report.build_set_game_data(2, 1, "entrant-w", "entrant-l")
        self.assertEqual([g["gameNum"] for g in data], [1, 2, 3])

    def test_each_game_entry_has_exactly_winner_and_game_num_keys(self):
        for game in worker_startgg_report.build_set_game_data(1, 1, "entrant-w", "entrant-l"):
            self.assertEqual(set(game.keys()), {"winnerId", "gameNum"})

    def test_zero_zero_returns_empty_list(self):
        self.assertEqual(worker_startgg_report.build_set_game_data(0, 0, "entrant-w", "entrant-l"), [])


class _ReportFixture(unittest.TestCase):
    """Shared mocks for handle_startgg_report_score. Holds no tests itself."""

    def setUp(self):
        get_config = patch.object(db_helper, "get_server_config").start()
        get_config.return_value = {"oauth_token_startgg": "oauth-token"}
        self.get_config = get_config

        self.get_event = patch.object(db_helper, "get_event").start()
        self.set_registered({"winner_user": _WINNER, "loser_user": _LOSER})

        self.sync = patch.object(event_commands, "sync_registrants_from_startgg").start()
        self.find_set = patch.object(worker_startgg_api, "find_set_between_players").start()
        self.find_set.return_value = ("set_1", False)
        self.report_set = patch.object(worker_startgg_api, "report_set").start()
        self.addCleanup(patch.stopall)

    def set_registered(self, registered, startgg_url=_STARTGG_URL):
        self.get_event.return_value = {
            "event_id": "111", "event_name": "Bracket", "startgg_url": startgg_url, "registered": registered,
        }

    def run_report(self, score="2-1"):
        return worker_startgg_report.handle_startgg_report_score(_report_body(score), _aws())


class TestReportScore(_ReportFixture):
    def test_happy_path_reports_set_without_syncing(self):
        result = self.run_report()

        self.sync.assert_not_called()
        self.report_set.assert_called_once_with(
            "set_1", "entrant-w",
            [{"winnerId": "entrant-w", "gameNum": 1}, {"winnerId": "entrant-w", "gameNum": 2},
             {"winnerId": "entrant-l", "gameNum": 3}],
            "oauth-token", is_dq=False,
        )
        self.assertIn("Score reported on start.gg: <@winner_user> def. <@loser_user> (2-1)", result["content"])

    def test_success_reply_mentions_players_without_notifying_them(self):
        result = self.run_report()

        self.assertEqual(result["allowed_mentions"], {"parse": []})
        self.assertTrue(result["flags"])

    def test_dq_reports_with_no_game_data(self):
        result = self.run_report(score="DQ")

        self.report_set.assert_called_once_with("set_1", "entrant-w", [], "oauth-token", is_dq=True)
        self.assertIn("(<@loser_user> DQ)", result["content"])

    def test_invalid_score_format_returns_error_before_lookups(self):
        result = self.run_report(score="not-a-score")

        self.assertIn("Invalid score format", result)
        self.get_config.assert_not_called()

    def test_no_oauth_token_returns_auth_required_without_reporting(self):
        self.get_config.return_value = {"organizer_role": "role1"}

        result = self.run_report()

        self.assertIn("must be linked", result)
        self.report_set.assert_not_called()

    def test_unknown_event_returns_event_missing(self):
        self.get_event.return_value = None

        self.assertEqual(self.run_report(), db_helper.EVENT_MISSING)

    def test_event_without_startgg_link_is_rejected(self):
        self.set_registered({"winner_user": _WINNER, "loser_user": _LOSER}, startgg_url=None)

        result = self.run_report()

        self.assertIn("not linked to a start.gg event", result)
        self.find_set.assert_not_called()

    def test_no_open_set_found_returns_error_without_reporting(self):
        self.find_set.return_value = None

        result = self.run_report()

        self.assertIn("Could not find an open set", result)
        self.report_set.assert_not_called()

    def test_already_completed_set_is_not_reported_again(self):
        self.find_set.return_value = ("set_1", True)

        result = self.run_report()

        self.assertIn("already been reported", result)
        self.report_set.assert_not_called()


class TestReportScoreSyncOnMiss(_ReportFixture):
    """A player missing from the saved registrant list triggers one registrant sync."""

    def test_late_entrant_is_found_after_sync_and_score_is_reported(self):
        # The incident: the loser was added on start.gg after the last import.
        self.set_registered({"winner_user": _WINNER})
        self.sync.return_value = {"winner_user": _WINNER, "loser_user": _LOSER}

        result = self.run_report()

        self.sync.assert_called_once()
        self.assertEqual(self.sync.call_args.args[:3], ("server123", "111", _STARTGG_URL))
        self.report_set.assert_called_once()
        self.assertIn("Score reported on start.gg", result["content"])

    def test_player_without_entrant_id_also_triggers_sync(self):
        manual = {"display_name": "Loser", "user_id": "loser_user", "source": "manual"}
        self.set_registered({"winner_user": _WINNER, "loser_user": manual})
        self.sync.return_value = {"winner_user": _WINNER, "loser_user": _LOSER}

        self.run_report()

        self.sync.assert_called_once()
        self.report_set.assert_called_once()

    def test_still_missing_after_sync_returns_not_registered(self):
        self.set_registered({"winner_user": _WINNER})
        self.sync.return_value = {"winner_user": _WINNER}

        result = self.run_report()

        self.sync.assert_called_once()
        self.assertIn("is not registered for this event", result)
        self.assertIn("<@loser_user>", result)
        self.report_set.assert_not_called()

    def test_sync_failure_reports_startgg_unavailable(self):
        self.set_registered({})
        self.sync.side_effect = worker_startgg_api.StartggUnavailableError(worker_startgg_api.STARTGG_UNAVAILABLE_MESSAGE)

        self.assertEqual(self.run_report(), worker_startgg_api.STARTGG_UNAVAILABLE_MESSAGE)


class TestReportScoreStartggErrors(_ReportFixture):
    def test_expired_token_asks_for_reconnect(self):
        self.report_set.side_effect = worker_startgg_api.StartggAuthError()

        self.assertIn("expired or is no longer valid", self.run_report())

    def test_permission_error_names_the_wrong_account(self):
        self.report_set.side_effect = worker_startgg_api.StartggPermissionError()

        self.assertIn("does not have permission", self.run_report())

    def test_report_rejection_is_shown_to_the_user(self):
        self.report_set.side_effect = worker_startgg_api.StartggReportError("start.gg said no")

        self.assertEqual(self.run_report(), "❌ start.gg said no")

    def test_unreachable_startgg_is_not_a_generic_error(self):
        self.find_set.side_effect = worker_startgg_api.StartggUnavailableError(worker_startgg_api.STARTGG_UNAVAILABLE_MESSAGE)

        self.assertEqual(self.run_report(), worker_startgg_api.STARTGG_UNAVAILABLE_MESSAGE)


def _response(status=200, payload=None):
    response = Mock()
    response.status_code = status
    response.ok = status < 400
    response.json.return_value = payload or {}
    return response


def _set_node(set_id, entrant_ids, state=1, created_at=0):
    return {
        "id": set_id, "state": state, "createdAt": created_at,
        "slots": [{"entrant": {"id": eid} if eid else None} for eid in entrant_ids],
    }


@patch.object(worker_startgg_api, "_get_startgg_api_token", return_value="api-token")
class TestFindSetBetweenPlayers(unittest.TestCase):
    def _find(self, mock_post, nodes):
        mock_post.return_value = _response(payload={"data": {"event": {"sets": {"nodes": nodes}}}})
        return worker_startgg_api.find_set_between_players("tournament/t/event/e", ["1", "2"])

    @patch.object(worker_startgg_api, "_post_graphql")
    def test_returns_latest_set_containing_both_entrants(self, mock_post, _token):
        nodes = [
            _set_node(10, [1, 2], state=3, created_at=100),
            _set_node(11, [1, 2], state=1, created_at=200),
            _set_node(12, [1, 9], created_at=300),
        ]
        self.assertEqual(self._find(mock_post, nodes), ("11", False))

    @patch.object(worker_startgg_api, "_post_graphql")
    def test_completed_set_is_flagged(self, mock_post, _token):
        self.assertEqual(self._find(mock_post, [_set_node(10, [1, 2], state=3)]), ("10", True))

    @patch.object(worker_startgg_api, "_post_graphql")
    def test_no_matching_set_returns_none(self, mock_post, _token):
        self.assertIsNone(self._find(mock_post, [_set_node(10, [1, None])]))

    @patch.object(worker_startgg_api, "_post_graphql")
    def test_unknown_event_returns_none_instead_of_crashing(self, mock_post, _token):
        mock_post.return_value = _response(payload={"data": {"event": None}})
        self.assertIsNone(worker_startgg_api.find_set_between_players("tournament/t/event/e", ["1", "2"]))

    @patch.object(worker_startgg_api, "_post_graphql")
    def test_http_error_raises_unavailable(self, mock_post, _token):
        mock_post.return_value = _response(status=503)
        with self.assertRaises(worker_startgg_api.StartggUnavailableError):
            worker_startgg_api.find_set_between_players("tournament/t/event/e", ["1", "2"])

    @patch.object(worker_startgg_api, "_post_graphql", side_effect=requests.Timeout())
    def test_timeout_raises_unavailable(self, _mock_post, _token):
        with self.assertRaises(worker_startgg_api.StartggUnavailableError):
            worker_startgg_api.find_set_between_players("tournament/t/event/e", ["1", "2"])


class TestReportSet(unittest.TestCase):
    def _report(self, response):
        with patch.object(worker_startgg_api, "_post_graphql", return_value=response) as mock_post:
            worker_startgg_api.report_set("set_1", "entrant-w", [], "oauth-token")
        return mock_post

    def test_uses_the_servers_oauth_token(self):
        mock_post = self._report(_response(payload={"data": {"reportBracketSet": {"id": 1}}}))
        self.assertEqual(mock_post.call_args.args[2], {"Authorization": "Bearer oauth-token"})

    def test_401_raises_auth_error(self):
        with self.assertRaises(worker_startgg_api.StartggAuthError):
            self._report(_response(status=401))

    def test_server_error_raises_unavailable(self):
        with self.assertRaises(worker_startgg_api.StartggUnavailableError):
            self._report(_response(status=500))

    def test_permission_graphql_error_raises_permission_error(self):
        with self.assertRaises(worker_startgg_api.StartggPermissionError):
            self._report(_response(payload={"errors": [{"message": "You do not have permission to do that"}]}))

    def test_other_graphql_error_raises_report_error(self):
        with self.assertRaises(worker_startgg_api.StartggReportError):
            self._report(_response(payload={"errors": [{"message": "Set is locked"}]}))


class TestSyncRegistrantsFromStartgg(unittest.TestCase):
    @patch.object(event_commands.startgg_api, "query_startgg_event")
    def test_replaces_registered_with_linked_and_unlinked_entrants(self, mock_query):
        unlinked = {"display_name": "NoDiscord", "user_id": "no_id"}
        mock_query.return_value = {"participants": [_WINNER], "no_discord_participants": [unlinked]}
        table = Mock()

        registered = event_commands.sync_registrants_from_startgg("server123", "111", _STARTGG_URL, table)

        expected = {"winner_user": _WINNER, "NoDiscord": unlinked}
        self.assertEqual(registered, expected)
        table.update_item.assert_called_once_with(
            Key={"PK": "SERVER#server123", "SK": "EVENT#111"},
            UpdateExpression="SET registered = :startgg_registered",
            ExpressionAttributeValues={":startgg_registered": expected},
        )


class TestGetEvent(unittest.TestCase):
    def test_numeric_input_is_fetched_by_id(self):
        table = Mock()
        table.get_item.return_value = {"Item": {"event_id": "111"}}

        self.assertEqual(db_helper.get_event("server123", "111", table), {"event_id": "111"})
        table.get_item.assert_called_once_with(Key={"PK": "SERVER#server123", "SK": "EVENT#111"})
        table.query.assert_not_called()

    def test_display_name_is_resolved_to_its_event(self):
        table = Mock()
        table.query.return_value = {"Items": [
            {"event_id": "111", "event_name": "Other"},
            {"event_id": "222", "event_name": "Midweek Melting"},
        ]}

        self.assertEqual(db_helper.get_event("server123", "Midweek Melting", table)["event_id"], "222")

    def test_unknown_event_returns_none(self):
        table = Mock()
        table.query.return_value = {"Items": []}
        table.get_item.return_value = {}

        self.assertIsNone(db_helper.get_event("server123", "Nope", table))


if __name__ == "__main__":
    unittest.main()
