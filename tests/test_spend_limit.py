"""Unit tests for spend_limit.py, with AWS clients mocked.

Run: python3 -m unittest discover -s tests
"""

import copy
import datetime as dt
import importlib.util
import json
import pathlib
import sys
import types
import unittest
from unittest.mock import Mock, patch

# The script imports boto3 at module level. Tests use a stub and mock its clients.
sys.modules.setdefault("boto3", types.ModuleType("boto3"))
_spec = importlib.util.spec_from_file_location(
    "spend_limit", pathlib.Path(__file__).resolve().parent.parent / "spend_limit.py"
)
sl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sl)

UTC = dt.timezone.utc
HUMAN = [r"^AWSReservedSSO_"]
PRICES = {
    "claude-sonnet-5-5": {"input": 2.4, "output": 12, "cache_read": 0.12, "cache_write": 3},
    "claude-sonnet-5": {"input": 2.4, "output": 12, "cache_read": 0.24, "cache_write": 3},
    "gpt-oss-20b": {"input": 0.084, "output": 0.36},
    "default": {"input": 12, "output": 60, "cache_read": 0.3, "cache_write": 15},
}


class PeriodBounds(unittest.TestCase):
    now = dt.datetime(2026, 10, 14, 17, 30, tzinfo=UTC)  # a Wednesday

    def test_day(self):
        self.assertEqual(
            sl.period_bounds("day", self.now),
            (dt.datetime(2026, 10, 14, tzinfo=UTC), dt.datetime(2026, 10, 15, tzinfo=UTC)),
        )

    def test_week_starts_monday(self):
        self.assertEqual(
            sl.period_bounds("week", self.now),
            (dt.datetime(2026, 10, 12, tzinfo=UTC), dt.datetime(2026, 10, 19, tzinfo=UTC)),
        )

    def test_month_rolls_over_the_year(self):
        dec = dt.datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
        self.assertEqual(
            sl.period_bounds("month", dec),
            (dt.datetime(2026, 12, 1, tzinfo=UTC), dt.datetime(2027, 1, 1, tzinfo=UTC)),
        )


class Pacing(unittest.TestCase):
    october = dt.datetime(2026, 10, 14, 17, 30, tzinfo=UTC)  # 22 weekdays
    columbus = {dt.date(2026, 10, 12)}

    def test_weekdays_only(self):
        self.assertEqual(sl.business_days(self.october, set()), 22)

    def test_holiday_on_a_weekday_is_not_a_business_day(self):
        self.assertEqual(sl.business_days(self.october, self.columbus), 21)

    def test_holiday_on_a_weekend_changes_nothing(self):
        self.assertEqual(sl.business_days(self.october, {dt.date(2026, 10, 10)}), 22)

    def test_holidays_in_other_months_are_ignored(self):
        self.assertEqual(sl.business_days(self.october, {dt.date(2026, 11, 26)}), 22)

    def test_december_rolls_over_the_year(self):
        december = dt.datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
        self.assertEqual(sl.business_days(december, {dt.date(2026, 12, 25)}), 22)

    def test_paced_limit_spreads_the_budget(self):
        limit, days = sl.paced_limit(250, self.october, self.columbus)
        self.assertAlmostEqual(limit, 250 / 21)
        self.assertEqual(days, 21)

    def test_paced_week_is_the_rate_times_the_weeks_business_days(self):
        # This Wednesday's week is Monday Oct 12 to Sunday Oct 18, with Columbus Day.
        limit, days = sl.paced_limit(250, self.october, self.columbus, "week")
        self.assertAlmostEqual(limit, 4 * (250 / 21))
        self.assertEqual(days, 4)

    def test_paced_week_without_a_holiday_has_five_days(self):
        now = dt.datetime(2026, 10, 28, 9, tzinfo=UTC)  # a Wednesday's week with no holiday in it
        limit, days = sl.paced_limit(250, now, self.columbus, "week")
        self.assertAlmostEqual(limit, 5 * (250 / 21))
        self.assertEqual(days, 5)

    def test_paced_week_ignores_non_weekdays(self):
        limit, days = sl.paced_limit(250, self.october, {dt.date(2026, 10, 13)}, "week")
        self.assertAlmostEqual(limit, 4 * (250 / 21))
        self.assertEqual(days, 4)

    def test_pacing_is_undefined_for_month(self):
        with self.assertRaises(ValueError):
            sl.paced_limit(250, self.october, set(), "month")


class Usd(unittest.TestCase):
    def test_cents_from_a_dollar_up(self):
        self.assertEqual(sl.usd(250), "$250.00")
        self.assertEqual(sl.usd(1234.5), "$1,234.50")

    def test_four_places_below_a_dollar(self):
        self.assertEqual(sl.usd(0.0238), "$0.0238")
        self.assertEqual(sl.usd(0.0731), "$0.0731")


class PrincipalOf(unittest.TestCase):
    def test_identity_center_user_is_human_keyed_by_session(self):
        p = sl.principal_of(
            "arn:aws-us-gov:sts::111122223333:assumed-role/AWSReservedSSO_Dev_abc123/gary.carter", HUMAN, []
        )
        self.assertEqual((p["key"], p["kind"]), ("user:gary.carter", "human"))

    def test_workload_is_keyed_by_role_not_session(self):
        a = sl.principal_of("arn:aws:sts::111122223333:assumed-role/tenant-k2-api/botocore-1", HUMAN, [])
        b = sl.principal_of("arn:aws:sts::111122223333:assumed-role/tenant-k2-api/botocore-2", HUMAN, [])
        self.assertEqual(a["key"], "role:tenant-k2-api")
        self.assertEqual(a["key"], b["key"])
        self.assertEqual(
            a["arns"],
            ["arn:aws:iam::111122223333:role/tenant-k2-api", "arn:aws:iam::111122223333:role/*/tenant-k2-api"],
        )

    def test_iam_user(self):
        p = sl.principal_of("arn:aws:iam::111122223333:user/ci/deployer", HUMAN, [])
        self.assertEqual((p["key"], p["arns"]), ("iam-user:deployer", ["arn:aws:iam::111122223333:user/ci/deployer"]))

    def test_exempt(self):
        arn = "arn:aws:sts::111122223333:assumed-role/break-glass/x"
        self.assertIsNone(sl.principal_of(arn, HUMAN, [r"/break-glass/"]))


class Price(unittest.TestCase):
    def test_longest_key_wins(self):
        row = {"modelId": "us-gov.anthropic.claude-sonnet-5-5", "in_tokens": "1000000", "cache_read_tokens": "1000000"}
        self.assertAlmostEqual(sl.price(row, PRICES), 2.4 + 0.12)

    def test_unknown_model_is_priced_as_default(self):
        self.assertAlmostEqual(sl.price({"modelId": "nvidia.nemotron", "out_tokens": "1000000"}, PRICES), 60)

    def test_missing_cache_rate_falls_back_to_input(self):
        row = {"modelId": "openai.gpt-oss-20b-1:0", "cache_read_tokens": "1000000"}
        self.assertAlmostEqual(sl.price(row, PRICES), 0.084)


class LimitFor(unittest.TestCase):
    now = dt.datetime(2026, 10, 14, 12, tzinfo=UTC)
    defaults = {"human": 50, "workload": 100}

    def test_default_by_kind(self):
        self.assertEqual(sl.limit_for({"key": "role:x", "kind": "workload"}, {}, {}, self.defaults, self.now), 100)

    def test_per_principal_limit(self):
        self.assertEqual(sl.limit_for({"key": "user:a", "kind": "human"}, {"user:a": 20}, {}, self.defaults, self.now), 20)

    def test_override_wins_until_it_expires(self):
        p = {"key": "role:k2", "kind": "workload"}
        live = {"role:k2": {"limit_usd": 500, "until": "2026-10-14T13:00:00Z"}}
        dead = {"role:k2": {"limit_usd": 500, "until": "2026-10-14T11:00:00Z"}}
        self.assertEqual(sl.limit_for(p, {"role:k2": 200}, live, self.defaults, self.now), 500)
        self.assertEqual(sl.limit_for(p, {"role:k2": 200}, dead, self.defaults, self.now), 200)

    def test_recurring_budget_wins_in_subsequent_months(self):
        p = {"key": "user:a", "kind": "human"}
        overrides = {"user:a": {"limit_usd": 3000}}
        for now in (self.now, dt.datetime(2027, 1, 1, tzinfo=UTC)):
            with self.subTest(now=now):
                self.assertEqual(sl.limit_for(p, {"user:a": 200}, overrides, self.defaults, now), 3000)


class DenyStatement(unittest.TestCase):
    until = dt.datetime(2026, 10, 15, tzinfo=UTC)

    def test_human_matches_the_session_and_expires(self):
        st = sl.deny_statement({"key": "user:gary.carter", "kind": "human", "name": "gary.carter"}, self.until)
        self.assertEqual(st["Condition"]["StringLike"], {"aws:userid": "*:gary.carter"})
        self.assertEqual(st["Condition"]["DateLessThan"], {"aws:CurrentTime": "2026-10-15T00:00:00Z"})
        self.assertIn("bedrock-mantle:CreateInference", st["Action"])
        self.assertRegex(st["Sid"], r"^Block[A-Za-z0-9]+$")

    def test_workload_matches_the_role_arn(self):
        p = sl.principal_of("arn:aws:sts::111122223333:assumed-role/tenant-k2-api/s", HUMAN, [])
        st = sl.deny_statement(p, self.until)
        self.assertEqual(st["Condition"]["ArnLike"]["aws:PrincipalArn"], p["arns"])

    def test_sids_differ_for_names_that_differ_only_in_punctuation(self):
        a = sl.deny_statement({"key": "user:a.b", "kind": "human", "name": "a.b"}, self.until)
        b = sl.deny_statement({"key": "user:a-b", "kind": "human", "name": "a-b"}, self.until)
        self.assertNotEqual(a["Sid"], b["Sid"])



class Warning(unittest.TestCase):
    def test_a_person_has_their_limit(self):
        p = {"key": "user:gary", "kind": "human"}
        self.assertEqual(sl.warning(p, 40.0, 50.0), "warning: user:gary spent $40.00, 80% of their $50.00 limit")

    def test_a_workload_has_its_limit(self):
        p = {"key": "role:batch-api", "kind": "workload"}
        self.assertEqual(sl.warning(p, 80.0, 100.0), "warning: role:batch-api spent $80.00, 80% of its $100.00 limit")


class Notice(unittest.TestCase):
    notes = [
        ("user:gary", "warning: user:gary spent $40.00, 80% of their $50.00 limit"),
        ("user:test", "blocked user:test until 2026-10-15 00:00 UTC: spent $5.10, limit $5.00"),
    ]
    spend = {"user:test": 5.1, "user:gary": 40.0, "user:testing": 1.0}

    def test_every_note_and_spend_ranked_by_amount(self):
        self.assertEqual(
            sl.notice(self.notes, "", "day", self.spend).split("\n"),
            [
                "warning: user:gary spent $40.00, 80% of their $50.00 limit",
                "blocked user:test until 2026-10-15 00:00 UTC: spent $5.10, limit $5.00",
                "",
                "Spend this day (USD):",
                "  user:gary: $40.00",
                "  user:test: $5.10",
                "  user:testing: $1.00",
            ],
        )

    def test_pacing_follows_the_notes(self):
        text = sl.notice(self.notes[:1], "Human daily limit: $50.00", "day", {})
        self.assertEqual(text.split("\n")[1], "Human daily limit: $50.00")

    def test_excluded_principal_is_left_out_by_key(self):
        text = sl.notice(self.notes, "", "day", self.spend, {"user:test"})
        self.assertNotIn("user:test ", text)
        self.assertNotIn("user:test:", text)
        self.assertIn("user:testing: $1.00", text)

    def test_nothing_to_send_when_only_excluded_notes(self):
        self.assertIsNone(sl.notice(self.notes[1:], "", "day", self.spend, {"user:test"}))

    def test_nothing_to_send_without_notes(self):
        self.assertIsNone(sl.notice([], "pacing", "day", self.spend))

    def test_only_included_principals_are_shown(self):
        text = sl.notice(self.notes, "", "day", self.spend, include={"user:gary"})
        self.assertEqual(
            text.split("\n"),
            [
                "warning: user:gary spent $40.00, 80% of their $50.00 limit",
                "",
                "Spend this day (USD):",
                "  user:gary: $40.00",
            ],
        )

    def test_nothing_to_send_when_only_notes_outside_include(self):
        self.assertIsNone(sl.notice(self.notes[1:], "", "day", self.spend, include={"user:gary"}))

    def test_empty_include_shows_nobody(self):
        self.assertIsNone(sl.notice(self.notes, "", "day", self.spend, include=set()))

    def test_exclude_applies_inside_include(self):
        text = sl.notice(self.notes, "", "day", self.spend, {"user:test"}, {"user:gary", "user:test"})
        self.assertNotIn("user:test", text)

    def test_unblock_by_sid_alone_is_never_excluded(self):
        notes = [(None, "unblocked BlockAbc, block ended 2026-10-15 00:00 UTC")]
        self.assertIsNotNone(sl.notice(notes, "", "day", {}, {"user:test"}))
        self.assertIsNotNone(sl.notice(notes, "", "day", {}, include=set()))


class HandlerOverrides(unittest.TestCase):
    """Exercise successive scheduled runs against in-memory AWS responses."""

    def setUp(self):
        self.now = dt.datetime(2026, 11, 26, 12, tzinfo=UTC)
        self.alice = "user:alice@example.com"
        self.bob = "user:bob@example.com"
        self.parameters = {"overrides": {}, "state": {}}
        self.statements = [copy.deepcopy(sl.PLACEHOLDER)]
        self.usage = {
            "us-east-1": {self.alice: 1200, self.bob: 2400},
            "us-west-2": {self.alice: 1000},
        }
        self.events = {
            "Name": "test",
            "Period": "month",
            "BlockMinutes": "0",
            "HumanLimitUsd": "2000",
            "LimitsJson": "{}",
            "PricesJson": '{"default": {"input": 1, "output": 1}}',
            "WarnAtJson": "[0.8]",
            "HumanPatternsJson": json.dumps(HUMAN),
            "ExemptPatternsJson": "[]",
            "Regions": "us-east-1,us-west-2",
            "LogGroup": "/aws/bedrock/invocations",
            "PolicyArn": "arn:aws:iam::111122223333:policy/bedrock-spend-limit",
            "OverrideParameter": "overrides",
            "StateParameter": "state",
        }
        self.ssm = Mock()
        self.ssm.get_parameter.side_effect = lambda Name: {
            "Parameter": {"Value": json.dumps(self.parameters[Name])}
        }
        self.ssm.put_parameter.side_effect = self.write_parameter
        self.iam = Mock()
        self.iam.get_policy.return_value = {"Policy": {"DefaultVersionId": "v1"}}
        self.iam.get_policy_version.side_effect = lambda **kwargs: {
            "PolicyVersion": {"Document": {"Statement": copy.deepcopy(self.statements)}}
        }
        self.iam.list_policy_versions.return_value = {
            "Versions": [{"VersionId": "v1", "IsDefaultVersion": True, "CreateDate": self.now}]
        }
        self.iam.create_policy_version.side_effect = self.write_policy
        self.logs = {}
        for region in self.usage:
            logs = Mock()
            logs.start_query.return_value = {"queryId": region}
            logs.get_query_results.side_effect = self.query_results
            self.logs[region] = logs

    def write_parameter(self, Name, Value, **kwargs):
        self.parameters[Name] = json.loads(Value)

    def write_policy(self, PolicyDocument, **kwargs):
        self.statements = json.loads(PolicyDocument)["Statement"]

    def query_results(self, queryId):
        rows = [
            {
                "principal": (
                    "arn:aws:sts::111122223333:assumed-role/"
                    f"AWSReservedSSO_BedrockInferenceAccess_abc/{key.removeprefix('user:')}"
                ),
                "modelId": "test-model",
                "in_tokens": str(spent * 1_000_000),
            }
            for key, spent in self.usage[queryId].items()
        ]
        return {
            "status": "Complete",
            "results": [[{"field": k, "value": v} for k, v in row.items()] for row in rows],
        }

    def run_handler(self, **events):
        now = self.now

        class FrozenDatetime(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        clock = types.SimpleNamespace(
            datetime=FrozenDatetime, date=dt.date, timedelta=dt.timedelta, timezone=dt.timezone
        )

        def client(service, region_name=None):
            return {"ssm": self.ssm, "iam": self.iam, "logs": self.logs.get(region_name)}[service]

        with patch.object(sl, "dt", clock), patch.object(sl.boto3, "client", client, create=True):
            return sl.handler(dict(self.events, **events), None)

    def raise_alice_limit(self):
        self.parameters["overrides"][self.alice] = {
            "limit_usd": 3000,
            "until": "2026-11-28T00:00:00Z",
        }

    def blocked_users(self):
        return {
            st["Condition"]["StringLike"]["aws:userid"].removeprefix("*:")
            for st in self.statements
            if st["Sid"].startswith(sl.SID_PREFIX)
        }

    def test_raise_unblocks_only_that_person_and_reblocks_at_new_total(self):
        self.run_handler()
        self.assertEqual(self.blocked_users(), {"alice@example.com", "bob@example.com"})
        # Preserve an existing counting window, including one from an earlier cooldown.
        since = "2026-11-20T00:00:00+00:00"
        self.parameters["state"]["principals"][self.alice]["since"] = since
        bob_block = copy.deepcopy(next(
            st for st in self.statements
            if st["Condition"]["StringLike"]["aws:userid"] == "*:bob@example.com"
        ))

        self.raise_alice_limit()
        result = self.run_handler()
        self.assertTrue(result["policyChanged"])
        self.assertEqual(self.blocked_users(), {"bob@example.com"})
        self.assertEqual(self.statements, [bob_block])
        self.assertEqual(result["spend"][self.alice], 2200)
        entry = self.parameters["state"]["principals"][self.alice]
        self.assertEqual(entry["since"], since)
        self.assertIsNone(entry["sid"])
        self.assertNotIn("limit", entry["warned"])
        self.assertTrue(any("unblocked " + self.alice in note for note in result["notes"]))

        self.assertFalse(self.run_handler()["policyChanged"])
        self.usage["us-west-2"][self.alice] = 1800  # $3,000 total across both regions.
        self.run_handler()
        self.assertEqual(self.blocked_users(), {"alice@example.com", "bob@example.com"})
        self.assertIn("limit", self.parameters["state"]["principals"][self.alice]["warned"])
        writes = self.iam.create_policy_version.call_count
        self.assertFalse(self.run_handler()["policyChanged"])
        self.assertEqual(self.iam.create_policy_version.call_count, writes)

    def test_expired_or_removed_override_reblocks_at_original_limit(self):
        for mode in ("expired", "removed"):
            with self.subTest(mode=mode):
                self.setUp()
                self.run_handler()
                self.raise_alice_limit()
                self.run_handler()
                self.assertEqual(self.blocked_users(), {"bob@example.com"})
                if mode == "expired":
                    self.now = dt.datetime(2026, 11, 28, tzinfo=UTC)
                else:
                    self.parameters["overrides"] = {}
                self.run_handler()
                self.assertEqual(self.blocked_users(), {"alice@example.com", "bob@example.com"})

    def test_override_does_not_unblock_when_its_limit_is_already_reached(self):
        self.run_handler()
        self.raise_alice_limit()
        for limit in (1000, 2200):
            with self.subTest(limit=limit):
                self.parameters["overrides"][self.alice]["limit_usd"] = limit
                self.assertFalse(self.run_handler()["policyChanged"])
                self.assertEqual(self.blocked_users(), {"alice@example.com", "bob@example.com"})

    def test_expired_override_does_not_unblock(self):
        self.run_handler()
        self.raise_alice_limit()
        self.parameters["overrides"][self.alice]["until"] = self.now.isoformat()
        self.assertFalse(self.run_handler()["policyChanged"])
        self.assertEqual(self.blocked_users(), {"alice@example.com", "bob@example.com"})

    def test_dry_run_reports_unblock_without_writing_policy_or_state(self):
        self.run_handler()
        self.raise_alice_limit()
        state = copy.deepcopy(self.parameters["state"])
        self.iam.create_policy_version.reset_mock()
        self.ssm.put_parameter.reset_mock()
        result = self.run_handler(DryRun="true")
        self.assertTrue(result["policyChanged"])
        self.assertEqual(self.blocked_users(), {"alice@example.com", "bob@example.com"})
        self.assertEqual(self.parameters["state"], state)
        self.iam.create_policy_version.assert_not_called()
        self.ssm.put_parameter.assert_not_called()

    def test_last_block_is_replaced_by_placeholder(self):
        self.usage["us-east-1"].pop(self.bob)
        self.run_handler()
        self.raise_alice_limit()
        self.run_handler()
        self.assertEqual(self.statements, [sl.PLACEHOLDER])

    def test_recurring_budget_unblocks_reblocks_and_restores_default_on_removal(self):
        self.run_handler()
        self.parameters["overrides"][self.alice] = {"limit_usd": 3000}
        result = self.run_handler()
        self.assertEqual(self.blocked_users(), {"bob@example.com"})
        self.assertEqual(result["spend"][self.alice], 2200)

        self.usage["us-west-2"][self.alice] = 1800
        self.run_handler()
        self.assertEqual(self.blocked_users(), {"alice@example.com", "bob@example.com"})

        self.parameters["overrides"][self.alice]["limit_usd"] = 4000
        self.run_handler()
        self.assertEqual(self.blocked_users(), {"bob@example.com"})

        del self.parameters["overrides"][self.alice]
        self.run_handler()
        self.assertEqual(self.blocked_users(), {"alice@example.com", "bob@example.com"})

    def test_recurring_monthly_budget_survives_rollover_with_fresh_spend(self):
        self.run_handler()
        self.parameters["overrides"][self.alice] = {"limit_usd": 3000}
        self.run_handler()
        self.assertEqual(self.blocked_users(), {"bob@example.com"})

        # Logs Insights returns usage for the new calendar month only.
        self.now = dt.datetime(2026, 12, 1, tzinfo=UTC)
        self.usage = {
            "us-east-1": {self.alice: 2100, self.bob: 100},
            "us-west-2": {self.alice: 0},
        }
        result = self.run_handler()
        self.assertEqual(result["spend"][self.alice], 2100)
        self.assertEqual(self.blocked_users(), set())
        self.assertEqual(self.parameters["state"]["period"], "2026-12-01T00:00:00+00:00")

        self.usage["us-west-2"][self.alice] = 900
        self.run_handler()
        self.assertEqual(self.blocked_users(), {"alice@example.com"})


if __name__ == "__main__":
    unittest.main()
