"""Synthetic edge cases and the preserved, sanitized recent-cohort arithmetic."""
import fnmatch
import hashlib
import json
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import permutations
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import usage_accounting
import codex_usage
from usage_accounting import RATE_CARD_VERSION, Responses, price_usage


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def pinned_timezone(name):
    """Run with the process-local zone set to `name`, restoring zone and tzset afterwards."""
    had = "TZ" in os.environ
    old = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if had:
            os.environ["TZ"] = old
        else:
            os.environ.pop("TZ", None)
        time.tzset()


def pacific_day(ts):
    """Pacific calendar date of an aware fixture timestamp."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(
        ZoneInfo("America/Los_Angeles")).date().isoformat()


def write_daily_fixture(path, records):
    basis = {"schema": "usage-trend/daily-v3", "bucket_timezone": "America/Los_Angeles",
             "bucket_boundary": "00:00"}
    path.write_text(json.dumps({"basis": basis, "records": records}))


def rec(ts, request, message, model, output, cache_read=0, cache_5m=0,
        cache_1h=0, stop=None):
    return {"type": "assistant", "timestamp": ts, "requestId": request,
            "message": {"id": message, "model": model, "stop_reason": stop,
                        "usage": {"input_tokens": 0, "output_tokens": output,
                                  "inference_geo": "global",
                                  "cache_read_input_tokens": cache_read,
                                  "cache_creation_input_tokens": cache_5m + cache_1h,
                                  "cache_creation": {
                                      "ephemeral_5m_input_tokens": cache_5m,
                                      "ephemeral_1h_input_tokens": cache_1h}}}}


class UsageAccountingTests(unittest.TestCase):
    def test_exact_rates_cache_lifetimes_and_unknowns(self):
        u = rec("2026-09-29T00:00:00Z", "r", "m", "claude-opus-5-5", 0,
                cache_read=1000000, cache_5m=1000000, cache_1h=1000000)["message"]["usage"]
        self.assertEqual(price_usage(u, "claude-opus-5-5")["lower_usd"], Decimal("13.20"))
        self.assertEqual(price_usage(u, "claude-opus-5")["lower_usd"], Decimal("16.75"))
        u["cache_creation_input_tokens"] += 1000000
        p = price_usage(u, "claude-opus-5-5")
        self.assertEqual((p["lower_usd"], p["upper_usd"]),
                         (Decimal("18.20"), Decimal("21.20")))
        self.assertEqual(p["tokens"]["cache_ttl_unknown_tokens"], 1000000)
        with self.assertRaises(ValueError):
            price_usage(u, "claude-unknown")
        u["cache_creation_input_tokens"] = 1
        with self.assertRaises(ValueError):
            price_usage(u, "claude-opus-5-5")
        plain = {"input_tokens": 1000000}
        self.assertEqual(price_usage(plain, "claude-opus-5-5")["speed"], "unknown")
        self.assertEqual(price_usage(dict(plain, speed="fast"), "claude-opus-5-5")["lower_usd"],
                         Decimal(8))
        self.assertEqual(price_usage(dict(plain, service_tier="batch"), "claude-opus-5-5")["lower_usd"],
                         Decimal(2))
        self.assertEqual(price_usage(dict(plain, inference_geo="us"), "claude-opus-5-5")["lower_usd"],
                         Decimal("4.4"))
        unknown_geo = price_usage(dict(plain, inference_geo="not_available"),
                                  "claude-opus-5-5")
        self.assertEqual((unknown_geo["lower_usd"], unknown_geo["upper_usd"]),
                         (Decimal(4), Decimal("4.4")))
        self.assertTrue(unknown_geo["geography_uncertain"])
        missing_geo = price_usage(plain, "claude-opus-5-5")
        self.assertEqual((missing_geo["lower_usd"], missing_geo["upper_usd"]),
                         (Decimal(4), Decimal("4.4")))
        self.assertTrue(missing_geo["geography_uncertain"])
        legacy_geo = price_usage(dict(plain, inference_geo="not_available"),
                                 "claude-haiku-4-5")
        self.assertEqual(legacy_geo["lower_usd"], legacy_geo["upper_usd"])
        self.assertFalse(legacy_geo["geography_uncertain"])
        ttl_geo = price_usage({"cache_creation_input_tokens": 1000000,
                               "inference_geo": "not_available"}, "claude-sonnet-5-5")
        self.assertEqual((ttl_geo["lower_usd"], ttl_geo["upper_usd"]),
                         (Decimal("2.50"), Decimal("4.4")))
        with self.assertRaises(ValueError):
            price_usage(dict(plain, inference_geo="eu"), "claude-opus-5-5")
        with self.assertRaises(ValueError):
            price_usage(dict(plain, speed="fast"), "claude-haiku-4-5-20251001")

    def test_5_5_cache_reads_are_priced_at_a_twentieth_of_input(self):
        # Opus 5.5 and Sonnet 5.5 read cache at 0.05x base input, not the usual 0.1x.
        read = {"cache_read_input_tokens": 1000000, "inference_geo": "global"}
        for model, expected in (("claude-opus-5-5", ".20"), ("claude-sonnet-5-5", ".10"),
                                ("claude-sonnet-5", ".20")):
            with self.subTest(model=model):
                priced = price_usage(read, model)
                self.assertEqual((priced["lower_usd"], priced["upper_usd"]),
                                 (Decimal(expected), Decimal(expected)))

    def test_5_2_models_are_priced_from_the_published_card(self):
        # #534: Fable 5.2 and Mythos 5.2 were unpriced and dropped out of totals. Published
        # rates per million: $8 input, $40 output, $10 5m write, $16 1h write, $0.20 cache
        # read (0.025x). Mythos 5.1 carries the Fable 5.1 rates.
        def one_million_each(geo):
            return {"input_tokens": 1000000, "output_tokens": 1000000,
                    "cache_creation_input_tokens": 2000000,
                    "cache_creation": {"ephemeral_5m_input_tokens": 1000000,
                                       "ephemeral_1h_input_tokens": 1000000},
                    "cache_read_input_tokens": 1000000, "inference_geo": geo}
        for model, expected in (("claude-fable-5-2", "74.20"), ("claude-mythos-5-2", "74.20"),
                                ("claude-mythos-5-1", "92.75"), ("claude-fable-5-1", "92.75")):
            with self.subTest(model=model):
                priced = price_usage(one_million_each("global"), model)
                self.assertEqual((priced["lower_usd"], priced["upper_usd"]),
                                 (Decimal(expected), Decimal(expected)))
                us = price_usage(one_million_each("us"), model)
                self.assertEqual(us["lower_usd"], Decimal(expected) * Decimal("1.1"))
                unknown = price_usage(one_million_each("not_available"), model)
                self.assertTrue(unknown["geography_uncertain"])
        # Both scripts must tier Mythos with Fable, or its priced spend reads as "other".
        pace = load("usage_pace_tier_5_2", HERE / "usage-pace.py")
        trend = load("usage_trend_tier_5_2", HERE / "usage-trend.py")
        for model in ("claude-fable-5-2", "claude-mythos-5-2", "claude-mythos-5-1"):
            with self.subTest(tier=model):
                self.assertEqual((pace.tier(model), trend.tier(model)), ("fable", "fable"))
        fast = price_usage({"output_tokens": 1000000, "speed": "fast",
                            "inference_geo": "global"}, "claude-fable-5-2")
        self.assertEqual(fast["lower_usd"], Decimal(80))
        with self.assertRaises(ValueError):
            price_usage({"output_tokens": 1, "speed": "fast"}, "claude-fable-5-1")

    def test_streaming_and_copied_partial_choose_one_coherent_response(self):
        selected = Responses()
        initial = rec("2026-09-29T00:00:00Z", "r", "m", "claude-opus-5-5", 2,
                      cache_read=1000000)
        final = rec("2026-09-29T00:00:02Z", "r", "m", "claude-opus-5-5", 100,
                    cache_read=1000000, stop="end_turn")
        stale_copy = dict(initial, timestamp="2026-09-29T00:00:10Z")
        selected.add(initial, "main", 1)
        selected.add(final, "main", 2)
        selected.add(stale_copy, "copy", 1)
        self.assertEqual(len(selected.selected), 1)
        item = next(iter(selected.rows()))
        self.assertEqual(item["record"]["message"]["usage"]["output_tokens"], 100)
        self.assertEqual(item["source"], "main")
        selected.add(rec("2026-09-29T00:01:00Z", "r2", "m2", "claude-sonnet-5", 1),
                     "child", 1, "child")
        self.assertEqual(len(selected.selected), 2)
        for first_role, second_role in (("main", "child"), ("child", "main")):
            copies = Responses()
            copies.add(final, first_role, 1, first_role)
            copies.add(dict(final, timestamp="2026-09-29T00:00:20Z"),
                       second_role, 1, second_role)
            self.assertEqual(next(iter(copies.rows()))["role"], "main")
            self.assertEqual(copies.cross_role_pairs, 1)
        for missing in ("requestId", "message_id"):
            for reverse in (False, True):
                partial = json.loads(json.dumps(initial))
                if missing == "requestId":
                    partial.pop("requestId")
                else:
                    partial["message"].pop("id")
                aliased = Responses()
                order = (final, partial) if reverse else (partial, final)
                for index, record in enumerate(order):
                    aliased.add(record, "main", index)
                self.assertEqual(len(aliased.selected), 1)
                self.assertEqual(next(iter(aliased.rows()))["record"]["message"]["usage"]["output_tokens"], 100)
        shared_id = rec("2026-09-29T00:02:00Z", None, "shared", "claude-opus-5-5", 100)
        shared_id.pop("requestId")
        pair1 = rec("2026-09-29T00:02:01Z", "r1", "shared", "claude-opus-5-5", 1)
        pair2 = rec("2026-09-29T00:02:02Z", "r2", "shared", "claude-opus-5-5", 100)
        for order in ((shared_id, pair1, pair2), (pair2, pair1, shared_id)):
            ambiguous = Responses()
            for index, record in enumerate(order):
                ambiguous.add(record, "copy", index)
            self.assertEqual(len(ambiguous.selected), 2)
            self.assertEqual(ambiguous.ambiguous_identities, 1)
            self.assertEqual(sum(item["record"]["message"]["usage"]["output_tokens"]
                                 for item in ambiguous.rows()), 101)

    def test_partial_cache_split_remains_in_raw_and_historical_index(self):
        pace = load("usage_pace_accounting", HERE / "usage-pace.py")
        usage = {"input_tokens": 1, "output_tokens": 2,
                 "cache_read_input_tokens": 3, "cache_creation_input_tokens": 10,
                 "cache_creation": {"ephemeral_5m_input_tokens": 4}}
        raw, index = pace.token_measures(usage)
        self.assertEqual(raw, 16)
        self.assertEqual(index, 1 + 10 + .3 + 10 * 1.25)

    def test_pace_keeps_distinct_pairs_and_ignores_stale_unpriced_copy(self):
        pace = load("usage_pace_ids", HERE / "usage-pace.py")
        def scan(records):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root / "projects" / "session.jsonl"
                source.parent.mkdir(parents=True)
                source.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n"
                                          for r in records))
                pace.ROOT = source.parent
                pace.HIST = root / "history"
                pace.CACHE = pace.HIST / "pace-cache.json"
                return pace.scan_detail("2026-09-30", force=True)[0]
        first = rec("2026-09-29T12:00:00Z", "r1", "shared", "claude-opus-5-5", 1000000)
        second = rec("2026-09-29T12:00:01Z", "r2", "shared", "claude-opus-5-5", 1000000)
        self.assertEqual(scan([first, second])["all"], 40)
        final = rec("2026-09-29T12:00:02Z", "rf", "mf", "claude-opus-5-5", 100,
                    stop="end_turn")
        stale = rec("2026-09-29T12:00:03Z", "rf", "mf", "unknown-model", 2)
        totals = scan([final, stale])
        self.assertEqual(totals["all"], .002)
        self.assertEqual(totals["unpriced_responses"], 0)
        alias = rec("2026-09-29T12:00:04Z", "ra", "ma", "claude-opus-5-5", 100)
        alias.pop("requestId")
        paired = rec("2026-09-29T12:00:05Z", "ra", "ma", "claude-opus-5-5", 2)
        for order in ((alias, paired), (paired, alias)):
            uncertain = scan(order)
            self.assertEqual(uncertain.get("all", 0), .00004)
            self.assertEqual(uncertain["unpriced_responses"], 1)
        second_pair = rec("2026-09-29T12:00:06Z", "rb", "ma",
                          "claude-opus-5-5", 100)
        for order in ((alias, paired, second_pair), (paired, second_pair, alias),
                      (second_pair, alias, paired)):
            uncertain = scan(order)
            self.assertEqual(uncertain.get("all", 0), .00204)
            self.assertEqual(uncertain["unpriced_responses"], 1)
        smaller_alias = rec("2026-09-29T12:00:04Z", "ra", "ma",
                            "claude-opus-5-5", 2)
        smaller_alias.pop("requestId")
        larger_pair = rec("2026-09-29T12:00:05Z", "ra", "ma",
                          "claude-opus-5-5", 100)
        for order in ((smaller_alias, larger_pair), (larger_pair, smaller_alias)):
            coherent = scan(order)
            self.assertEqual(coherent.get("all", 0), .002)
            self.assertEqual(coherent["unpriced_responses"], 0)

    def test_preserved_recent_cohort_reprices_exactly(self):
        fixture = json.loads((HERE / "fixtures" /
                              "usage-recent-cohort-2026-09-29.json").read_text())
        total = Decimal(0)
        legacy = Decimal(0)
        responses = 0
        for model, row in fixture["models"].items():
            t = row["tokens"]
            u = {"input_tokens": t["input_tokens"],
                 "output_tokens": t["output_tokens"],
                 "cache_read_input_tokens": t["cache_read_input_tokens"],
                 "cache_creation_input_tokens": t["cache_creation_input_tokens"],
                 "cache_creation": {"ephemeral_5m_input_tokens": t["cache_5m_tokens"],
                                    "ephemeral_1h_input_tokens": t["cache_1h_tokens"]}}
            p = price_usage(u, model)
            self.assertEqual(p["tokens"]["cache_ttl_unknown_tokens"], 0)
            total += p["lower_usd"]
            old_input, old_output = ((Decimal(3), Decimal(15)) if "sonnet" in model else
                                     (Decimal(5), Decimal(25)) if "opus" in model else
                                     (Decimal(1), Decimal(5)))
            legacy += (t["input_tokens"] * old_input +
                       t["output_tokens"] * old_output +
                       t["cache_5m_tokens"] * old_input * Decimal("1.25") +
                       t["cache_1h_tokens"] * old_input * 2 +
                       t["cache_read_input_tokens"] * old_input * Decimal(".1")) / 1000000
            responses += row["responses"]
        self.assertEqual(str(total), fixture["expected_usd"])
        self.assertEqual(legacy, Decimal("959.23834400"))
        self.assertEqual(legacy - total, Decimal("369.61734755"))
        self.assertEqual(responses, 8545)
        self.assertEqual(sum(fixture["role_responses"].values()), responses)
        self.assertEqual(sum((Decimal(x) for x in fixture["role_usd"].values()), Decimal(0)), total)
        self.assertEqual(fixture["selected_without_terminal_metadata"], 632)

    def test_real_pilot_metadata_bounds_unknown_geo_and_keeps_tokens(self):
        fixture = json.loads((HERE / "fixtures" /
                              "usage-pilot-geo-not-available-2026-10-01.json").read_text())
        checkpoint = load("usage_checkpoint_pilot_geo", HERE / "usage-checkpoint.py")
        pace = load("usage_pace_pilot_geo", HERE / "usage-pace.py")
        trend = load("usage_trend_pilot_geo", HERE / "usage-trend.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "projects" / "pilot.jsonl"
            source.parent.mkdir()
            lines = []
            for index, counters in enumerate(fixture["responses"]):
                usage = {**counters, "speed": fixture["speed"],
                         "service_tier": fixture["service_tier"],
                         "inference_geo": fixture["inference_geo"],
                         "cache_creation": {"ephemeral_1h_input_tokens":
                                            counters["cache_creation_input_tokens"],
                                            "ephemeral_5m_input_tokens": 0}}
                final = {"type": "assistant", "timestamp":
                         f"2026-10-01T17:07:{index:02d}Z", "requestId": f"r{index}",
                         "message": {"id": f"m{index}", "model": fixture["model"],
                                     "stop_reason": "end_turn", "usage": usage}}
                partial = json.loads(json.dumps(final))
                partial["message"]["stop_reason"] = None
                partial["message"]["usage"]["output_tokens"] = 1
                lines.extend([partial, final, final, final])
            source.write_text("".join(json.dumps(row, separators=(",", ":")) + "\n"
                                      for row in lines))
            doc = checkpoint.capture(source, "pilot", "2026-10-01T17:09:00Z", "final")
            self.assertEqual((doc["parent"]["responses"], doc["children"]["responses"]), (6, 0))
            self.assertEqual(doc["quality"]["geography_unknown_responses"], 6)
            self.assertTrue(doc["tokens_cover_selected_responses"])
            out = root / "checkpoints"
            out.mkdir()
            (out / "pilot.json").write_text(json.dumps(doc))
            aggregate = checkpoint.latest_totals(out)
            self.assertEqual((aggregate["all_in_responses"], aggregate["unpriced_responses"]),
                             (6, 0))
            self.assertEqual((aggregate["all_in_lower_usd"], aggregate["all_in_upper_usd"]),
                             (fixture["expected_global_lower_usd"],
                              fixture["expected_us_only_upper_usd"]))
            self.assertTrue(aggregate["bounds_cover_all_responses"])
            self.assertFalse(aggregate["pricing_complete"])
            self.assertTrue(aggregate["tokens_cover_selected_responses"])
            self.assertEqual(aggregate["quality"]["geography_unknown_responses"], 6)
            self.assertEqual(aggregate["tokens"]["input_tokens"], 12)
            self.assertEqual(aggregate["tokens"]["output_tokens"], 8525)
            self.assertEqual(aggregate["tokens"]["cache_1h_tokens"], 112840)
            self.assertEqual(aggregate["tokens"]["cache_read_input_tokens"], 388843)
            self.assertEqual(aggregate["tokens"]["cache_ttl_unknown_tokens"], 0)

            pace.ROOT = source.parent
            pace.HIST = root / "history"
            pace.CACHE = pace.HIST / "pace-cache.json"
            totals = pace.scan_detail("2026-10-07", force=True)[0]
            self.assertEqual(totals["geo_unknown_responses"], 6)
            self.assertEqual(totals["unpriced_responses"], 0)
            self.assertAlmostEqual(totals["all"], float(fixture["expected_global_lower_usd"]))

            trend.ROOT = source.parent
            daily = trend.scan()
            weekly = trend.scan_weeks()
            self.assertEqual(sum(row["geo_unknown_responses"] for row in daily.values()), 6)
            self.assertEqual(sum(row["geo_unknown_responses"] for row in weekly.values()), 6)
            self.assertGreater(sum(row["cost_upper"] for row in daily.values()),
                               sum(row["cost"] for row in daily.values()))

            unknown = rec("2026-10-01T17:08:00Z", "ru", "mu", "claude-unknown", 7,
                          cache_read=13, stop="end_turn")
            source.write_text(json.dumps(unknown, separators=(",", ":")) + "\n")
            unpriced = checkpoint.capture(source, "pilot", "2026-10-01T17:10:00Z", "final")
            self.assertEqual(unpriced["all_in"]["priced_responses"], 0)
            self.assertEqual(unpriced["all_in"]["tokens"]["output_tokens"], 7)
            self.assertTrue(unpriced["tokens_cover_selected_responses"])
            (out / "pilot.json").write_text(json.dumps(unpriced))
            subtotal = checkpoint.latest_totals(out)
            self.assertEqual(subtotal["unpriced_responses"], 1)
            self.assertEqual(subtotal["tokens"]["output_tokens"], 7)
            self.assertFalse(subtotal["bounds_cover_all_responses"])
            unpriced_pace = pace.scan_detail("2026-10-07", force=True)[0]
            self.assertEqual(unpriced_pace["unpriced_responses"], 1)
            self.assertEqual(unpriced_pace["all_raw"], 20)
            self.assertAlmostEqual(unpriced_pace["all_ieq"], 36.3)
            unpriced_daily = trend.scan()
            unpriced_weekly = trend.scan_weeks()
            self.assertEqual(sum(row["output_tokens"] for row in unpriced_daily.values()), 7)
            self.assertEqual(sum(row["cache_read_tokens"] for row in unpriced_daily.values()), 13)
            self.assertEqual(sum(row["ctx_main"] for row in unpriced_weekly.values()), 13)
            self.assertEqual(sum(row["reqs_main"] for row in unpriced_weekly.values()), 1)
            partial_unknown = rec("2026-10-01T17:08:00Z", "ru", "mu",
                                  "claude-unknown", 2, cache_read=13)
            source.write_text(json.dumps(partial_unknown, separators=(",", ":")) + "\n")
            pace.scan_detail("2026-10-07", force=True)
            with source.open("a") as stream:
                stream.write(json.dumps(unknown, separators=(",", ":")) + "\n")
            completed_tokens = pace.scan_detail("2026-10-07")[0]
            self.assertEqual(completed_tokens["all_raw"], 20)
            self.assertEqual(completed_tokens["unpriced_responses"], 1)
            missing = rec("2026-10-01T17:08:00Z", "rm", "mm", "claude-sonnet-5-5", 7,
                          cache_read=13, stop="end_turn")
            missing["message"]["usage"].pop("inference_geo")
            source.write_text(json.dumps(missing, separators=(",", ":")) + "\n")
            missing_pace = pace.scan_detail("2026-10-07", force=True)[0]
            self.assertEqual(missing_pace["geo_unknown_responses"], 1)
            pace.read_readings = lambda: []
            pace._plan_raw = lambda: []
            def no_anchor(*args, **kwargs):
                raise AssertionError("missing geography must not seed a derived anchor")
            pace.meter_offset = no_anchor
            live = pace.pace(now=pace.datetime.fromisoformat("2026-10-01T17:10:00+00:00"))
            self.assertTrue(live["cost_guidance_unavailable"])
            self.assertIsNone(live["need_per_hour"])
            self.assertEqual(live["warnings"], [])
            unknown["message"]["usage"]["output_tokens"] = -1
            source.write_text(json.dumps(unknown, separators=(",", ":")) + "\n")
            invalid = checkpoint.capture(source, "pilot", "2026-10-01T17:11:00Z", "final")
            self.assertEqual(invalid["quality"]["invalid_token_responses"], 1)
            self.assertFalse(invalid["tokens_cover_selected_responses"])

    def test_incomplete_cost_coverage_suppresses_pace_guidance(self):
        # Pins WHICH conditions gate: unpriced, unidentified and unknown cache-write TTL
        # withhold every cost-derived figure. Geography-unknown does NOT (#393): it is a
        # 1.0x-1.1x priced bracket, so it is asserted separately below.
        pace = load("usage_pace_incomplete", HERE / "usage-pace.py")
        gating = ("unpriced_responses", "unidentified_responses",
                  "cache_ttl_unknown_tokens")
        for cause in gating + ("geo_unknown_responses",):
            p = {"source": "live", "sd": 19, "fh": 0,
                 "sample_at": "2026-10-01T17:00:00Z", "sample_age_min": 5,
                 "spend": 0.61, "hours_to_reset": 3, "stale": False,
                 "fable_reading": None, "rate": 10, "rate_hi": 11,
                 "usd_left": 810, "usd_left_hi": 891,
                 "hours_to_wall": 1, "hours_to_wall_hi": 1.1,
                 "landing": 50, "landing_hi": 55,
                 "need_per_hour": 270, "need_per_hour_hi": 297,
                 "pct_now": 19, "pct_now_hi": 20,
                 "burn_1h": 5, "burn_3h": 6,
                 "unpriced_responses": 0, "unidentified_responses": 0,
                 "geo_unknown_responses": 0, "cache_ttl_unknown_tokens": 0}
            p[cause] = 6
            if cause not in gating:
                pace.suppress_incomplete_cost_guidance(p)
                self.assertFalse(p["cost_guidance_unavailable"], cause)
                for field in ("rate", "usd_left", "hours_to_wall", "landing",
                              "need_per_hour", "pct_now", "burn_1h", "burn_3h"):
                    self.assertIsNotNone(p[field], (cause, field))
                self.assertIn(
                    "lockout",
                    [k for k, _ in pace.warnings_for(dict(p, hours_to_reset=10))])
                continue
            self.assertEqual(pace.warnings_for(p), [], cause)
            pace.suppress_incomplete_cost_guidance(p)
            self.assertTrue(p["cost_guidance_unavailable"])
            for field in ("rate", "usd_left", "hours_to_wall", "landing",
                          "need_per_hour", "pct_now", "burn_1h", "burn_3h"):
                self.assertIsNone(p[field], (cause, field))
            self.assertEqual(pace.warnings_for(p), [])
            line = pace.fmt(p)
            self.assertIn("sd 19%", line)
            self.assertIn("cost-derived burn, landing, wall and need unavailable", line)
            self.assertNotIn("→ lands", line)
            self.assertNotIn("need $", line)
        pace.scan_detail = lambda week, force=False: ({"all": 0.61,
            "unpriced_responses": 6, "geo_unknown_responses": 0}, {})
        pace.read_readings = lambda: []
        pace._plan_raw = lambda: []
        def no_anchor(*args, **kwargs):
            raise AssertionError("an incomplete cost basis must not persist a derived anchor")
        pace.meter_offset = no_anchor
        p = pace.pace(now=pace.datetime.fromisoformat("2026-10-01T17:00:00+00:00"))
        self.assertEqual(p["source"], "unavailable")
        self.assertTrue(p["cost_guidance_unavailable"])
        self.assertIsNone(p["need_per_hour"])
        self.assertEqual(p["warnings"], [])
        self.assertIn("no direct meter sample", pace.fmt(p))

    NOW = "2026-10-01T17:00:00+00:00"

    def _pace_week(self, **gaps):
        """pace() over a stubbed week: meter at 50% five minutes ago, $10/pt, $100/h burn,
        so the wall is ~5h away with ~150h to the reset."""
        pace = load("usage_pace_geo", HERE / "usage-pace.py")
        now = pace.datetime.fromisoformat(self.NOW)
        now_ms = now.timestamp() * 1000
        open_ms = pace.week_bounds(pace.week_close(now))[0].timestamp() * 1000
        bk = {}
        per_min = 500.0 / ((now_ms - 3600_000 - open_ms) / 60000.0 - 1)
        # $500 up to an hour ago, then $100 in the last hour
        m = pace.bucket_of(open_ms) + 1
        while m <= pace.bucket_of(now_ms - 3600_000):
            bk[m] = [per_min, 0.0]
            m += 1
        while m <= pace.bucket_of(now_ms):
            bk[m] = [100.0 / 60.0, 0.0]
            m += 1
        tot = {"all": 0.0, "unpriced_responses": 0, "unidentified_responses": 0,
               "cache_ttl_unknown_tokens": 0.0, "geo_unknown_responses": 0}
        tot["all"] = sum(v[0] for v in bk.values())
        tot.update(gaps)
        pace.scan_detail = lambda week, force=False: (dict(tot), bk)
        pace.read_readings = lambda: []
        pace._plan_raw = lambda: [(now_ms - 300_000, 50.0, 0.0)]
        pace.meter_offset = lambda *a, **k: self.fail("live path must not use meter_offset")
        return pace, now

    def test_geography_unknown_only_keeps_guidance_as_a_range(self):
        pace, now = self._pace_week(geo_unknown_responses=9270)
        p = pace.pace(now=now)
        self.assertFalse(p["cost_guidance_unavailable"])
        for field in ("rate", "usd_left", "hours_to_wall", "landing",
                      "need_per_hour", "burn_1h", "burn_3h"):
            self.assertIsNotNone(p[field], field)
        self.assertAlmostEqual(p["rate_hi"], p["rate"] * 1.1)
        self.assertAlmostEqual(p["usd_left_hi"], p["usd_left"] * 1.1)
        self.assertAlmostEqual(p["spend_hi"], p["spend"] * 1.1)
        self.assertEqual([k for k, _ in pace.warnings_for(p)], ["lockout"])
        line = pace.fmt(p)
        self.assertRegex(line, r"\$\d+\.\d-\$\d+\.\d/pt")
        self.assertIn("→ lands", line)
        self.assertIn("need $", line)
        self.assertIn("burn $", line)
        self.assertIn("9,270 geography unknown responses", line)
        self.assertIn("1.0x-1.1x", line)
        self.assertNotIn("unavailable", line)
        # With no geography gap the line carries no bracket at all.
        pace, now = self._pace_week()
        clean = pace.pace(now=now)
        self.assertNotIn("1.0x-1.1x", pace.fmt(clean))
        self.assertEqual(clean["rate_hi"], clean["rate"])

    def test_other_gaps_still_withhold_guidance_beside_geography(self):
        for gap in ({"unpriced_responses": 2}, {"unidentified_responses": 2},
                    {"cache_ttl_unknown_tokens": 500.0}):
            pace, now = self._pace_week(geo_unknown_responses=9270, **gap)
            p = pace.pace(now=now)
            self.assertTrue(p["cost_guidance_unavailable"], gap)
            self.assertIsNone(p["hours_to_wall"], gap)
            self.assertIsNone(p["landing"], gap)
            self.assertEqual(p["warnings"], [], gap)
            self.assertIn("cost-derived burn, landing, wall and need unavailable",
                          pace.fmt(p))

    def test_hook_raises_lockout_on_a_geography_unknown_week(self):
        pace, now = self._pace_week(geo_unknown_responses=9270)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pace.HIST = root / "usage-history"
            pace.STATE = pace.HIST / "pace-state.json"
            transcript = root / "t.jsonl"
            transcript.write_text(json.dumps(
                {"type": "assistant", "message": {"model": "claude-fable-5"}}) + "\n")
            args = mock.Mock(every=1)
            out = io.StringIO()
            payload = json.dumps({"session_id": "s1", "transcript_path": str(transcript)})
            pace_orig = pace.pace
            pace.pace = lambda *a, **k: pace_orig(now=now)
            with mock.patch.object(sys, "stdin", io.StringIO(payload)), redirect_stdout(out):
                self.assertEqual(pace.hook(args), 0)
        text = out.getvalue()
        self.assertIn("<usage-pace>", text)
        self.assertIn("reach the wall", text)
        self.assertIn("geography unknown responses", text)

    def test_continuation_checkpoints_use_latest_parent_and_child_snapshot(self):
        script = HERE / "usage-checkpoint.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main = root / "session-1.jsonl"
            child = root / "session-1" / "subagents" / "agent-1.jsonl"
            child.parent.mkdir(parents=True)
            initial = rec("2026-09-29T00:00:00Z", "r1", "m1", "claude-opus-5-5", 2)
            final = rec("2026-09-29T00:00:02Z", "r1", "m1", "claude-opus-5-5", 100,
                        stop="end_turn")
            main.write_text(json.dumps(initial) + "\n" + json.dumps(final) + "\n")
            child.write_text(json.dumps(rec("2026-09-29T00:00:03Z", "r2", "m2",
                                            "claude-sonnet-5", 100,
                                            cache_5m=1000000)) + "\n")
            out = root / "checkpoints"
            def run(at, status):
                return subprocess.run([sys.executable, str(script), "--session", str(main),
                                       "--run-id", "run-1", "--capture-at", at,
                                       "--status", status, "--out-dir", str(out)],
                                      capture_output=True, text=True)
            self.assertEqual(run("2026-09-29T00:01:00Z", "partial").returncode, 0)
            main.write_text(main.read_text() + json.dumps(rec("2026-09-29T00:02:00Z", "r3", "m3",
                                                              "claude-opus-5-5", 100)) + "\n")
            self.assertEqual(run("2026-09-29T00:03:00Z", "final").returncode, 0)
            self.assertNotEqual(run("2026-09-29T00:03:00Z", "final").returncode, 0)
            aggregate = subprocess.check_output([sys.executable, str(script),
                                                 "--aggregate-dir", str(out)], text=True)
            doc = json.loads(aggregate)
            self.assertEqual((doc["sessions"], doc["partial_sessions"]), (1, 0))
            self.assertEqual(Decimal(doc["parent_usd"]), Decimal(".004"))
            self.assertEqual(Decimal(doc["children_usd"]), Decimal("2.501"))
            self.assertEqual(Decimal(doc["all_in_usd"]), Decimal("2.505"))
            self.assertEqual(doc["all_in_lower_usd"], doc["all_in_upper_usd"])
            self.assertEqual(doc["source_checkpoints"][0]["run_id"], "run-1")
            self.assertEqual(doc["selected_response_time_bounds"]["without_timestamp"], 0)
            self.assertEqual(doc["rate_card"], RATE_CARD_VERSION)
            snapshots = [json.loads(p.read_text()) for p in out.glob("*.json")]
            final = next(s for s in snapshots if s["status"] == "final")
            self.assertEqual(final["all_in"]["responses"], 3)
            self.assertEqual(final["all_in"]["tokens"]["output_tokens"], 300)
            self.assertEqual(final["children"]["by_model"]["claude-sonnet-5"]["responses"], 1)
            self.assertEqual(len(final["source_coverage"]), 2)
            self.assertTrue(all(len(p["sha256"]) == 64 for p in final["source_coverage"]))
            copy_session = root / "session-2.jsonl"
            copy_session.write_text(json.dumps(final["selected_responses"][0]) + "\n")
            copied = subprocess.run([sys.executable, str(script), "--session", str(copy_session),
                                     "--run-id", "run-2", "--capture-at",
                                     "2026-09-29T00:04:00Z", "--status", "final",
                                     "--out-dir", str(out)], capture_output=True, text=True)
            self.assertEqual(copied.returncode, 0, copied.stderr)
            deduped = json.loads(subprocess.check_output(
                [sys.executable, str(script), "--aggregate-dir", str(out)], text=True))
            self.assertEqual(deduped["sessions"], 2)
            self.assertEqual(deduped["all_in_responses"], 3)
            self.assertEqual(Decimal(deduped["all_in_usd"]), Decimal("2.505"))

    def _nonobject_fixture(self, root):
        main = root / "session-1.jsonl"
        child = root / "session-1" / "subagents" / "agent-1.jsonl"
        child.parent.mkdir(parents=True)
        main.write_text(json.dumps(rec("2026-09-29T00:00:00Z", "r1", "m1",
                                       "claude-opus-5-5", 10, stop="end_turn")) + "\n")
        child.write_text(json.dumps(rec("2026-09-29T00:00:03Z", "r2", "m2",
                                        "claude-sonnet-5", 10, stop="end_turn")) + "\n")
        return main, child

    def _run_checkpoint(self, main, out):
        return subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                               "--session", str(main), "--run-id", "run-1",
                               "--capture-at", "2026-09-29T00:01:00Z", "--status", "final",
                               "--out-dir", str(out)], capture_output=True, text=True)

    def _assert_refused(self, result, target, line_no, out):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(result.stderr.startswith("REFUSE: "), result.stderr)
        self.assertIn("%s:%d:" % (target, line_no), result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(list(out.glob("*")) if out.exists() else [], [])

    def test_checkpoint_refuses_non_object_lines_in_main_and_child(self):
        for junk in (b"null", b"[1]", b"3", b'"s"', b"1.5", b"true", b"NaN"):
            for where in ("main", "child"):
                with self.subTest(junk=junk, where=where), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    main, child = self._nonobject_fixture(root)
                    target = main if where == "main" else child
                    with target.open("ab") as fh:
                        fh.write(junk + b"\n")
                    out = root / "out"
                    self._assert_refused(self._run_checkpoint(main, out), target, 2, out)

    def test_checkpoint_refuses_non_object_line_decoded_by_replacement_fallback(self):
        for where in ("main", "child"):
            with self.subTest(where=where), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                main, child = self._nonobject_fixture(root)
                target = main if where == "main" else child
                with target.open("ab") as fh:
                    fh.write(b'"\xff"\n')
                out = root / "out"
                self._assert_refused(self._run_checkpoint(main, out), target, 2, out)

    def test_checkpoint_still_skips_lines_that_are_not_json(self):
        checkpoint = load("usage_checkpoint_skip_junk", HERE / "usage-checkpoint.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main, child = self._nonobject_fixture(root)
            clean = checkpoint.capture(main, "run-1", "2026-09-29T00:01:00Z", "final")
            for target in (main, child):
                with target.open("ab") as fh:
                    fh.write(b"not json\n{\"half\":\n")
            noisy = checkpoint.capture(main, "run-1", "2026-09-29T00:01:00Z", "final")
            self.assertNotEqual(noisy["source_coverage"], clean["source_coverage"])
            for doc in (clean, noisy):
                for part in doc["source_coverage"]:
                    part.pop("bytes")
                    part.pop("sha256")
            self.assertEqual(noisy, clean)

    # ---- #465: a truthy non-object `message`, and a checkpoint document that is not an object

    @staticmethod
    def _append_record(target, record):
        with target.open("ab") as fh:
            fh.write((json.dumps(record) + "\n").encode())

    def _checkpoint_json(self, main):
        done = subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                               "--session", str(main), "--run-id", "run-1",
                               "--capture-at", "2026-09-29T00:01:00Z", "--status", "final"],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        doc = json.loads(done.stdout)
        for part in doc["source_coverage"]:      # the appended line changes bytes and sha256 only
            part.pop("bytes")
            part.pop("sha256")
        return doc

    def test_checkpoint_refuses_a_truthy_non_object_message_in_main_and_child(self):
        for message in ("x", [1], 3, True):
            for where in ("main", "child"):
                with self.subTest(message=message, where=where), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    main, child = self._nonobject_fixture(root)
                    target = main if where == "main" else child
                    self._append_record(target, {"type": "assistant", "requestId": "rx",
                                                 "message": message})
                    out = root / "out"
                    result = self._run_checkpoint(main, out)
                    self._assert_refused(result, target, 2, out)
                    self.assertIn("message is not an object", result.stderr)

    def test_checkpoint_still_tolerates_falsy_messages_and_non_object_usage(self):
        # Each tolerated record leaves the document identical to the run without it, apart
        # from source_coverage's bytes/sha256 (the appended line is covered by the digest).
        tolerated = (
            {"type": "assistant", "requestId": "rx", "message": None},
            {"type": "assistant", "requestId": "rx", "message": ""},
            {"type": "assistant", "requestId": "rx", "message": []},
            {"type": "assistant", "requestId": "rx", "message": 0},
            {"type": "assistant", "requestId": "rx", "message": False},
            {"type": "assistant", "requestId": "rx", "message": {"id": "mx", "usage": "x"}},
            {"type": "assistant", "requestId": "rx", "message": {"id": "mx", "usage": [1]}},
            {"type": "assistant", "requestId": [], "message": {"id": 0, "usage": "x"}},
            {"type": "assistant", "requestId": False, "message": {"id": {}, "usage": "x"}},
            {"type": "user", "requestId": ["a"], "message": {"id": {"a": 1}}},
            {"type": "user", "message": "plain text, never read"},
            {"type": "user", "message": [1]},
            {"type": "system", "message": "x"},
            {"type": "summary", "message": [1]},
            {"message": "untyped, never read"},
        )
        # One fixed path rebuilt per case, so the documents differ in nothing but the record.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "w"

            def fresh():
                shutil.rmtree(work, ignore_errors=True)
                work.mkdir()
                return self._nonobject_fixture(work)

            main, child = fresh()
            clean = self._checkpoint_json(main)
            for record in tolerated:
                for where in ("main", "child"):
                    with self.subTest(record=record, where=where):
                        main, child = fresh()
                        self._append_record(main if where == "main" else child, record)
                        self.assertEqual(self._checkpoint_json(main), clean)

    def test_aggregate_refuses_a_checkpoint_document_that_is_not_an_object(self):
        for content in ("null", "[1]", "3", '"s"', "true"):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                agg = Path(tmp)
                (agg / "x.json").write_text(content)
                result = subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                                         "--aggregate-dir", str(agg)],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertTrue(result.stderr.startswith("REFUSE: "), result.stderr)
                self.assertIn(str(agg / "x.json"), result.stderr)
                self.assertIn("not a JSON object", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_record_problem_names_what_cannot_be_read_and_only_that(self):
        problem = usage_accounting.record_problem
        for record in ({"type": "assistant", "message": {"id": "m"}},
                       {"type": "assistant"},
                       {"type": "assistant", "message": {"usage": "x"}},    # add() skips it
                       {"type": "user", "message": "x"}, {"type": "user", "message": [1]},
                       {"type": "system", "message": "x"}, {"type": "summary", "message": [1]},
                       {"message": "x"}, {}):
            self.assertIsNone(problem(record), record)
        for falsy in (None, "", [], {}, 0, False):
            self.assertIsNone(problem({"type": "assistant", "message": falsy}), falsy)
        for record, name in ((None, "NoneType"), ([1], "list"), (3, "int"), ("s", "str"),
                             (True, "bool")):
            self.assertEqual(problem(record), "valid JSON but not an object (%s)" % name)
        for message, name in (("x", "str"), ([1], "list"), (3, "int"), (True, "bool")):
            self.assertEqual(problem({"type": "assistant", "message": message}),
                             "valid JSON but its message is not an object (%s)" % name)

    # ---- #469: a truthy non-string requestId or message.id

    BAD_IDS = ((["a"], "list"), ({"a": 1}, "dict"), (5, "int"), (True, "bool"))

    def test_record_problem_flags_non_string_ids_and_only_those(self):
        problem = usage_accounting.record_problem
        for value, name in self.BAD_IDS:
            self.assertEqual(problem({"type": "assistant", "requestId": value,
                                      "message": {"id": "m"}}),
                             "valid JSON but its requestId is not a string (%s)" % name)
            self.assertEqual(problem({"type": "assistant", "requestId": "r",
                                      "message": {"id": value}}),
                             "valid JSON but its message.id is not a string (%s)" % name)
            # Only an assistant record's identity is ever read.
            self.assertIsNone(problem({"type": "user", "requestId": value,
                                       "message": {"id": value}}), value)
        for falsy in (None, "", [], {}, 0, False):       # read as absent, as always
            self.assertIsNone(problem({"type": "assistant", "requestId": falsy,
                                       "message": {"id": falsy}}), falsy)
        self.assertIsNone(problem({"type": "assistant", "requestId": "r", "message": None}))
        for ts in (5, 1.5, [1], {"a": 1}, True, None):   # an unreadable timestamp is undated
            self.assertIsNone(problem({"type": "assistant", "timestamp": ts,
                                       "requestId": "r", "message": {"id": "m"}}), ts)

    def test_checkpoint_refuses_non_string_ids_in_main_and_child(self):
        for field in ("requestId", "message.id"):
            for value, name in self.BAD_IDS:
                for where in ("main", "child"):
                    with self.subTest(field=field, value=value, where=where), \
                            tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        main, child = self._nonobject_fixture(root)
                        target = main if where == "main" else child
                        record = rec("2026-09-29T00:00:05Z", "rx", "mx", "claude-opus-5-5",
                                     10, stop="end_turn")
                        if field == "requestId":
                            record["requestId"] = value
                        else:
                            record["message"]["id"] = value
                        self._append_record(target, record)
                        out = root / "out"
                        result = self._run_checkpoint(main, out)
                        self._assert_refused(result, target, 2, out)
                        self.assertIn("%s is not a string (%s)" % (field, name), result.stderr)

    # ---- #471: a non-string model, and usage counters int() cannot read

    def test_usage_counter_reads_as_token_split_always_did_and_raises_value_error(self):
        counter = usage_accounting.usage_counter
        for value, want in ((None, 0), ("", 0), (0, 0), ([], 0), ({}, 0), (False, 0),
                            (5, 5), ("7", 7), (True, 1), (1.9, 1)):
            self.assertEqual(counter(value), want, value)
        for value in ([1], {"a": 1}, "abc", float("inf"), float("nan")):
            with self.assertRaises(ValueError, msg=value):
                counter(value)

    def test_token_split_reports_unreadable_counters_as_invalid_not_a_crash(self):
        split = usage_accounting.token_split
        base = {"input_tokens": 1, "output_tokens": 2, "cache_creation_input_tokens": 4}
        for field in usage_accounting.FIELDS:
            for value in ([1], {"a": 1}):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    split(dict(base, **{field: value}))
        for cache in ([1], 5, "x", True):
            with self.subTest(cache=cache), self.assertRaises(ValueError):
                split(dict(base, cache_creation=cache))
        for key in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                split(dict(base, cache_creation={key: [1]}))
        empty = split(base)
        for cache in (None, [], {}, 0, ""):             # falsy: read as empty, as always
            self.assertEqual(split(dict(base, cache_creation=cache)), empty, cache)

    def test_price_usage_treats_a_non_string_model_as_unpriced(self):
        usage = {"output_tokens": 1}
        for model in ([], {}, 0, None, ["claude-opus-5-5"]):
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "unpriced model"):
                usage_accounting.price_usage(usage, model)

    def test_record_problem_flags_a_list_or_object_model_and_only_that(self):
        problem = usage_accounting.record_problem
        for model, name in ((["x"], "list"), ({"a": 1}, "dict")):
            self.assertEqual(problem({"type": "assistant", "message": {"model": model}}),
                             "valid JSON but its message.model is not a string (%s)" % name)
            self.assertIsNone(problem({"type": "user", "message": {"model": model}}))
        # A scalar or empty one was always read, as unpriced, and still is.
        for other in (None, "", [], {}, 0, False, 1, 1.5, True):
            self.assertIsNone(problem({"type": "assistant", "message": {"model": other}}), other)
        for counters in ({"output_tokens": [1]}, {"cache_creation": "x"}):
            self.assertIsNone(problem({"type": "assistant", "message": {"usage": counters}}))

    def test_dedup_compares_an_unreadable_counter_as_zero(self):
        good = rec("2026-09-29T00:00:00Z", "r", "m", "claude-opus-5-5", 10, stop="end_turn")
        odd = json.loads(json.dumps(good))
        odd["message"]["usage"]["output_tokens"] = [1]
        odd["message"]["stop_reason"] = None
        for order in ((good, odd), (odd, good)):
            rows = usage_accounting.Responses()
            for line, record in enumerate(order, 1):
                rows.add(record, "s", line)
            selected = list(rows.rows())
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0]["record"]["message"]["usage"]["output_tokens"], 10)

    def test_checkpoint_refuses_a_non_string_model_in_main_and_child(self):
        for model, name in ((["x"], "list"), ({"a": 1}, "dict")):
            for where in ("main", "child"):
                with self.subTest(model=model, where=where), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    main, child = self._nonobject_fixture(root)
                    target = main if where == "main" else child
                    self._append_record(target, rec("2026-09-29T00:00:05Z", "rx", "mx", model,
                                                    10, stop="end_turn"))
                    out = root / "out"
                    result = self._run_checkpoint(main, out)
                    self._assert_refused(result, target, 2, out)
                    self.assertIn("message.model is not a string (%s)" % name, result.stderr)

    def test_checkpoint_keeps_a_scalar_model_unpriced_as_before(self):
        # A scalar model never crashed: it was an unpriced response, and still is (#471).
        for model, key in ((1, "1"), (True, "true"), ([], "unknown"), ({}, "unknown")):
            with self.subTest(model=model), tempfile.TemporaryDirectory() as tmp:
                main, _ = self._nonobject_fixture(Path(tmp))
                self._append_record(main, rec("2026-09-29T00:00:05Z", "rx", "mx", model, 10,
                                              stop="end_turn"))
                doc = self._checkpoint_json(main)
                self.assertEqual(doc["parent"]["responses"], 2)
                self.assertEqual(doc["unpriced_models"], {key: 1})

    def test_checkpoint_counts_unreadable_counters_like_any_invalid_counter(self):
        # A list counter, a non-object cache_creation and a bad ephemeral split are kept and
        # reported exactly as an unparseable "abc" counter always was: one invalid-token,
        # unpriced response -- never dropped, never read as zero (#471).
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name) / "w"           # one fixed path, so documents differ only in data

        def capture(change):
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir()
            main, _ = self._nonobject_fixture(work)
            record = rec("2026-09-29T00:00:05Z", "rx", "mx", "claude-opus-5-5", 10,
                         stop="end_turn")
            change(record["message"]["usage"])
            self._append_record(main, record)
            doc = self._checkpoint_json(main)
            doc.pop("selected_responses")      # carries the raw counter itself
            return doc
        reference = capture(lambda u: u.update(output_tokens="abc"))
        self.assertEqual(reference["quality"]["invalid_token_responses"], 1)
        self.assertEqual(reference["unpriced_models"], {"claude-opus-5-5": 1})
        for name, change in (("output list", lambda u: u.update(output_tokens=[1])),
                             ("input dict", lambda u: u.update(input_tokens={"a": 1})),
                             ("cache_creation str", lambda u: u.update(cache_creation="x")),
                             ("cache_creation list", lambda u: u.update(cache_creation=[1])),
                             ("ephemeral list", lambda u: u["cache_creation"].update(
                                 ephemeral_1h_input_tokens=[1]))):
            with self.subTest(name):
                self.assertEqual(capture(change), reference)

    def test_aggregate_keeps_unknown_ttl_bounds_and_unpriced_coverage(self):
        checkpoint = load("usage_checkpoint_bounds", HERE / "usage-checkpoint.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "session.jsonl"
            uncertain = rec("2026-09-29T00:00:00Z", "r1", "m1", "claude-opus-5-5", 0)
            uncertain["message"]["usage"]["cache_creation_input_tokens"] = 1000000
            uncertain["message"]["usage"]["cache_creation"] = {}
            unknown = rec("2026-09-29T00:01:00Z", "r2", "m2", "claude-unknown", 1)
            source.write_text(json.dumps(uncertain) + "\n" + json.dumps(unknown) + "\n")
            out = root / "checkpoints"
            out.mkdir()
            snapshot = checkpoint.capture(source, "pilot-1", "2026-09-29T00:02:00Z", "final")
            (out / "snapshot.json").write_text(json.dumps(snapshot))
            aggregate = checkpoint.latest_totals(out)
            self.assertEqual(Decimal(aggregate["parent_lower_usd"]), Decimal(5))
            self.assertEqual(Decimal(aggregate["parent_upper_usd"]), Decimal(8))
            self.assertEqual(Decimal(aggregate["all_in_upper_usd"]), Decimal(8))
            self.assertEqual(aggregate["parent_usd"], aggregate["parent_lower_usd"])
            self.assertEqual(aggregate["tokens"]["cache_ttl_unknown_tokens"], 1000000)
            self.assertEqual((aggregate["priced_responses"], aggregate["unpriced_responses"]), (1, 1))
            self.assertFalse(aggregate["bounds_cover_all_responses"])
            self.assertFalse(aggregate["pricing_complete"])
            self.assertEqual(aggregate["unpriced_models"], {"claude-unknown": 1})
            self.assertEqual(aggregate["source_checkpoints"][0]["session_id"], "session")
            self.assertEqual(aggregate["selected_response_time_bounds"], {
                "first": "2026-09-29T00:00:00+00:00", "last": "2026-09-29T00:01:00+00:00",
                "without_timestamp": 0})
            source.write_text(json.dumps(uncertain) + "\n")
            known_only = root / "known-only"
            known_only.mkdir()
            (known_only / "snapshot.json").write_text(json.dumps(
                checkpoint.capture(source, "pilot-1", "2026-09-29T00:03:00Z", "final")))
            ttl_only = checkpoint.latest_totals(known_only)
            self.assertTrue(ttl_only["bounds_cover_all_responses"])
            self.assertFalse(ttl_only["pricing_complete"])
            self.assertEqual(ttl_only["unpriced_responses"], 0)
            certain = rec("2026-09-29T00:00:00Z", "r3", "m3", "claude-opus-5-5", 1,
                          stop="end_turn")
            source.write_text(json.dumps(certain) + "\n")
            exact_dir = root / "exact"
            exact_dir.mkdir()
            (exact_dir / "snapshot.json").write_text(json.dumps(
                checkpoint.capture(source, "pilot-1", "2026-09-29T00:04:00Z", "final")))
            exact = checkpoint.latest_totals(exact_dir)
            self.assertTrue(exact["pricing_complete"])
            self.assertEqual(exact["all_in_lower_usd"], exact["all_in_upper_usd"])

    def test_checkpoint_keeps_pair_identity_when_one_id_wins(self):
        checkpoint = load("usage_checkpoint_alias", HERE / "usage-checkpoint.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "session.jsonl"
            pair = rec("2026-09-29T00:00:00Z", "r", "m", "claude-opus-5-5", 2)
            alias = rec("2026-09-29T00:00:01Z", "r", "m", "claude-opus-5-5", 100)
            alias.pop("requestId")
            source.write_text(json.dumps(pair) + "\n" + json.dumps(alias) + "\n")
            doc = checkpoint.capture(source, "run", "2026-09-29T00:02:00Z", "final")
            self.assertEqual(doc["all_in"]["responses"], 1)
            self.assertEqual(doc["selected_responses"][0]["requestId"], "r")
            self.assertEqual(doc["selected_responses"][0]["message"]["usage"]["output_tokens"], 100)

    def test_cross_session_ambiguous_alias_prevents_complete_valuation(self):
        checkpoint = load("usage_checkpoint_ambiguous", HERE / "usage-checkpoint.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "checkpoints"
            out.mkdir()
            alias = rec("2026-09-29T00:00:00Z", None, "shared", "claude-opus-5-5", 100)
            alias.pop("requestId")
            pairs = [rec("2026-09-29T00:00:01Z", "r1", "shared", "claude-opus-5-5", 1),
                     rec("2026-09-29T00:00:02Z", "r2", "shared", "claude-opus-5-5", 1)]
            for index, record in enumerate([alias] + pairs):
                source = root / ("session-%d.jsonl" % index)
                source.write_text(json.dumps(record) + "\n")
                (out / ("snapshot-%d.json" % index)).write_text(json.dumps(
                    checkpoint.capture(source, "run", "2026-09-29T00:03:00Z", "final")))
            aggregate = checkpoint.latest_totals(out)
            self.assertEqual(aggregate["all_in_responses"], 2)
            self.assertEqual(aggregate["unpriced_responses"], 0)
            self.assertEqual(aggregate["quality"]["ambiguous_identities"], 1)
            self.assertEqual(aggregate["excluded_ambiguous_observations"], 1)
            self.assertEqual(aggregate["coverage_gap_observations"], 1)
            self.assertFalse(aggregate["bounds_cover_all_responses"])
            self.assertFalse(aggregate["pricing_complete"])

    def test_trend_uses_final_record_day_and_global_parent_child_selection(self):
        # The early/late timestamps straddle local midnight only in Pacific time (UTC-7),
        # which is what makes "final record's day" distinguishable from "first record's
        # day". Deriving the keys would let UTC and Pago_Pago pass vacuously (both records
        # on one day), so pin the zone this test assumes.
        with pinned_timezone("America/Los_Angeles"):
            self._trend_final_record_day_body()

    def _trend_final_record_day_body(self):
        spec = importlib.util.spec_from_file_location("usage_trend", HERE / "usage-trend.py")
        trend = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(trend)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "session.jsonl"
            child = root / "session" / "subagents" / "agent.jsonl"
            child.parent.mkdir(parents=True)
            early = rec("2026-09-30T06:59:59Z", "r1", "m1", "claude-opus-5-5", 2)
            late = rec("2026-09-30T07:00:01Z", "r1", "m1", "claude-opus-5-5", 100,
                       stop="end_turn")
            parent.write_text(json.dumps(early) + "\n" + json.dumps(late) + "\n")
            child.write_text(json.dumps(early) + "\n" + json.dumps(rec(
                "2026-09-30T07:00:02Z", "r2", "m2", "claude-sonnet-5", 100,
                cache_5m=1000000)) + "\n")
            old_root = trend.ROOT
            trend.ROOT = root
            try:
                selected = trend.selected_responses()
                self.assertEqual(len(selected.selected), 2)
                self.assertEqual(selected.conflicts, 0)
                days = trend.scan()
                self.assertNotIn("2026-09-29", days)
                self.assertIn("2026-09-30", days)
                self.assertEqual(sum(d["requests"] for d in days.values()), 2)
                self.assertEqual(days["2026-09-30"]["sessions"], 1)
                self.assertAlmostEqual(sum(d["cost"] for d in days.values()), 2.503, places=3)
                weeks = trend.scan_weeks()
                self.assertEqual(sum(w["reqs_main"] for w in weeks.values()), 1)
                self.assertEqual(sum(w["requests"] for w in weeks.values()), 2)
                self.assertAlmostEqual(sum(w["cost_sub"] for w in weeks.values()), 2.501, places=3)
            finally:
                trend.ROOT = old_root

    def test_trend_merge_retains_unknown_ttl_range_and_unpriced_coverage(self):
        trend = load("usage_trend_merge_accounting", HERE / "usage-trend.py")
        with tempfile.TemporaryDirectory() as tmp:
            old_hist = trend.HIST_DIR
            trend.HIST_DIR = Path(tmp)
            try:
                snapshot = {"2026-09-30": {"rate_card": RATE_CARD_VERSION,
                    "cost": 5.0, "cost_upper": 8.0,
                    "cache_ttl_unknown_tokens": 1000000, "unpriced_responses": 2,
                    "requests": 1, "sessions": 1}}
                write_daily_fixture(Path(tmp) / "daily-v3-test.json", snapshot)
                merged = trend.merged_history()["2026-09-30"]
                self.assertEqual((merged["cost"], merged["cost_upper"]), (5, 8))
                self.assertEqual(merged["cache_ttl_unknown_tokens"], 1000000)
                self.assertEqual(merged["unpriced_responses"], 2)
            finally:
                trend.HIST_DIR = old_hist

    def test_trend_week_readout_names_geography_range(self):
        trend = load("usage_trend_geo_readout", HERE / "usage-trend.py")
        with tempfile.TemporaryDirectory() as tmp:
            trend.HIST_DIR = Path(tmp)
            trend.machine_name = lambda: "test"
            week = trend.meter_week_close(trend.datetime.now().astimezone())
            record = {"rate_card": RATE_CARD_VERSION, "cost": .6144,
                      "cost_upper": .6758, "requests": 6,
                      "geo_unknown_responses": 6, "unpriced_responses": 0}
            trend.scan_weeks = lambda: {week: record}
            trend.merged_weekly = lambda fresh, machine, write: fresh
            original_argv = sys.argv
            try:
                for args in (["usage-trend.py", "--week", "--oneline"],
                             ["usage-trend.py", "--week"]):
                    sys.argv = args
                    output = io.StringIO()
                    with redirect_stdout(output):
                        trend.week_main()
                    self.assertIn("6 geography-unknown responses", output.getvalue())
                    self.assertIn("$0.61–$0.68", output.getvalue())
                trend.VAULT_WEEKS_MD = Path(tmp) / "weeks.md"
                trend.write_vault_weeks(trend.week_rows({week: record}, 1), week)
                self.assertIn("$0.61–$0.68", trend.VAULT_WEEKS_MD.read_text())
                self.assertEqual(trend.week_amount(.000002, .0000022),
                                 "$0.0000020–$0.0000022")
            finally:
                sys.argv = original_argv

    def test_trend_context_average_includes_unpriced_observed_responses(self):
        trend = load("usage_trend_unpriced_context", HERE / "usage-trend.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trend.ROOT = root / "projects"
            trend.ROOT.mkdir()
            trend.HIST_DIR = root / "history"
            trend.machine_name = lambda: "test"
            source = trend.ROOT / "pilot.jsonl"
            unknown = rec("2026-10-01T17:08:00Z", "ru", "mu", "claude-unknown", 7,
                          cache_read=300000, stop="end_turn")
            priced = rec("2026-10-01T17:09:00Z", "rp", "mp", "claude-sonnet-5-5", 9,
                         cache_read=100000, stop="end_turn")
            day = pacific_day(unknown["timestamp"])
            self.assertEqual(day, pacific_day(priced["timestamp"]))
            original_argv = sys.argv
            try:
                sys.argv = ["usage-trend.py", "--no-sync"]
                for records, observed, average in (([unknown], 1, 300),
                                                   ([unknown, priced], 2, 200)):
                    source.write_text("".join(json.dumps(row) + "\n" for row in records))
                    output = io.StringIO()
                    with redirect_stdout(output):
                        trend.main()
                    row = trend.merged_history()[day]
                    self.assertEqual(row["token_observed_responses"], observed)
                    self.assertEqual(row["cache_read_tokens"], average * observed * 1000)
                    self.assertRegex(output.getvalue(),
                                     rf"{day}[^\n]*\s{average}K")
            finally:
                sys.argv = original_argv


# A synthetic session that was split across two project dirs by a worktree recycle
# (skill-templates#377). Ids are made up; nothing here is read from a real transcript.
SPLIT = "5ae4397b-0000-4000-8000-00000000cafe"
FOREIGN = "0d2a7f2c-aaaa-4bbb-8ccc-dddddddddddd"


def write_records(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def priced_child(tag):
    """One child response priced at exactly 2.501 USD (1M 5m-cache writes + 100 output)."""
    return rec("2026-09-29T00:00:03Z", "r-" + tag, "m-" + tag, "claude-sonnet-5", 100,
               cache_5m=1000000, stop="end_turn")


def priced_parent(tag):
    """One parent response priced at exactly 0.002 USD."""
    return rec("2026-09-29T00:00:01Z", "r-" + tag, "m-" + tag, "claude-opus-5-5", 100,
               stop="end_turn")


class SessionFixture(unittest.TestCase):
    """A temporary HOME, so no test reads or writes the real ~/.claude."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.projects = self.home / ".claude" / "projects"
        self.projects.mkdir(parents=True)
        patch = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)


def chmod_restricts(path):
    """After a chmod: does reading `path` now fail? Root, and filesystems that ignore mode
    bits, read anything, so the answer is probed rather than assumed from the uid."""
    try:
        if path.is_dir():
            os.listdir(path)
        else:
            path.open("rb").close()
    except OSError:
        return True
    return False


def unreadable(test, path):
    """chmod `path` to 0 for the test, restoring it so the temporary tree can be removed.
    Skips the test, explicitly, where the chmod did not restrict the reader."""
    mode = path.stat().st_mode & 0o777
    path.chmod(0)
    test.addCleanup(path.chmod, mode)
    if not chmod_restricts(path):
        test.skipTest("chmod(0) does not restrict reading here (root, or a filesystem that ignores modes)")


class ScanFixture(SessionFixture):
    """Both scripts that read a session's children, run against the temporary HOME."""
    def recycled_session(self, sid=SPLIT):
        """Main transcript and one child in the NEW dir, the earlier children in the OLD
        dir (no main transcript there), and a foreign session living in the old dir."""
        # The NEW dir sorts AFTER the old one, so discovery order (the transcript's own
        # dir first) and sorted order differ and the coverage sort is observable.
        new, old = self.projects / "-demo-zzz-new", self.projects / "-demo-aaa-old"
        write_records(new / (sid + ".jsonl"), [priced_parent(sid + "p1"), priced_parent(sid + "p2")])
        write_records(new / sid / "subagents" / "agent-new.jsonl", [priced_child(sid + "n1")])
        write_records(old / sid / "subagents" / "agent-a.jsonl",
                      [priced_child(sid + "a1"), priced_child(sid + "a2")])
        write_records(old / sid / "subagents" / "workflows" / "wf_x" / "agent-b.jsonl",
                      [priced_child(sid + "b1")])
        write_records(old / (FOREIGN + ".jsonl"), [priced_parent("fp")])
        write_records(old / FOREIGN / "subagents" / "agent-x.jsonl", [priced_child("fx")])
        return new, old

    def run_checkpoint(self, *args):
        return subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"), *args],
                              capture_output=True, text=True)

    def run_row(self, session):
        # no gh on the PATH: a fixture with no PR references never asks, and must not
        env = dict(os.environ, PATH="/usr/bin:/bin")
        return subprocess.run([sys.executable, str(HERE / "usage-benchmark-row.py"), str(session)],
                              capture_output=True, text=True, env=env)

    def capture(self, session):
        done = self.run_checkpoint("--session", str(session))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout), done.stderr

    @staticmethod
    def checkpoint_figures(doc):
        return {"files": len(doc["source_coverage"]) - 1,
                "parent": doc["parent"]["responses"], "children": doc["children"]["responses"],
                "lower": Decimal(doc["children"]["lower_usd"]),
                "upper": Decimal(doc["children"]["upper_usd"])}

    @staticmethod
    def row_figures(done):
        counts = re.search(r"parent (\d+), children (\d+); child transcript files (\d+)", done.stderr)
        usd = re.search(r"children ([0-9.]+)–([0-9.]+); all-in", done.stderr)
        return {"files": int(counts.group(3)), "parent": int(counts.group(1)),
                "children": int(counts.group(2)),
                "lower": Decimal(usd.group(1)), "upper": Decimal(usd.group(2))}


class SessionScopedCheckpointTests(ScanFixture):
    def test_children_in_every_project_dir_are_priced(self):
        new, old = self.recycled_session()
        doc, err = self.capture(SPLIT)
        paths = [c["path"] for c in doc["source_coverage"]]
        self.assertEqual(len(paths), 4)
        self.assertEqual(paths[0], str(new / (SPLIT + ".jsonl")))
        self.assertEqual(paths[1:], sorted([
            str(new / SPLIT / "subagents" / "agent-new.jsonl"),
            str(old / SPLIT / "subagents" / "agent-a.jsonl"),
            str(old / SPLIT / "subagents" / "workflows" / "wf_x" / "agent-b.jsonl")],
            key=lambda f: Path(f).parts))
        self.assertEqual((doc["parent"]["responses"], doc["children"]["responses"]), (2, 4))
        self.assertEqual(Decimal(doc["children"]["lower_usd"]), Decimal("10.004"))
        self.assertEqual(Decimal(doc["children"]["upper_usd"]), Decimal("10.004"))
        dirs = sorted(os.path.realpath(d) for d in (new, old))
        self.assertEqual(doc["session_project_dirs"], dirs)
        self.assertEqual(doc["quality"]["split_project_dirs"], 2)
        self.assertEqual(err.count("WARNING:"), 1)
        self.assertEqual(err.splitlines()[1:3],
                         [f"  {d}" + ("  (main transcript)" if d == os.path.realpath(new) else "")
                          for d in dirs])
        # The same session addressed by its transcript path reads the same figure.
        by_path, _ = self.capture(new / (SPLIT + ".jsonl"))
        self.assertEqual(by_path["children"], doc["children"])
        self.assertEqual(by_path["source_coverage"], doc["source_coverage"])

    def test_a_foreign_session_in_the_same_dir_keeps_only_its_own_files(self):
        new, old = self.recycled_session()
        doc, err = self.capture(FOREIGN)
        self.assertEqual([c["path"] for c in doc["source_coverage"]],
                         [str(old / (FOREIGN + ".jsonl")),
                          str(old / FOREIGN / "subagents" / "agent-x.jsonl")])
        self.assertEqual((doc["parent"]["responses"], doc["children"]["responses"]), (1, 1))
        self.assertEqual(Decimal(doc["children"]["lower_usd"]), Decimal("2.501"))
        self.assertEqual(doc["session_project_dirs"], [os.path.realpath(old)])
        self.assertEqual(doc["quality"]["split_project_dirs"], 0)
        self.assertNotIn("WARNING", err)

    def test_a_split_warning_goes_to_stderr_only_and_checkpoints_with_session_project_dirs_still_aggregate(self):
        self.recycled_session()
        out = self.root / "checkpoints"
        for session in (SPLIT, FOREIGN):
            done = self.run_checkpoint("--session", session, "--out-dir", str(out),
                                       "--capture-at", "2026-09-29T00:05:00Z",
                                       "--status", "final")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(len(done.stdout.splitlines()), 1)
            self.assertTrue(Path(done.stdout.strip()).is_file())
            self.assertEqual("WARNING" in done.stderr, session == SPLIT)
        saved = [json.loads(p.read_text()) for p in sorted(out.glob("*.json"))]
        self.assertTrue(all("session_project_dirs" in d for d in saved))
        done = self.run_checkpoint("--aggregate-dir", str(out))
        self.assertEqual(done.returncode, 0, done.stderr)
        aggregate = json.loads(done.stdout)
        self.assertEqual((aggregate["sessions"], aggregate["children_responses"]), (2, 5))
        self.assertEqual(Decimal(aggregate["children_usd"]), Decimal("12.505"))

    def test_an_empty_extra_uuid_folder_is_not_a_split(self):
        new = self.projects / "-demo-new"
        write_records(new / (SPLIT + ".jsonl"), [priced_parent("p1")])
        write_records(new / SPLIT / "subagents" / "agent-new.jsonl", [priced_child("n1")])
        (self.projects / "-demo-empty" / SPLIT / "subagents").mkdir(parents=True)
        write_records(self.projects / "-demo-meta" / SPLIT / "subagents" / "meta.json", [{}])
        doc, err = self.capture(SPLIT)
        self.assertEqual(len(doc["source_coverage"]), 2)
        self.assertEqual(doc["session_project_dirs"], [os.path.realpath(new)])
        self.assertEqual(doc["quality"]["split_project_dirs"], 0)
        self.assertNotIn("WARNING", err)

    def test_explicit_path_outside_the_projects_dir_keeps_its_sibling_children(self):
        outside = self.root / "outside"
        write_records(outside / (SPLIT + ".jsonl"), [priced_parent("p1")])
        write_records(outside / SPLIT / "subagents" / "agent.jsonl", [priced_child("o1")])
        doc, err = self.capture(outside / (SPLIT + ".jsonl"))
        self.assertEqual(len(doc["source_coverage"]), 2)
        self.assertEqual(doc["children"]["responses"], 1)
        self.assertEqual(doc["session_project_dirs"], [os.path.realpath(outside)])
        self.assertEqual(doc["quality"]["split_project_dirs"], 0)
        self.assertNotIn("WARNING", err)

    def test_one_dir_reached_through_two_roots_is_counted_once(self):
        new = self.projects / "-demo-new"
        write_records(new / (SPLIT + ".jsonl"), [priced_parent("p1")])
        write_records(new / SPLIT / "subagents" / "agent.jsonl", [priced_child("n1")])
        alias = self.projects / "-demo-alias"
        alias.mkdir()
        os.symlink(new / SPLIT, alias / SPLIT)
        doc, err = self.capture(SPLIT)
        self.assertEqual(len(doc["source_coverage"]), 2)
        self.assertEqual(doc["children"]["responses"], 1)
        self.assertEqual(doc["session_project_dirs"], [os.path.realpath(new)])
        self.assertEqual(doc["quality"]["split_project_dirs"], 0)
        self.assertNotIn("WARNING", err)

    def test_children_only_in_the_old_dir_still_split_and_count_every_file(self):
        # the commonest recycle shape: the dir the transcript moved to holds no child at all
        new, old = self.projects / "-demo-new", self.projects / "-demo-old"
        write_records(new / (SPLIT + ".jsonl"), [priced_parent("p1")])
        write_records(old / SPLIT / "subagents" / "agent-a.jsonl", [priced_child("a1")])
        write_records(old / SPLIT / "subagents" / "agent-b.jsonl",
                      [priced_child("b1"), priced_child("b2")])
        doc, err = self.capture(SPLIT)
        self.assertEqual(len(doc["source_coverage"]), 3)
        self.assertEqual(doc["children"]["responses"], 3)
        dirs = sorted(os.path.realpath(d) for d in (new, old))
        self.assertEqual(doc["session_project_dirs"], dirs)
        self.assertEqual(doc["quality"]["split_project_dirs"], 2)
        self.assertIn("found in 2 project dirs", err)
        self.assertEqual(err.splitlines()[1:3],
                         [f"  {d}" + ("  (main transcript)" if d == os.path.realpath(new) else "")
                          for d in dirs])

    def test_a_three_dir_session_lists_every_dir_and_says_three(self):
        mid, aaa, zzz = (self.projects / n for n in ("-demo-mid", "-demo-aaa", "-demo-zzz"))
        write_records(mid / (SPLIT + ".jsonl"), [priced_parent("p1")])
        write_records(aaa / SPLIT / "subagents" / "agent-a.jsonl", [priced_child("a1")])
        write_records(zzz / SPLIT / "subagents" / "agent-z.jsonl", [priced_child("z1")])
        doc, err = self.capture(SPLIT)
        dirs = [os.path.realpath(d) for d in (aaa, mid, zzz)]
        self.assertEqual(doc["session_project_dirs"], dirs)
        self.assertEqual(doc["quality"]["split_project_dirs"], 3)
        self.assertIn("found in 3 project dirs", err)
        self.assertEqual(err.splitlines()[1:4],
                         [f"  {dirs[0]}", f"  {dirs[1]}  (main transcript)", f"  {dirs[2]}"])

    def test_coverage_is_in_path_component_order_not_string_order(self):
        # `-Users-x-repo` beside `-Users-x-repo--claude-worktrees-w1`: by components the
        # shorter name comes first, as a string the worktree does ("-" sorts below "/")
        repo = self.projects / "-Users-x-repo"
        worktree = self.projects / "-Users-x-repo--claude-worktrees-w1"
        write_records(repo / (SPLIT + ".jsonl"), [priced_parent("p1")])
        write_records(repo / SPLIT / "subagents" / "agent-r.jsonl", [priced_child("r1")])
        write_records(worktree / SPLIT / "subagents" / "agent-w.jsonl", [priced_child("w1")])
        write_records(worktree / SPLIT / "subagents" / "agent-w2.jsonl", [priced_child("w2")])
        doc, _ = self.capture(SPLIT)
        paths = [c["path"] for c in doc["source_coverage"]][1:]
        self.assertEqual(paths, [str(repo / SPLIT / "subagents" / "agent-r.jsonl"),
                                 str(worktree / SPLIT / "subagents" / "agent-w.jsonl"),
                                 str(worktree / SPLIT / "subagents" / "agent-w2.jsonl")])
        self.assertNotEqual(paths, sorted(paths))      # the fixture can tell the two orders apart
        self.assertEqual(paths, sorted(paths, key=lambda f: Path(f).parts))

    def test_a_bad_byte_is_parsed_with_replacement_and_the_file_still_hashes_as_raw_bytes(self):
        main = self.projects / "-demo-new" / (SPLIT + ".jsonl")
        write_records(main, [priced_parent("p1")])
        child = main.with_suffix("") / "subagents" / "agent.jsonl"
        child.parent.mkdir(parents=True)
        good = lambda tag: (json.dumps(priced_child(tag)) + "\n").encode()
        raw = good("c1") + b"\xff\xfe not json\n" + good("c2") + b'{"x": "\xc3'   # cut inside a 2-byte char
        child.write_bytes(raw)
        doc, _ = self.capture(main)
        self.assertEqual(doc["children"]["responses"], 2)
        entry = doc["source_coverage"][1]
        self.assertEqual((entry["bytes"], entry["sha256"]),
                         (len(raw), hashlib.sha256(raw).hexdigest()))


    def test_a_valid_record_with_a_stray_bad_byte_in_a_string_is_counted_not_skipped(self):
        # The line is valid JSON once the byte is replaced, so the replacement decode counts
        # the response; a `continue` in its place would drop it (and disagree with the row).
        main = self.projects / "-demo-new" / (SPLIT + ".jsonl")
        write_records(main, [priced_parent("p1")])
        child = main.with_suffix("") / "subagents" / "agent.jsonl"
        child.parent.mkdir(parents=True)
        record = dict(priced_child("c2"), note="before-MARK-after")
        stray = (json.dumps(priced_child("c1")) + "\n").encode() + \
            (json.dumps(record) + "\n").encode().replace(b"MARK", b"\xff")
        with self.assertRaises(UnicodeDecodeError):
            json.loads(stray.splitlines()[1])          # the fixture really needs the fallback
        child.write_bytes(stray)
        doc, _ = self.capture(main)
        self.assertEqual(doc["children"]["responses"], 2)
        self.assertEqual(doc["source_coverage"][1]["sha256"], hashlib.sha256(stray).hexdigest())
        row = self.run_row(main)
        self.assertEqual(row.returncode, 0, row.stderr)
        self.assertEqual(self.checkpoint_figures(doc), self.row_figures(row))

    def test_session_project_dirs_holds_the_realpath_of_a_symlinked_transcript_dir(self):
        target = self.projects / "-demo-target"
        target.mkdir()
        link = self.projects / "-demo-link"
        os.symlink(target, link)
        main = link / (SPLIT + ".jsonl")
        write_records(main, [priced_parent("p1")])
        doc, _ = self.capture(main)                       # one dir: no split
        self.assertEqual(doc["session_project_dirs"], [os.path.realpath(target)])
        self.assertEqual(doc["quality"]["split_project_dirs"], 0)
        # a child in another dir splits it; the link's own spelling must not appear
        write_records(self.projects / "-demo-old" / SPLIT / "subagents" / "agent.jsonl", [priced_child("c1")])
        doc, _ = self.capture(main)
        self.assertEqual(doc["session_project_dirs"],
                         sorted([os.path.realpath(target), os.path.realpath(self.projects / "-demo-old")]))
        self.assertEqual(doc["quality"]["split_project_dirs"], 2)


class ChildScanAgreementTests(ScanFixture):
    """usage-checkpoint.py and usage-benchmark-row.py read children through one walker, so
    for the same session they read the same files and price the same children, or both
    refuse (skill-templates#377, first acceptance item)."""
    def sid(self, index):
        return "7e7e7e7e-0000-4000-8000-%012d" % index

    def main_transcript(self, sid, project="-demo-new", parents=("p1",)):
        main = self.projects / project / (sid + ".jsonl")
        write_records(main, [priced_parent(sid + tag) for tag in parents])
        return main

    def subagents(self, sid, project="-demo-new"):
        path = self.projects / project / sid / "subagents"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def build_recycled(self, sid):
        return self.recycled_session(sid)[0] / (sid + ".jsonl")

    def build_old_only(self, sid):
        main = self.main_transcript(sid)
        write_records(self.subagents(sid, "-demo-old") / "agent-a.jsonl", [priced_child(sid + "a")])
        write_records(self.subagents(sid, "-demo-old") / "agent-b.jsonl",
                      [priced_child(sid + "b1"), priced_child(sid + "b2")])
        return main

    def build_three_dirs(self, sid):
        main = self.main_transcript(sid, "-demo-mid")
        write_records(self.subagents(sid, "-demo-aaa") / "agent-a.jsonl", [priced_child(sid + "a")])
        write_records(self.subagents(sid, "-demo-zzz") / "agent-z.jsonl", [priced_child(sid + "z")])
        return main

    def build_dir_named_jsonl(self, sid):
        main = self.main_transcript(sid)
        write_records(self.subagents(sid) / "nested.jsonl" / "agent.jsonl", [priced_child(sid + "n")])
        return main

    def build_symlinked_dir(self, sid):
        main = self.main_transcript(sid)
        write_records(self.subagents(sid) / "agent-real.jsonl", [priced_child(sid + "r")])
        write_records(self.root / "elsewhere" / "x.jsonl", [priced_child(sid + "x")])
        os.symlink(self.root / "elsewhere", self.subagents(sid) / "link.jsonl")
        return main

    def build_symlinked_file(self, sid):
        main = self.main_transcript(sid)
        write_records(self.subagents(sid) / "agent-real.jsonl", [priced_child(sid + "r")])
        write_records(self.root / "elsewhere" / "target.jsonl", [priced_child(sid + "t")])
        os.symlink(self.root / "elsewhere" / "target.jsonl", self.subagents(sid) / "alias.jsonl")
        return main

    def build_dangling_symlink(self, sid):
        main = self.main_transcript(sid)
        write_records(self.subagents(sid) / "agent-real.jsonl", [priced_child(sid + "r")])
        os.symlink(self.root / "missing.jsonl", self.subagents(sid) / "dangling.jsonl")
        return main

    def build_bad_byte(self, sid):
        main = self.main_transcript(sid)
        child = self.subagents(sid) / "agent.jsonl"
        good = lambda tag: (json.dumps(priced_child(sid + tag)) + "\n").encode()
        child.write_bytes(good("c1") + b"\xff\xfe\n" + good("c2"))
        return main

    def build_cut_tail(self, sid):
        main = self.projects / "-demo-new" / (sid + ".jsonl")
        write_records(main, [priced_parent(sid + "p1")])
        main.write_bytes(main.read_bytes() + b'{"type": "assistant", "x": "\xc3')
        child = self.subagents(sid) / "agent.jsonl"
        write_records(child, [priced_child(sid + "c1")])
        child.write_bytes(child.read_bytes() + b'{"x": "\xe2\x82')
        return main

    def build_unreadable_subdir(self, sid):
        main = self.main_transcript(sid)
        write_records(self.subagents(sid) / "agent-real.jsonl", [priced_child(sid + "r")])
        write_records(self.subagents(sid) / "workflows" / "agent-w.jsonl", [priced_child(sid + "w")])
        unreadable(self, self.subagents(sid) / "workflows")
        return main

    def build_unreadable_root(self, sid):
        main = self.main_transcript(sid)
        write_records(self.subagents(sid) / "agent-real.jsonl", [priced_child(sid + "r")])
        unreadable(self, self.subagents(sid))
        return main

    def build_unreadable_old_root(self, sid):
        main = self.build_recycled(sid)
        unreadable(self, self.projects / "-demo-aaa-old" / sid / "subagents")
        return main

    def test_both_scripts_read_the_same_files_and_agree_on_the_children(self):
        agree = [("recycled", self.build_recycled, 3, 4), ("old dir only", self.build_old_only, 2, 3),
                 ("three dirs", self.build_three_dirs, 2, 2),
                 ("a directory named x.jsonl is descended", self.build_dir_named_jsonl, 1, 1),
                 ("a symlinked directory is not followed", self.build_symlinked_dir, 1, 1),
                 ("a symlinked file counts", self.build_symlinked_file, 2, 2),
                 ("a bad byte is not a refusal", self.build_bad_byte, 1, 2),
                 ("a line cut inside a multi-byte character", self.build_cut_tail, 1, 1)]
        refuse = [("a dangling symlink", self.build_dangling_symlink),
                  ("an unreadable subdirectory", self.build_unreadable_subdir),
                  ("an unreadable root", self.build_unreadable_root),
                  ("an unreadable root in the old dir", self.build_unreadable_old_root)]
        for index, (name, build, files, children) in enumerate(agree):
            with self.subTest(name):
                main = build(self.sid(index))
                cp, row = self.run_checkpoint("--session", str(main)), self.run_row(main)
                self.assertEqual((cp.returncode, row.returncode), (0, 0), (cp.stderr, row.stderr))
                figures = self.checkpoint_figures(json.loads(cp.stdout))
                self.assertEqual(figures, self.row_figures(row))
                self.assertEqual((figures["files"], figures["children"]), (files, children))
        for index, (name, build) in enumerate(refuse, len(agree)):
            with self.subTest(name):   # a builder that chmods skips its own subtest where chmod is inert
                main = build(self.sid(index))
                cp, row = self.run_checkpoint("--session", str(main)), self.run_row(main)
                self.assertEqual((cp.returncode, cp.stdout), (1, ""))
                self.assertTrue(cp.stderr.startswith("REFUSE:"), cp.stderr)
                self.assertEqual((row.returncode, row.stdout), (1, ""))
                self.assertIn("REFUSE: cannot measure subagents:", row.stderr)


class SessionChildFilesTests(SessionFixture):
    def tree(self, *names):
        for name in names:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n")
        return [str(self.root / n) for n in names]

    def test_files_sort_globally_by_path_components_across_every_root(self):
        self.tree("z-root/m.jsonl", "a-root/a/x.jsonl", "a-root/a-b.jsonl")
        roots = [str(self.root / "z-root"), str(self.root / "a-root")]      # not in sorted order
        files, holding = usage_accounting.session_child_files(roots)
        self.assertEqual(files, [str(self.root / "a-root" / "a" / "x.jsonl"),
                                 str(self.root / "a-root" / "a-b.jsonl"),
                                 str(self.root / "z-root" / "m.jsonl")])
        self.assertEqual(files, sorted(files, key=lambda f: Path(f).parts))
        self.assertNotEqual(files, sorted(files))      # string order would swap the first two
        self.assertEqual(holding, roots)

    def test_only_roots_holding_a_jsonl_file_are_holders_in_input_order(self):
        self.tree("held-b/x.jsonl", "notes/readme.txt", "held-a/deep/er/y.jsonl")
        (self.root / "empty").mkdir()
        roots = [str(self.root / n) for n in ("held-b", "empty", "notes", "held-a")]
        files, holding = usage_accounting.session_child_files(roots)
        self.assertEqual(holding, [roots[0], roots[3]])
        self.assertEqual(len(files), 2)
        self.assertEqual(usage_accounting.session_child_files([]), ([], []))

    def test_a_dangling_symlink_is_listed_and_a_symlinked_directory_is_not_followed(self):
        self.tree("root/real.jsonl", "elsewhere/x.jsonl")
        os.symlink(self.root / "missing.jsonl", self.root / "root" / "dangling.jsonl")
        os.symlink(self.root / "elsewhere", self.root / "root" / "link.jsonl")
        files, _ = usage_accounting.session_child_files([str(self.root / "root")])
        self.assertEqual([Path(f).name for f in files], ["dangling.jsonl", "real.jsonl"])

    def test_an_unreadable_directory_raises_instead_of_undercounting(self):
        self.tree("root/real.jsonl", "root/locked/hidden.jsonl")
        unreadable(self, self.root / "root" / "locked")
        with self.assertRaises(OSError):
            usage_accounting.session_child_files([str(self.root / "root")])


class SessionDiscoveryTests(SessionFixture):
    def roots(self, transcript):
        return usage_accounting.session_subagent_roots(transcript)

    def sub(self, project, session=SPLIT):
        path = self.projects / project / session / "subagents"
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def test_roots_are_the_sibling_first_then_every_project_dir_sorted(self):
        for project in ("-z", "-m", "-c", "-a", "-k"):
            self.sub(project)
        self.sub("-a", FOREIGN)
        transcript = self.projects / "-c" / (SPLIT + ".jsonl")
        roots, main_dir = self.roots(str(transcript))
        self.assertEqual(roots, [self.sub("-c")] + [self.sub(p) for p in ("-a", "-k", "-m", "-z")])
        self.assertEqual(main_dir, os.path.realpath(self.projects / "-c"))
        self.assertEqual(self.roots(transcript), (roots, main_dir))

    def test_only_existing_directories_are_roots(self):
        (self.projects / "-p" / (SPLIT + "x") / "subagents").mkdir(parents=True)  # another id
        (self.projects / "-q" / SPLIT).mkdir(parents=True)                        # no subagents
        (self.projects / "-r" / SPLIT).mkdir(parents=True)
        (self.projects / "-r" / SPLIT / "subagents").write_text("a file, not a directory")
        roots, main_dir = self.roots(self.projects / "-p" / (SPLIT + ".jsonl"))
        self.assertEqual(roots, [])
        self.assertEqual(main_dir, os.path.realpath(self.projects / "-p"))

    def test_path_outside_the_projects_dir_keeps_its_sibling_with_no_projects_dir_at_all(self):
        outside = self.root / "outside"
        (outside / SPLIT / "subagents").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(self.root / "no-such-home")}):
            roots, main_dir = self.roots(str(outside / (SPLIT + ".jsonl")))
        self.assertEqual(roots, [str(outside / SPLIT / "subagents")])
        self.assertEqual(main_dir, os.path.realpath(outside))

    def test_roots_dedupe_by_realpath_and_keep_the_first_spelling(self):
        real = self.sub("-new")
        alias = self.projects / "-alias"
        alias.mkdir()
        os.symlink(self.projects / "-new" / SPLIT, alias / SPLIT)
        roots, _ = self.roots(self.projects / "-new" / (SPLIT + ".jsonl"))
        self.assertEqual(roots, [real])
        # Addressed through the alias, the alias is the spelling that survives.
        roots, _ = self.roots(alias / (SPLIT + ".jsonl"))
        self.assertEqual(roots, [str(alias / SPLIT / "subagents")])

    def test_main_dir_is_the_realpath_of_the_transcripts_directory(self):
        real = self.projects / "-real"
        real.mkdir()
        os.symlink(real, self.projects / "-link")
        _, main_dir = self.roots(self.projects / "-link" / (SPLIT + ".jsonl"))
        self.assertEqual(main_dir, os.path.realpath(real))
        self.assertNotEqual(main_dir, str(self.projects / "-link"))

    def test_the_session_id_is_glob_escaped(self):
        # A metacharacter in the transcript's own name must match itself and nothing else.
        for stem, foreign in (("sess-*", "sess-other"), ("ab[cd]", "abc")):
            with self.subTest(stem=stem):
                literal = self.sub("-p", stem)
                self.sub("-p", foreign)
                roots, _ = self.roots(self.projects / "-p" / (stem + ".jsonl"))
                self.assertEqual(roots, [literal])
                other = self.sub("-q", stem)
                roots, _ = self.roots(self.projects / "-p" / (stem + ".jsonl"))
                self.assertEqual(roots, [literal, other])

    def test_a_transcript_with_no_id_in_its_name_has_no_roots(self):
        # a file literally called `.jsonl` has an empty id, which would widen the glob to
        # every projects/*/subagents
        (self.projects / "-p" / "subagents").mkdir(parents=True)
        (self.projects / "-q" / "subagents").mkdir(parents=True)
        roots, main_dir = self.roots(self.projects / "-p" / ".jsonl")
        self.assertEqual(roots, [])
        self.assertEqual(main_dir, os.path.realpath(self.projects / "-p"))

    def test_a_home_with_glob_metacharacters_still_finds_the_projects(self):
        home = self.root / "h[1]*"
        for project in ("-a", "-b"):
            (home / ".claude" / "projects" / project / SPLIT / "subagents").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            roots, _ = self.roots(self.root / "elsewhere" / (SPLIT + ".jsonl"))
        self.assertEqual(roots, [str(home / ".claude" / "projects" / p / SPLIT / "subagents")
                                 for p in ("-a", "-b")])


class SplitRuleTests(SessionFixture):
    def holder(self, project):
        path = self.projects / project / SPLIT / "subagents"
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def main_dir(self, project):
        return os.path.realpath(self.projects / project)

    def test_no_holder_or_only_the_main_dir_is_not_a_split(self):
        main = self.main_dir("-main")
        self.assertEqual(usage_accounting.split_project_dirs([], main), [])
        self.assertEqual(usage_accounting.split_project_dirs([self.holder("-main")], main), [])

    def test_a_child_in_another_dir_splits_and_names_the_main_dir_too(self):
        main = self.main_dir("-main")
        # Every child in the old dir: the main transcript's own dir holds none, and
        # still belongs in the listing.
        self.assertEqual(usage_accounting.split_project_dirs([self.holder("-old")], main),
                         sorted([main, self.main_dir("-old")]))
        self.assertEqual(usage_accounting.split_project_dirs(
            [self.holder("-main"), self.holder("-old")], main),
            sorted([main, self.main_dir("-old")]))

    def test_the_result_is_sorted_whatever_order_the_holders_arrive_in(self):
        names = ["-d%02d" % i for i in range(12)]
        main = self.main_dir("-d05")
        holders = [self.holder(n) for n in reversed(names)]
        want = sorted(self.main_dir(n) for n in names)
        self.assertEqual(usage_accounting.split_project_dirs(holders, main), want)
        self.assertEqual(usage_accounting.split_project_dirs(holders[::-1], main), want)

    def test_holders_compare_by_realpath_and_repeat_roots_count_once(self):
        main = self.main_dir("-main")
        link = self.projects / "-link"
        os.symlink(self.projects / "-main", link)
        via_link = str(link / SPLIT / "subagents")
        self.holder("-main")
        self.assertEqual(usage_accounting.split_project_dirs([via_link], main), [])
        old = self.holder("-old")
        self.assertEqual(usage_accounting.split_project_dirs([old, old, via_link], main),
                         sorted([main, self.main_dir("-old")]))


class TrendDailyTimezoneTests(SessionFixture):
    def setUp(self):
        super().setUp()
        self.hist = self.home / ".claude" / "usage-history"
        self.hist.mkdir()
        self.snapshot = self.hist / "daily-v3-test.json"
        self.machine_file = self.home / ".claude" / "machine-name"
        self.trend = load("usage_trend_daily_timezone", HERE / "usage-trend.py")

    def transcript(self, stamps):
        write_records(self.projects / "demo" / "events.jsonl", [
            rec(stamp, f"r-{i}", f"m-{i}", "claude-opus-5-5", 100, stop="end_turn")
            for i, stamp in enumerate(stamps)
        ])

    def cli(self, *args, zone="UTC"):
        env = dict(os.environ, HOME=str(self.home), TZ=zone)
        return subprocess.run([sys.executable, "-B", str(HERE / "usage-trend.py"), *args],
                              env=env, cwd=self.home, text=True, capture_output=True, timeout=30)

    def daily_json(self, zone="UTC"):
        self.machine_file.write_text("test\n")
        result = self.cli("--no-sync", "--json", zone=zone)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), result.stderr

    def file_state(self):
        return {str(path.relative_to(self.home)): (
                    path.read_bytes() if path.is_file() else None, path.stat().st_mtime_ns)
                for path in self.home.rglob("*")}

    def test_distinct_instants_keep_their_pacific_day_across_host_timezone_changes(self):
        self.transcript(["2026-09-01T05:00:00Z", "2026-09-01T20:00:00Z"])
        baseline, _ = self.daily_json(zone="America/Los_Angeles")
        original = self.snapshot.read_bytes()
        for zone in ("Pacific/Auckland", "UTC", "America/Los_Angeles"):
            with self.subTest(zone=zone):
                result, stderr = self.daily_json(zone=zone)
                self.assertEqual(result, baseline)
                self.assertEqual(self.snapshot.read_bytes(), original)
                self.assertEqual(stderr, "")
        self.assertEqual({day: row["requests"] for day, row in baseline.items()},
                         {"2026-08-31": 1, "2026-09-01": 1})
        self.assertEqual(sum(row["output_tokens"] for row in baseline.values()), 200)
        self.assertAlmostEqual(sum(row["cost"] for row in baseline.values()), 0.004)
        self.assertFalse(any("requests_not_rescanned" in row for row in baseline.values()))
        self.assertEqual(json.loads(original)["basis"], {
            "schema": "usage-trend/daily-v3", "bucket_timezone": "America/Los_Angeles",
            "bucket_boundary": "00:00",
        })

    def test_pacific_midnight_tracks_spring_and_fall_offsets(self):
        self.transcript([
            "2026-03-08T07:59:59Z", "2026-03-08T08:00:00Z",
            "2026-03-09T06:59:59Z", "2026-03-09T07:00:00Z",
            "2026-11-01T06:59:59Z", "2026-11-01T07:00:00Z",
            "2026-11-01T01:30:00-07:00", "2026-11-01T08:30:00Z",
            "2026-11-01T01:30:00-08:00",
            "2026-11-02T07:59:59Z", "2026-11-02T08:00:00Z",
        ])
        result, _ = self.daily_json(zone="Pacific/Auckland")
        self.assertEqual({day: row["requests"] for day, row in result.items()}, {
            "2026-03-07": 1, "2026-03-08": 2, "2026-03-09": 1,
            "2026-10-31": 1, "2026-11-01": 5, "2026-11-02": 1,
        })

    def test_daily_omits_offsetless_timestamps_and_counts_them_on_stderr(self):
        self.transcript(["2026-09-01T05:00:00", "2026-09-01", "2026-09-01T05:00:00Z"])
        for zone in ("America/Los_Angeles", "Pacific/Auckland", "UTC"):
            with self.subTest(zone=zone):
                result, stderr = self.daily_json(zone=zone)
                self.assertEqual({day: row["requests"] for day, row in result.items()},
                                 {"2026-08-31": 1})
                self.assertIn("2 daily usage records excluded from totals", stderr)
                self.assertIn("timestamps lack a UTC offset", stderr)

    def test_offsetless_copies_cannot_displace_an_eligible_response(self):
        aware = rec("2026-09-01T05:00:00Z", "r-mixed", "m-mixed", "claude-opus-5-5",
                    100, stop="end_turn")
        for zone in ("America/Los_Angeles", "Pacific/Auckland", "UTC"):
            for offsetless_tokens in (100, 200):
                offsetless = rec("2026-09-01T06:00:00", "r-mixed", "m-mixed",
                                 "claude-opus-5-5", offsetless_tokens, stop="end_turn")
                for records in ([aware, offsetless], [offsetless, aware]):
                    with self.subTest(zone=zone, offsetless_tokens=offsetless_tokens,
                                      offsetless_first=records[0] is offsetless):
                        self.snapshot.unlink(missing_ok=True)
                        write_records(self.projects / "demo" / "events.jsonl", records)
                        result, stderr = self.daily_json(zone=zone)
                        self.assertEqual(list(result), ["2026-08-31"])
                        row = result["2026-08-31"]
                        self.assertEqual((row["requests"], row["output_tokens"]), (1, 100))
                        self.assertAlmostEqual(row["cost"], 0.002)
                        self.assertIn("1 daily usage records excluded from totals", stderr)

    def test_undated_full_pair_links_aware_one_id_copies_without_contributing_usage(self):
        # The full pair is the only link between the request-only and message-only records.
        partial = rec("2026-09-01T05:00:00Z", "r-link", None, "claude-opus-5-5", 100)
        complete = rec("2026-09-01T05:00:00Z", None, "m-link", "claude-opus-5-5",
                       120, stop="end_turn")
        for zone in ("America/Los_Angeles", "Pacific/Auckland", "UTC"):
            for offsetless_tokens in (40, 120, 500):
                link = rec("2026-09-01T06:00:00", "r-link", "m-link", "claude-opus-5-5",
                           offsetless_tokens, stop="end_turn")
                for order, copies in enumerate(permutations((partial, complete, link))):
                    with self.subTest(zone=zone, offsetless_tokens=offsetless_tokens, order=order):
                        self.snapshot.unlink(missing_ok=True)
                        write_records(self.projects / "demo" / "events.jsonl", copies)
                        result, stderr = self.daily_json(zone=zone)
                        self.assertEqual(list(result), ["2026-08-31"])
                        row = result["2026-08-31"]
                        self.assertEqual((row["requests"], row["output_tokens"]), (1, 120))
                        self.assertAlmostEqual(row["cost"], 0.0024)
                        self.assertIn("1 daily usage records excluded from totals", stderr)

    def test_undated_only_response_does_not_create_a_daily_bucket(self):
        for zone in ("America/Los_Angeles", "Pacific/Auckland", "UTC"):
            with self.subTest(zone=zone):
                self.snapshot.unlink(missing_ok=True)
                records = [
                    rec("2026-09-01T06:00:00", "r-undated", "m-undated", "claude-opus-5-5",
                        100, stop="end_turn"),
                    rec("unparseable", "r-undated", None, "claude-unknown", 250, stop="end_turn"),
                    rec(None, None, "m-undated", "claude-opus-5-5", 500, stop="end_turn"),
                ]
                write_records(self.projects / "demo" / "events.jsonl", records)
                result, stderr = self.daily_json(zone=zone)
                self.assertEqual(result, {})
                self.assertEqual(json.loads(self.snapshot.read_text())["records"], {})
                self.assertIn("1 daily usage records excluded from totals", stderr)

    def test_undated_full_pair_does_not_resolve_an_ambiguous_alias(self):
        records = [
            rec("2026-09-01T06:00:00", "r-ambiguous", "m-undated", "claude-opus-5-5",
                500, stop="end_turn"),
            rec("2026-09-01T05:00:00Z", "r-ambiguous", "m-dated", "claude-opus-5-5",
                100, stop="end_turn"),
            rec("2026-09-01T20:00:00Z", "r-ambiguous", None, "claude-opus-5-5",
                250, stop="end_turn"),
        ]
        for zone in ("America/Los_Angeles", "Pacific/Auckland", "UTC"):
            with self.subTest(zone=zone):
                self.snapshot.unlink(missing_ok=True)
                write_records(self.projects / "demo" / "events.jsonl", records)
                result, stderr = self.daily_json(zone=zone)
                self.assertEqual(list(result), ["2026-08-31"])
                row = result["2026-08-31"]
                self.assertEqual((row["requests"], row["output_tokens"]), (1, 100))
                self.assertIn("1 ambiguous IDs", stderr)

    def assert_blocked_before_side_effects(self, path, diagnostic):
        (self.hist / ".git").mkdir(exist_ok=True)
        before = self.file_state()
        with mock.patch.object(sys, "argv", ["usage-trend.py"]), \
                mock.patch.object(self.trend, "machine_name") as machine, \
                mock.patch.object(self.trend, "git") as git, \
                mock.patch.object(self.trend, "scan") as scan, \
                mock.patch.object(self.trend, "write_atomic") as write:
            with self.assertRaisesRegex(SystemExit, diagnostic):
                self.trend.main()
            for action in (machine, git, scan, write):
                action.assert_not_called()
        result = self.cli("--json")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn(path.name, result.stderr)
        self.assertRegex(result.stderr, diagnostic)
        self.assertEqual(self.file_state(), before)

    def test_legacy_daily_files_block_daily_mode_and_leave_every_file_untouched(self):
        self.transcript(["2026-09-01T05:00:00Z"])
        write_daily_fixture(self.snapshot, {})
        for name in ("daily-test.json", "daily-v2-test.json", "daily-other.json", "daily-v2-other.json"):
            with self.subTest(name=name):
                path = self.hist / name
                path.write_bytes(b"not JSON" if name == "daily-other.json" else b"{}")
                try:
                    self.assert_blocked_before_side_effects(path, "incompatible legacy daily snapshots")
                finally:
                    path.unlink()
        self.assertFalse(self.machine_file.exists())

    def test_incompatible_or_corrupt_versioned_snapshots_block_daily_even_on_other_machines(self):
        write_daily_fixture(self.snapshot, {})
        document = json.loads(self.snapshot.read_text())
        cases = (
            (self.snapshot.name, "incompatible daily basis", json.dumps({"records": {}})),
            ("daily-v3-other.json", "incompatible daily basis",
             json.dumps({**document, "basis": {**document["basis"], "bucket_timezone": "UTC"}})),
            ("daily-v3-other.json", "incompatible daily basis",
             json.dumps({**document, "basis": {**document["basis"], "bucket_boundary": "15:59"}})),
            (self.snapshot.name, "cannot read daily snapshot", '{"records":'),
            (self.snapshot.name, "duplicate JSON key",
             json.dumps(document)[:-1] + ', "basis": ' + json.dumps(document["basis"]) + '}'),
            ("daily-v3-other.json", "corrupt daily snapshot",
             json.dumps({**document, "records": []})),
            ("daily-v3-other.json", "corrupt daily snapshot",
             json.dumps({**document, "records": {
                 "2026-09-01": {"rate_card": RATE_CARD_VERSION, "requests": "twenty"},
             }})),
        )
        for name, diagnostic, content in cases:
            with self.subTest(name=name, diagnostic=diagnostic):
                path = self.hist / name
                path.write_text(content)
                try:
                    self.assert_blocked_before_side_effects(path, diagnostic)
                finally:
                    path.unlink()
                    write_daily_fixture(self.snapshot, {})

    def test_fractional_or_missing_observation_counts_refuse_the_daily_snapshot(self):
        cases = [
            (self.snapshot, {"requests": 1.5}, "invalid daily count"),
            (self.hist / "daily-v3-other.json", {"cost": 0.01}, "missing positive daily response count"),
            (self.snapshot, {"requests": 0, "unpriced_responses": 0},
             "missing positive daily response count"),
        ]
        for field in ("output_tokens", "cache_read_tokens", "cache_ttl_unknown_tokens",
                      "sessions", "requests_not_rescanned", "unpriced_responses",
                      "geo_unknown_responses", "token_observed_responses"):
            cases.append((self.hist / "daily-v3-other.json", {"requests": 1, field: 0.5},
                          "invalid daily count"))
        for path, counts, diagnostic in cases:
            with self.subTest(name=path.name, counts=counts):
                write_daily_fixture(path, {"2026-09-01": {"rate_card": RATE_CARD_VERSION, **counts}})
                try:
                    self.assert_blocked_before_side_effects(path, diagnostic)
                finally:
                    path.unlink()

    def test_accepts_integral_counts_fractional_costs_and_sparse_rate_card_rows(self):
        write_daily_fixture(self.snapshot, {
            "2026-08-30": {"rate_card": RATE_CARD_VERSION, "unpriced_responses": 2.0},
            "2026-08-31": {"rate_card": RATE_CARD_VERSION, "requests": 1.0, "cost": 0.00125},
            "2026-09-01": {"rate_card": "older-card", "requests_not_rescanned": 3.0},
        })
        result, stderr = self.daily_json()
        self.assertEqual(stderr, "")
        self.assertEqual(result["2026-08-30"]["unpriced_responses"], 2)
        self.assertEqual(result["2026-08-31"]["cost"], 0.00125)
        self.assertEqual(result["2026-09-01"]["requests_not_rescanned"], 3)
        self.assertFalse(result["2026-09-01"]["transcripts_left"])

    def test_rechecks_history_if_sync_introduces_legacy_data(self):
        legacy = self.hist / "daily-v2-other.json"
        with mock.patch.object(sys, "argv", ["usage-trend.py"]), \
                mock.patch.object(self.trend, "has_remote", return_value=True), \
                mock.patch.object(self.trend, "sync_pull", side_effect=lambda: legacy.write_bytes(b"{}")), \
                mock.patch.object(self.trend, "scan") as scan, \
                mock.patch.object(self.trend, "sync_push") as push:
            with self.assertRaisesRegex(SystemExit, legacy.name):
                self.trend.main()
            scan.assert_not_called()
            push.assert_not_called()
        self.assertFalse(self.machine_file.exists())
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(legacy.read_bytes(), b"{}")

    def test_daily_legacy_snapshots_do_not_block_weekly_mode(self):
        path = self.hist / "daily-v2-other.json"
        path.write_bytes(b"not JSON")
        self.machine_file.write_text("test\n")
        self.transcript(["2026-09-02T22:58:59Z", "2026-09-02T22:59:00Z"])
        before = self.file_state()
        result = self.cli("--week", zone="Pacific/Auckland")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2026-09-02", result.stdout)
        self.assertIn("2026-09-09", result.stdout)
        self.assertEqual(self.file_state(), before)


class TrendPartialPeriodTests(SessionFixture):
    """usage-trend.py after a rate-card change (skill-templates#392): a period whose transcripts
    are partly pruned is repriced from what is left, and must say so. The module is loaded under
    the temporary HOME, so its ROOT, HIST_DIR, vault file and machine name all live in it."""
    WEEK = "2026-09-02"                  # 2026-09-01 and 2026-09-02 (before 15:59 PT) are inside it
    TS = "2026-09-01T12:00:00Z"
    OLD_DOLLARS = 987654.5               # sentinel: a leak prints as $987,654 or 987654.50
    UNKNOWN_MODEL = "claude-unknown-9"   # not in RATES: its responses are read but unpriced

    def setUp(self):
        super().setUp()
        (self.home / ".claude" / "machine-name").write_text("test\n")
        self.trend = load("usage_trend_partial_periods", HERE / "usage-trend.py")
        self.assertEqual(self.trend.HIST_DIR, self.home / ".claude" / "usage-history")
        self.hist = self.trend.HIST_DIR
        self.hist.mkdir(parents=True)
        self.day = pacific_day(self.TS)

    def transcript(self, name, count, ts=None, model="claude-opus-5-5"):
        write_records(self.trend.ROOT / "-demo" / (name + ".jsonl"),
                      [rec(ts or self.TS, "r-%s-%d" % (name, i), "m-%s-%d" % (name, i),
                           model, 100, stop="end_turn") for i in range(count)])

    def transcript_days(self, name, stamps):
        """One priced response at each timestamp."""
        write_records(self.trend.ROOT / "-demo" / (name + ".jsonl"),
                      [rec(ts, "r-%s-%d" % (name, i), "m-%s-%d" % (name, i), "claude-opus-5-5",
                           100, stop="end_turn") for i, ts in enumerate(stamps)])

    def earlier(self, kind, periods):
        """Prior-rate data in a compatible daily snapshot or the weekly pre-v2 file."""
        old = self.OLD_DOLLARS
        if kind == "daily":
            self.daily_file("test", {day: {"requests": count, "cost": old, "rate_card": "older-card"}
                                     for day, count in periods.items()})
            return
        (self.hist / ("%s-test.json" % kind)).write_text(json.dumps({
            period: {"requests": float(count), "cost": old, "cost_main": old, "cost_sub": 0.0,
                     "tier_opus": old, "output_tokens": 1.0}
            for period, count in periods.items()}))

    def v2_file(self, kind, machine, records):
        (self.hist / ("%s-v2-%s.json" % (kind, machine))).write_text(json.dumps(records))

    def daily_file(self, machine, records):
        write_daily_fixture(self.hist / f"daily-v3-{machine}.json", records)

    def persisted(self, kind):
        if kind == "daily":
            return json.loads((self.hist / "daily-v3-test.json").read_text())["records"]
        return json.loads((self.hist / ("%s-v2-test.json" % kind)).read_text())

    def run_trend(self, entry, *argv):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["usage-trend.py", *argv]), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            getattr(self.trend, entry)()
        return out.getvalue()

    def week(self, *argv):
        return self.run_trend("week_main", "--week", *argv)

    def daily(self, *argv):
        return self.run_trend("main", "--no-sync", *argv)

    def vault(self):
        return self.trend.VAULT_WEEKS_MD.read_text()

    def row(self, out, label):
        return next(line for line in out.splitlines() if line.startswith(label))

    def footer(self, out):
        return next(line for line in out.splitlines() if line.startswith("! = partial"))

    def block(self, out, heading):
        """The indented lines under `heading` (a console list)."""
        lines = out.splitlines()
        start = lines.index(heading) + 1
        end = start
        while end < len(lines) and lines[end].startswith("  "):
            end += 1
        return lines[start:end]

    def assertNoOldDollars(self, text):
        for needle in ("987,65", "987654"):
            self.assertNotIn(needle, text)

    # ---- both counts, in every view

    def test_a_week_rescanned_from_pruned_transcripts_is_marked_with_both_counts(self):
        self.transcript("s1", 40)
        self.earlier("weekly", {self.WEEK: 100})
        out = self.week("--write")
        self.assertTrue(self.row(out, self.WEEK).startswith(self.WEEK + " !"))
        self.assertIn("$0.08", self.row(out, self.WEEK))
        self.assertIn("! = partial: the scan read under 99.5% of the requests on record",
                      self.footer(out))
        self.assertIn(self.WEEK + " 40.0% (40 of 100)", self.footer(out))
        self.assertEqual(out.count(self.trend.READ_NOTE), 1)
        saved = self.persisted("weekly")[self.WEEK]
        self.assertEqual(saved["requests_not_rescanned"], 60)
        self.assertEqual((saved["requests"], saved["rate_card"]), (40, RATE_CARD_VERSION))
        self.assertAlmostEqual(saved["cost"], 0.08)
        vault = self.vault()
        self.assertIn("| %s (partial 40.0%%) |" % self.WEEK, vault)
        self.assertIn("- %s: read 40 of 100 requests on record (40.0%%); partial" % self.WEEK, vault)
        self.assertIn(RATE_CARD_VERSION, vault)
        self.assertIn("weekly-test.json", vault)
        for text in (out, vault, json.dumps(saved)):
            self.assertNoOldDollars(text)

    def test_a_day_rescanned_from_pruned_transcripts_is_marked_with_both_counts(self):
        self.transcript("s1", 40)
        self.earlier("daily", {self.day: 100})
        out = self.daily()
        self.assertTrue(self.row(out, self.day).startswith(self.day + "!"))
        footer = self.footer(out)
        self.assertIn("1 of the 1 day(s) shown were read at under 99.5% of the responses an earlier "
                      "snapshot recorded for that Pacific day; 0 recorded day(s) in the whole history "
                      "have nothing read", footer)
        self.assertIn("Some transcripts may have been pruned", footer)
        self.assertNotIn("no transcripts left", out)
        self.assertEqual(self.block(out, "partial days shown:"),
                         ["  %s: read 40 of 100 requests on record (40.0%%)" % self.day])
        self.assertEqual(out.count(self.trend.READ_NOTE), 1)
        self.assertEqual(out.splitlines()[-1].split(":")[0], "this machine")
        saved = self.persisted("daily")[self.day]
        self.assertEqual(saved["requests_not_rescanned"], 60)
        self.assertAlmostEqual(saved["cost"], 0.08)
        self.assertNoOldDollars(out + json.dumps(saved))
        merged = json.loads(self.daily("--json"))[self.day]
        self.assertEqual(merged["requests_not_rescanned"], 60)
        self.assertAlmostEqual(merged["cost"], 0.08)

    def test_a_period_read_in_full_is_not_marked_and_prints_as_before(self):
        self.transcript("s1", 40)
        def outputs():
            return (self.week("--write"), self.daily(), self.vault(),
                    self.persisted("weekly"), self.persisted("daily"))
        without = outputs()
        for path in self.hist.glob("*.json"):
            path.unlink()
        self.earlier("weekly", {self.WEEK: 40})
        self.earlier("daily", {self.day: 40})
        with_earlier = outputs()
        self.assertEqual(with_earlier[0], without[0])
        self.assertEqual(with_earlier[1], without[1])
        self.assertEqual(with_earlier[3:], without[3:])
        self.assertNotIn("requests_not_rescanned", json.dumps(with_earlier[3:]))
        self.assertNotIn("!", with_earlier[0] + with_earlier[1])
        # An earlier-card snapshot exists, so the vault says which card the figures are on.
        added = [line for line in with_earlier[2].splitlines() if line not in without[2].splitlines()]
        self.assertEqual(len(added), 1)
        self.assertIn(RATE_CARD_VERSION, added[0])
        self.assertNotIn("partial", with_earlier[2])

    def test_a_history_with_no_earlier_snapshot_never_mentions_coverage(self):
        self.transcript("s1", 40)
        text = (self.week("--write") + self.daily() + self.daily("--all") + self.daily("--json") +
                self.vault() + self.week("--oneline"))
        for word in ("partial", "not rescanned", "on record", "nothing read", "before", "!",
                     "requests_not_rescanned", "transcripts_left", "requests_read", RATE_CARD_VERSION):
            self.assertNotIn(word, text)
        self.assertNotIn(self.trend.READ_NOTE, text)    # the note itself, not a keyword list

    def test_the_printer_says_nothing_unless_there_is_a_footer_or_something_to_list(self):
        def printed(footer, lists):
            out = io.StringIO()
            with redirect_stdout(out):
                self.trend.print_shortfall_lines(footer, lists)
            return out.getvalue()
        self.assertEqual(printed(None, []), "")
        self.assertEqual(printed(None, [("h", [], None)]), "")
        self.assertEqual(printed(None, [("h", [], (0, "2026-01-01", ""))]), "")
        self.assertEqual(printed("footer", []), self.trend.READ_NOTE + "\nfooter\n")

    def test_a_list_with_no_items_but_an_earlier_count_still_prints_that_count(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.trend.print_shortfall_lines(None, [("heading:", [], (3, "2026-01-01", " (--all lists them)"))])
        self.assertEqual(out.getvalue().splitlines(),
                         [self.trend.READ_NOTE, "heading:", "  3 more before 2026-01-01 (--all lists them)"])

    def test_a_list_is_cut_at_exactly_ten_and_only_then_says_more(self):
        def lines(count):
            out = io.StringIO()
            items = [("p%02d" % i, "t", (i, "p")) for i in range(count)]
            with redirect_stdout(out):
                self.trend.print_shortfall_lines("f", [("h:", items, None)])
            return out.getvalue().splitlines()[3:]
        self.assertEqual(len(lines(10)), 10)
        self.assertFalse(any("more" in line for line in lines(10)))
        self.assertEqual(lines(11)[-1], "  ... and 1 more")
        self.assertEqual(len(lines(11)), 11)

    def test_the_default_daily_view_counts_unread_days_before_the_shown_span(self):
        stamps = ["2026-07-%02dT12:00:00Z" % d for d in range(1, 32)]     # 31 days, 30 shown
        for i, ts in enumerate(stamps):
            self.transcript("d%d" % i, 3, ts)
        self.earlier("daily", {"2026-06-01": 50})                          # no transcripts left
        out = self.daily()
        self.assertIn("  1 more before %s (--all lists them)" % pacific_day(stamps[1]), out)
        self.assertEqual(self.block(out, "recorded days with nothing read (no row: no dollars on this card):"),
                         ["  1 more before %s (--all lists them)" % pacific_day(stamps[1])])
        self.assertIn("  2026-06-01: 50 requests on record, nothing read",
                      self.daily("--all"))

    def test_a_period_with_exactly_one_response_read_is_partial_with_a_row_and_not_unread(self):
        self.transcript("s1", 1)
        self.earlier("weekly", {self.WEEK: 100})
        out = self.week("--write")
        self.assertTrue(self.row(out, self.WEEK).startswith(self.WEEK + " !"))
        self.assertIn(self.WEEK + " 1.0% (1 of 100)", self.footer(out))
        self.assertNotIn("weeks with nothing read", out)
        self.assertEqual(self.persisted("weekly")[self.WEEK]["requests_not_rescanned"], 99)
        self.assertFalse(self.trend.is_unread({"requests": 1, "requests_not_rescanned": 99}))
        self.assertTrue(self.trend.period_coverage({"requests": 1, "requests_not_rescanned": 99})["partial"])
        self.assertFalse(self.trend.period_coverage({"requests": 1})["partial"])

    # ---- the threshold

    def test_the_threshold_is_99_5_percent_and_a_marked_period_never_prints_as_it(self):
        weeks = (("a", "2026-09-01", 995), ("b", "2026-09-08", 998), ("c", "2026-09-15", 986),
                 ("d", "2026-09-22", 994))
        for name, day, count in weeks:
            self.transcript(name, count, day + "T12:00:00Z")
        self.earlier("weekly", {"2026-09-02": 1000, "2026-09-09": 1000, "2026-09-16": 1000,
                                "2026-09-23": 1000})
        out = self.week("--write")
        for week in ("2026-09-02", "2026-09-09"):         # 995 sits ON the threshold, 998 above it
            self.assertNotIn(" !", self.row(out, week))
        for week in ("2026-09-16", "2026-09-23"):
            self.assertIn(" !", self.row(out, week))
        footer = self.footer(out)
        self.assertIn("under 99.5% of the requests", footer)
        self.assertNotIn("under 100%", footer)
        self.assertIn("2026-09-16 98.6% (986 of 1,000)", footer)
        self.assertIn("2026-09-23 99.4% (994 of 1,000)", footer)    # floored: never "99.5%"
        self.assertNotIn("2026-09-02", footer)
        self.assertEqual(self.block(out, "shown weeks with a shortfall too small to mark:"),
                         ["  2026-09-02: read 995 of 1,000 requests on record (99.5%)",
                          "  2026-09-09: read 998 of 1,000 requests on record (99.8%)"])
        vault = self.vault()
        self.assertIn("| 2026-09-16 (partial 98.6%) |", vault)
        self.assertIn("| 2026-09-23 (partial 99.4%) |", vault)
        self.assertIn("| 2026-09-02 |", vault)
        self.assertIn("- 2026-09-02: read 995 of 1,000 requests on record (99.5%)\n", vault)
        self.assertIn("under 99.5% of them", vault)
        self.assertNotIn("under 100%", vault)

    def test_percent_labels_floor_to_one_decimal_and_never_round_a_shortfall_up(self):
        trend = self.trend
        self.assertEqual(trend.read_pct_label(1989, 2000), "99.4%")      # 99.45%
        self.assertEqual(trend.read_pct_label(29999, 30000), "99.9%")    # not 100.0%
        self.assertEqual(trend.read_pct_label(29238, 29651), "98.6%")    # not 99%
        self.assertEqual(trend.read_pct_label(0, 0), "100.0%")
        for read, short, partial in ((995, 5, False), (994, 6, True), (1989, 11, True),
                                     (29999, 1, False), (10, 0, False)):
            self.assertIs(trend.period_coverage({"requests": read, "requests_not_rescanned": short})
                          ["partial"], partial, (read, short))
        coverage = trend.period_coverage({"requests": 29999, "requests_not_rescanned": 1})
        self.assertIn("(99.9%)", trend.coverage_text(coverage))

    def test_a_shortfall_under_the_threshold_is_persisted_and_a_day_just_over_it_is_marked(self):
        t1, t2 = "2026-09-01T12:00:00Z", "2026-09-02T12:00:00Z"
        self.transcript("a", 998, t1)
        self.transcript("b", 994, t2)
        self.earlier("daily", {pacific_day(t1): 1000, pacific_day(t2): 1000})
        out = self.daily()
        self.assertNotIn("!", self.row(out, pacific_day(t1)))
        self.assertTrue(self.row(out, pacific_day(t2)).startswith(pacific_day(t2) + "!"))
        self.assertIn("1 of the 2 day(s) shown", self.footer(out))
        self.assertIn("under 99.5% of the responses", self.footer(out))
        self.assertNotIn("under 100%", self.footer(out))
        saved = self.persisted("daily")
        self.assertEqual(saved[pacific_day(t1)]["requests_not_rescanned"], 2)   # persisted, not marked
        self.assertEqual(saved[pacific_day(t2)]["requests_not_rescanned"], 6)

    # ---- periods with nothing read

    def test_a_week_recorded_earlier_with_no_transcripts_left_is_listed_without_a_row(self):
        self.transcript("s1", 40)
        self.earlier("weekly", {"2026-07-08": 4198, self.WEEK: 40})
        out = self.week("--write")
        self.assertFalse([line for line in out.splitlines() if line.startswith("2026-07-08")])
        # listed on every run, not only when it falls in the shown span
        self.assertEqual(self.block(out, "weeks with nothing read (no row: no dollars on this card):"),
                         ["  2026-07-08: 4,198 requests on record, no transcripts left"])
        vault = self.vault()
        self.assertNotIn("| 2026-07-08", vault)
        self.assertIn("- 2026-07-08: not rescanned: 4,198 requests on record and no transcripts "
                      "left (no row: no dollars on this card)", vault)
        self.assertNotIn("2026-07-08", self.persisted("weekly"))
        # --oneline still reports only the open week, whose wording is untouched.
        self.assertNotIn("not rescanned", self.week("--oneline"))

    def test_a_day_with_nothing_read_is_listed_inside_the_shown_span_and_counted_before_it(self):
        t1, t2 = "2026-08-10T12:00:00Z", "2026-08-20T12:00:00Z"
        self.transcript_days("a", [t1] * 40)
        self.transcript_days("b", [t2] * 40)
        d1, d2 = pacific_day(t1), pacific_day(t2)
        self.earlier("daily", {d1: 40, d2: 40, "2026-08-15": 70, "2026-07-08": 120, "2026-07-09": 80})
        out = self.daily()
        heading = "recorded days with nothing read (no row: no dollars on this card):"
        self.assertEqual(self.block(out, heading), [
            "  2026-08-15: 70 requests on record, nothing read",
            "  2 more before %s (--all lists them)" % d1])
        self.assertIn("0 of the 2 day(s) shown", self.footer(out))
        self.assertIn("3 recorded day(s) in the whole history have nothing read", self.footer(out))
        self.assertFalse([l for l in out.splitlines() if l.startswith(("2026-07-08", "2026-08-15"))])
        every = self.daily("--all")
        self.assertEqual(self.block(every, heading), [
            "  2026-07-08: 120 requests on record, nothing read",
            "  2026-07-09: 80 requests on record, nothing read",
            "  2026-08-15: 70 requests on record, nothing read"])
        self.assertNotIn("more before", every)

    def test_the_daily_view_takes_unread_days_out_before_it_keeps_the_last_30(self):
        skip = datetime(2026, 7, 20)
        stamps = [(datetime(2026, 7, 1) + timedelta(days=i)).strftime("%Y-%m-%dT12:00:00Z")
                  for i in range(36) if datetime(2026, 7, 1) + timedelta(days=i) != skip]
        self.transcript_days("a", stamps)
        read_days = [pacific_day(ts) for ts in stamps]
        gap = pacific_day("2026-07-20T12:00:00Z")
        before = [pacific_day("2026-06-10T12:00:00Z"), pacific_day("2026-06-11T12:00:00Z")]
        self.earlier("daily", {gap: 50, before[0]: 20, before[1]: 30})
        out = self.daily()
        shown = read_days[-30:]
        self.assertIn("\n30 days shown,", out)
        self.assertTrue(out.splitlines()[1].startswith(shown[0]))
        heading = "recorded days with nothing read (no row: no dollars on this card):"
        self.assertEqual(self.block(out, heading), [
            "  %s: 50 requests on record, nothing read" % gap,
            "  2 more before %s (--all lists them)" % shown[0]])
        every = self.daily("--all")
        self.assertIn("\n35 days shown,", every)
        self.assertEqual(len(self.block(every, heading)), 3)

    def test_each_console_list_is_capped_at_ten_lines_worst_first(self):
        stamps = ["2026-08-%02dT12:00:00Z" % d for d in range(1, 13)]
        for i, ts in enumerate(stamps):
            self.transcript("d%d" % i, 10 + i, ts)
        self.earlier("daily", {pacific_day(ts): 100 for ts in stamps})
        out = self.daily()
        lines = self.block(out, "partial days shown:")
        self.assertEqual(len(lines), 11)
        self.assertEqual(lines[-1], "  ... and 2 more")
        self.assertIn("read 10 of 100 requests on record (10.0%)", lines[0])     # worst first
        self.assertIn("read 19 of 100 requests on record (19.0%)", lines[9])
        self.assertIn("12 of the 12 day(s) shown", self.footer(out))
        # weeks with nothing read: the same cap, largest first
        self.transcript("w", 40)
        self.earlier("weekly", dict({"2026-05-%02d" % d: 100 + d for d in range(1, 13)},
                                    **{self.WEEK: 40}))
        lines = self.block(self.week(), "weeks with nothing read (no row: no dollars on this card):")
        self.assertEqual(len(lines), 11)
        self.assertEqual(lines[0], "  2026-05-12: 112 requests on record, no transcripts left")
        self.assertEqual(lines[-1], "  ... and 2 more")

    def test_json_days_with_a_shortfall_carry_derived_counts_and_the_rest_keep_their_keys(self):
        stamps = {"a": "2026-08-10T12:00:00Z", "b": "2026-08-11T12:00:00Z", "c": "2026-08-12T12:00:00Z"}
        self.transcript("a", 40, stamps["a"])
        self.transcript("b", 200, stamps["b"])
        self.transcript("c", 10, stamps["c"])
        days = {k: pacific_day(v) for k, v in stamps.items()}
        self.earlier("daily", {days["a"]: 100, days["b"]: 201, days["c"]: 10, "2026-08-01": 50})
        out = self.daily()
        merged = json.loads(self.daily("--json"))
        a, b, c, d = merged[days["a"]], merged[days["b"]], merged[days["c"]], merged["2026-08-01"]
        self.assertEqual((a["requests_read"], a["requests_on_record"], a["read_pct"], a["partial"],
                          a["transcripts_left"], a["requests_not_rescanned"]), (40, 100, 40.0, True, True, 60))
        self.assertEqual((b["read_pct"], b["partial"], b["requests_not_rescanned"]), (99.5, False, 1))
        self.assertEqual(set(c), set(self.trend._day_bucket()))        # no shortfall: today's keys
        self.assertEqual((d["transcripts_left"], d["requests_on_record"], d["cost"], d["partial"]),
                         (False, 50, 0, True))
        total = re.search(r"\$([0-9,.]+) total", out).group(1)
        self.assertEqual(round(sum(day["cost"] for day in merged.values()), 2), float(total.replace(",", "")))
        self.assertEqual(sum(day["requests"] for day in merged.values()),
                         sum(day["requests"] for day in merged.values() if day.get("transcripts_left", True)))
        # derived, never persisted: the weekly merge sums every persisted field
        for record in self.persisted("daily").values():
            self.assertNotIn("read_pct", record)
            self.assertNotIn("transcripts_left", record)

    # ---- the high-water mark

    def test_the_mark_survives_a_second_scan_without_the_earlier_file(self):
        self.transcript("s1", 40)
        self.earlier("weekly", {self.WEEK: 100})
        self.earlier("daily", {self.day: 100})
        self.week("--write")
        self.daily()
        (self.hist / "weekly-test.json").unlink()  # only the current snapshots carry the count now
        out = self.week("--write")
        self.assertIn(self.WEEK + " 40.0% (40 of 100)", out)
        self.assertTrue(self.row(self.daily(), self.day).startswith(self.day + "!"))
        # Further pruning: the same-card rule keeps the record that read more, and its mark.
        (self.trend.ROOT / "-demo" / "s1.jsonl").unlink()
        self.transcript("s2", 10)
        out = self.week("--write")
        self.assertIn(self.WEEK + " 40.0% (40 of 100)", out)
        self.assertEqual(self.persisted("weekly")[self.WEEK]["requests_not_rescanned"], 60)
        self.daily()
        self.assertEqual(self.persisted("daily")[self.day]["requests_not_rescanned"], 60)

    def test_a_same_card_record_with_no_mark_gains_one_from_an_earlier_snapshot_with_no_transcripts_left(self):
        # the upgrade path: v2 records written before any shortfall was tracked
        record = {"rate_card": RATE_CARD_VERSION, "requests": 40, "cost": 0.08, "cost_upper": 0.08}
        self.v2_file("weekly", "test", {self.WEEK: dict(record)})
        self.earlier("weekly", {self.WEEK: 100})
        out = self.week("--write")
        self.assertTrue(self.row(out, self.WEEK).startswith(self.WEEK + " !"))
        self.assertEqual(self.persisted("weekly")[self.WEEK]["requests_not_rescanned"], 60)

    def test_an_inherited_mark_shrinks_and_clears_as_the_scan_reads_more(self):
        self.transcript("s1", 40)
        self.earlier("weekly", {self.WEEK: 100})
        self.week("--write")
        self.assertEqual(self.persisted("weekly")[self.WEEK]["requests_not_rescanned"], 60)
        self.transcript("s2", 30)
        out = self.week("--write")
        self.assertIn(self.WEEK + " 70.0% (70 of 100)", out)
        self.assertEqual(self.persisted("weekly")[self.WEEK]["requests_not_rescanned"], 30)
        self.transcript("s3", 50)
        out = self.week("--write")
        self.assertNotIn("on record", out)
        self.assertNotIn("requests_not_rescanned", self.persisted("weekly")[self.WEEK])

    def test_a_rescan_that_prices_fewer_responses_keeps_the_count_on_record(self):
        self.transcript("s1", 40)
        self.transcript("u1", 10, model=self.UNKNOWN_MODEL)
        self.earlier("weekly", {self.WEEK: 100})
        self.week("--write")
        saved = self.persisted("weekly")[self.WEEK]
        self.assertEqual((saved["requests"], saved["unpriced_responses"],
                          saved["requests_not_rescanned"]), (40, 10, 50))
        (self.trend.ROOT / "-demo" / "u1.jsonl").unlink()
        self.week("--write")
        saved = self.persisted("weekly")[self.WEEK]
        self.assertEqual(saved["requests"] + saved.get("unpriced_responses", 0)
                         + saved["requests_not_rescanned"], 100)

    def test_pruned_unpriced_responses_are_not_a_shortfall_without_an_earlier_snapshot(self):
        self.transcript("s1", 40)
        self.transcript("u1", 5, model=self.UNKNOWN_MODEL)
        self.week("--write")
        self.daily()
        self.assertEqual(self.persisted("weekly")[self.WEEK]["unpriced_responses"], 5)
        (self.trend.ROOT / "-demo" / "u1.jsonl").unlink()
        outs = (self.week("--write"), self.daily(), self.daily("--json"), self.vault())
        self.assertNotIn("unpriced_responses", self.persisted("weekly")[self.WEEK])
        self.assertIn("0 unpriced responses", outs[0])
        text = "\n".join(outs) + json.dumps([self.persisted("weekly"), self.persisted("daily")])
        for word in ("!", "partial", "not rescanned", "on record", "requests_not_rescanned"):
            self.assertNotIn(word, text)
        self.assertNotIn(RATE_CARD_VERSION, "\n".join(outs))      # (the records carry it, as always)

    def test_an_unmarked_period_stays_unmarked_when_another_period_has_an_earlier_snapshot(self):
        self.transcript("a", 40)                                        # week 2026-09-02
        self.transcript("b", 30, "2026-09-08T12:00:00Z")
        self.transcript("u", 5, "2026-09-08T13:00:00Z", model=self.UNKNOWN_MODEL)
        self.earlier("weekly", {self.WEEK: 100})                        # only the first week
        self.week("--write")
        (self.trend.ROOT / "-demo" / "u.jsonl").unlink()
        out = self.week("--write")
        self.assertTrue(self.row(out, self.WEEK).startswith(self.WEEK + " !"))
        self.assertNotIn(" !", self.row(out, "2026-09-09"))
        self.assertNotIn("requests_not_rescanned", self.persisted("weekly")["2026-09-09"])

    def test_unpriced_responses_count_as_read(self):
        self.transcript("s1", 40)
        self.transcript("u1", 10, model=self.UNKNOWN_MODEL)
        self.earlier("weekly", {self.WEEK: 60})
        self.earlier("daily", {self.day: 60})
        out = self.week("--write")
        self.assertIn(self.WEEK + " 83.3% (50 of 60)", self.footer(out))
        saved = self.persisted("weekly")[self.WEEK]
        self.assertEqual((saved["requests"], saved["unpriced_responses"],
                          saved["requests_not_rescanned"]), (40, 10, 10))
        self.assertEqual(self.block(self.daily(), "partial days shown:"),
                         ["  %s: read 50 of 60 requests on record (83.3%%)" % self.day])

    def test_a_v2_record_under_another_card_hands_its_count_on(self):
        older = {"rate_card": "older-card", "requests": 80, "requests_not_rescanned": 20,
                 "cost": self.OLD_DOLLARS, "cost_upper": self.OLD_DOLLARS,
                 "cost_main": self.OLD_DOLLARS, "cost_sub": self.OLD_DOLLARS,
                 "tier_fable": self.OLD_DOLLARS}   # fields the fresh record lacks must not survive
        self.v2_file("weekly", "test", {self.WEEK: older, "2026-08-05": dict(older)})
        self.transcript("s1", 40)
        out = self.week("--write")
        saved = self.persisted("weekly")
        self.assertEqual(saved[self.WEEK]["rate_card"], RATE_CARD_VERSION)
        self.assertEqual(saved[self.WEEK]["requests_not_rescanned"], 60)
        self.assertAlmostEqual(saved[self.WEEK]["cost"], 0.08)
        self.assertIn(self.WEEK + " 40.0% (40 of 100)", out)
        # A week with no fresh scan keeps the other card's record untouched and is listed
        # unread, at its ON-RECORD count (80 read plus the 20 it already knew it had not).
        self.assertEqual(saved["2026-08-05"]["rate_card"], "older-card")
        self.assertIn("- 2026-08-05: not rescanned: 100 requests on record", self.vault())
        self.assertNoOldDollars(out + self.vault() + json.dumps(saved[self.WEEK]))

    def test_a_v2_record_under_another_card_with_no_mark_still_hands_its_count_on(self):
        # the shape written before #394: no `requests_not_rescanned` at all, or a zero one
        for label, extra in (("absent", {}), ("zero", {"requests_not_rescanned": 0})):
            with self.subTest(label):
                self.v2_file("weekly", "test", {self.WEEK: {"rate_card": "older-card", "requests": 100,
                                                            **extra}})
                shutil.rmtree(self.trend.ROOT, ignore_errors=True)
                self.transcript("s1", 40)
                self.week("--write")
                saved = self.persisted("weekly")[self.WEEK]
                self.assertEqual((saved["rate_card"], saved["requests"]), (RATE_CARD_VERSION, 40))
                self.assertEqual(saved["requests_not_rescanned"], 60)

    def test_machines_sum_their_shortfalls_and_never_a_high_water_mark(self):
        self.transcript("s1", 100)
        self.earlier("weekly", {self.WEEK: 150})            # this machine: read 100 of 150
        self.earlier("daily", {self.day: 150})
        other = {"rate_card": RATE_CARD_VERSION, "requests": 100, "requests_not_rescanned": 100,
                 "cost": 1.0, "cost_main": 1.0}
        self.v2_file("weekly", "other", {self.WEEK: other})
        self.daily_file("other", {self.day: other})
        # read 200; short 50 + 100 = 150; on record 350 (a max-based mark would say 200 or 150)
        self.assertIn(self.WEEK + " 57.1% (200 of 350)", self.footer(self.week()))
        self.daily()
        merged = self.trend.merged_history("test")[self.day]
        self.assertEqual((merged["requests"], merged["requests_not_rescanned"]), (200, 150))
        self.assertIn("1 of the 1 day(s) shown", self.footer(self.daily()))

    def test_a_period_short_on_one_machine_and_unread_on_another_keeps_both_counts(self):
        other = {"rate_card": RATE_CARD_VERSION, "requests": 100, "requests_not_rescanned": 20,
                 "cost": 1.0, "cost_main": 1.0}
        self.v2_file("weekly", "other", {self.WEEK: other})
        self.daily_file("other", {self.day: other})
        self.earlier("weekly", {self.WEEK: 150})            # this machine: no transcripts at all
        self.earlier("daily", {self.day: 150})
        weekly = self.trend.merged_weekly({}, "test", False)[self.WEEK]
        self.assertEqual((weekly["requests"], weekly["requests_not_rescanned"]), (100, 170))
        daily = self.trend.merged_history("test")[self.day]
        self.assertEqual((daily["requests"], daily["requests_not_rescanned"]), (100, 170))
        self.assertIn(self.WEEK + " 37.0% (100 of 270)", self.footer(self.week()))
        # an other-card record that itself carries a shortfall contributes its ON-RECORD count
        older = {"rate_card": "older-card", "requests": 80, "requests_not_rescanned": 20}
        self.v2_file("weekly", "test", {"2026-08-05": older})
        self.daily_file("test", {self.day: {"rate_card": "older-card", "requests": 150},
                                 "2026-08-05": older})
        self.assertEqual(self.trend.merged_weekly({}, "test", False)["2026-08-05"],
                         {"requests_not_rescanned": 100})
        self.assertEqual(self.trend.merged_history("test")["2026-08-05"]["requests_not_rescanned"], 100)

    def test_no_dollar_from_another_rate_card_enters_a_v2_total(self):
        # Nothing was scanned: every dollar on offer belongs to another card.
        self.earlier("weekly", {self.WEEK: 100})
        self.earlier("daily", {self.day: 100})
        older = {"rate_card": "older-card", "requests": 70, "cost": self.OLD_DOLLARS,
                 "cost_upper": self.OLD_DOLLARS, "cost_main": self.OLD_DOLLARS,
                 "tier_opus": self.OLD_DOLLARS, "tier_cost": {"opus": self.OLD_DOLLARS}}
        self.v2_file("weekly", "other", {"2026-08-05": older})
        self.daily_file("other", {"2026-08-05": older})
        weekly = self.trend.merged_weekly({}, "test", False)
        daily = self.trend.merged_history("test")
        self.assertEqual(set(weekly[self.WEEK]), {"requests_not_rescanned"})
        self.assertEqual(set(daily[self.day]) - {"requests_not_rescanned"},
                         set(self.trend._day_bucket()))
        self.assertNotIn("2026-08-05", weekly)
        self.assertNotIn("2026-08-05", daily)
        for bucket in list(weekly.values()) + list(daily.values()):
            for field in ("cost", "cost_upper", "cost_main", "cost_sub", "tier_opus"):
                self.assertEqual(bucket.get(field, 0), 0, field)
            self.assertEqual(sum(bucket.get("tier_cost", {}).values()), 0)
        for text in (self.week("--write"), self.daily(), self.vault(), self.daily("--json")):
            self.assertNoOldDollars(text)

    # ---- the vault

    def test_the_vault_lists_a_marked_a_short_and_an_unread_week_in_full_and_in_order(self):
        self.transcript("a", 90)
        self.transcript("b", 998, "2026-09-08T12:00:00Z")
        self.earlier("weekly", {"2026-07-08": 4198, "2026-09-02": 100, "2026-09-09": 1000})
        self.week("--write")
        lines = self.vault().splitlines()
        start = next(i for i, line in enumerate(lines)
                     if line.startswith("Requests on record that the scan did not read"))
        self.assertIn(self.trend.READ_NOTE[1:-1], lines[start])
        self.assertIn("under 99.5% of them", lines[start])
        self.assertEqual(lines[start + 2:start + 5], [
            "- 2026-07-08: not rescanned: 4,198 requests on record and no transcripts left "
            "(no row: no dollars on this card)",
            "- 2026-09-02: read 90 of 100 requests on record (90.0%); partial",
            "- 2026-09-09: read 998 of 1,000 requests on record (99.8%)"])
        self.assertEqual(len(lines), start + 5)

    def test_the_rate_card_line_names_where_the_earlier_figures_are(self):
        self.transcript("s1", 40)
        # only an earlier-card v2 record exists: the merge replaces it, and the line is
        # decided BEFORE that, so it still appears
        self.v2_file("weekly", "test", {self.WEEK: {"rate_card": "older-card", "requests": 40}})
        self.week("--write")
        self.assertEqual(self.persisted("weekly")[self.WEEK]["rate_card"], RATE_CARD_VERSION)
        line = next(l for l in self.vault().splitlines() if l.startswith("Priced under rate card"))
        self.assertIn(RATE_CARD_VERSION, line)
        self.assertIn("earlier-card v2 records for weeks this scan repriced are no longer on disk", line)
        self.assertNotIn("remain in weekly-test.json", line)
        # with the pre-v2 snapshot on disk it says that instead
        self.earlier("weekly", {self.WEEK: 40})
        self.week("--write")
        line = next(l for l in self.vault().splitlines() if l.startswith("Priced under rate card"))
        self.assertIn("remain in weekly-test.json and are not comparable", line)

    def test_the_rate_card_line_does_not_name_a_weekly_file_that_is_empty(self):
        self.transcript("s1", 40)
        self.v2_file("weekly", "test", {self.WEEK: {"rate_card": "older-card", "requests": 40}})
        for label, content in (("empty object", "{}"), ("zero bytes", ""), ("corrupt", "not json")):
            with self.subTest(label):
                (self.hist / "weekly-test.json").write_text(content)
                self.v2_file("weekly", "test", {self.WEEK: {"rate_card": "older-card", "requests": 40}})
                self.week("--write")
                line = next(l for l in self.vault().splitlines() if l.startswith("Priced under rate card"))
                self.assertNotIn("weekly-test.json", line)
                self.assertIn("no longer on disk", line)

    def test_the_open_week_says_partial_in_its_oneline_only_when_it_is(self):
        now = datetime.now().astimezone()
        week = self.trend.meter_week_close(now)
        self.transcript("s1", 40, now.isoformat())
        plain = self.week("--oneline")
        self.assertTrue(plain.startswith("week closing %s: " % week))
        self.assertNotIn("partial", plain)
        self.earlier("weekly", {week: 40})
        self.assertEqual(self.week("--oneline"), plain)
        self.earlier("weekly", {week: 100})
        self.assertEqual(self.week("--oneline"), plain.rstrip("\n") +
                         "; partial: the scan read 40.0% (40 of 100) of the requests on record\n")
        # open AND partial: both markers, no space between them, and the label still leaves
        # a space before the amount in its 14-character column
        row = self.row(self.week(), week)
        self.assertTrue(row.startswith(week + " *!"))
        self.assertRegex(row, r"^%s \*!\s+\$" % week)

    # ---- corrupt files and atomic writes

    def test_count_and_read_records_tolerate_malformed_values_and_files(self):
        trend = self.trend
        for value, want in ((3.6, 4), ("7", 7), (-5, 0), ("abc", 0), (None, 0), (float("nan"), 0),
                            (float("inf"), 0), ([1], 0), (0, 0)):
            self.assertEqual(trend._count({"x": value}, "x"), want, value)
        self.assertEqual(trend._count(None, "x"), 0)
        self.assertEqual(trend._count([1], "x"), 0)
        path = self.root / "snap.json"
        self.assertEqual(trend.read_records(path), {})                          # absent
        for content in (b"\xff\xfe", b"not json", b"[1, 2]", b'"text"', b""):
            path.write_bytes(content)
            self.assertEqual(trend.read_records(path), {}, content)             # corrupt, non-UTF-8, non-dict
        path.write_text(json.dumps({"a": {"requests": 1}, "b": 3, "c": [1]}))
        self.assertEqual(trend.read_records(path), {"a": {"requests": 1}})

    def test_corrupt_weekly_snapshots_are_ignored_in_read_only_weekly_views(self):
        """Pre-v2 and current weekly readers still ignore corrupt weekly snapshots."""
        self.transcript("s1", 40)
        script = str(HERE / "usage-trend.py")
        corrupt = ("weekly-test.json", "weekly-v2-other.json", "weekly-v2-test.json")
        modes = (["--week"], ["--week", "--oneline"])
        def run_all():
            done = [subprocess.run([sys.executable, script, *argv], capture_output=True, text=True)
                    for argv in modes]
            for result in done:
                self.assertEqual(result.returncode, 0, result.stderr)
            return [result.stdout for result in done]
        for name in corrupt:
            (self.hist / name).write_bytes(b"\xff\xfe not json \x80")
        with_corrupt = run_all()
        for name in corrupt:
            (self.hist / name).unlink()
        self.assertEqual(run_all(), with_corrupt)       # the corrupt files were ignored, not half-read


    def snapshot_names(self):
        return sorted(p.name for p in self.hist.iterdir())

    def test_own_snapshot_files_are_written_through_a_temp_file_and_a_replace(self):
        self.transcript("s1", 40)
        calls = []
        real_replace = os.replace
        def spy(src, dst):
            calls.append((Path(src), Path(dst), Path(src).read_text()))
            return real_replace(src, dst)
        with mock.patch.object(self.trend.os, "replace", spy):
            self.daily()
            self.week("--write")
        self.assertEqual([dst.name for _, dst, _ in calls], ["daily-v3-test.json", "weekly-v2-test.json"])
        for src, dst, body in calls:
            self.assertNotEqual(src, dst)
            self.assertEqual(src.parent, dst.parent)               # same filesystem: the replace is atomic
            self.assertFalse(src.exists())
            self.assertEqual(json.loads(body), json.loads(dst.read_text()))   # the whole file went in first
        self.assertEqual([n for n in self.snapshot_names() if n.endswith(".tmp")], [])

    def test_an_atomic_snapshot_write_keeps_the_file_mode_a_plain_write_gives(self):
        # mkstemp creates 0600; the snapshot files must keep the mode they had (or the
        # umask default for a new file), as the plain write_text before them did.
        self.transcript("s1", 40)
        umask = os.umask(0o022)
        try:
            self.daily()
            self.week("--write")
            for name in ("daily-v3-test.json", "weekly-v2-test.json"):
                self.assertEqual((self.hist / name).stat().st_mode & 0o777, 0o644, name)
                (self.hist / name).chmod(0o640)
            self.transcript("s2", 10, "2026-09-02T12:00:00Z")
            self.daily()
            self.week("--write")
            for name in ("daily-v3-test.json", "weekly-v2-test.json"):
                self.assertEqual((self.hist / name).stat().st_mode & 0o777, 0o640, name)
        finally:
            os.umask(umask)

    def test_a_failed_snapshot_write_leaves_the_old_file_and_no_partial_file(self):
        self.transcript("s1", 40)
        self.daily()
        self.week("--write")
        before = {n: (self.hist / n).read_bytes() for n in self.snapshot_names()}
        self.transcript("s2", 10, "2026-09-02T12:00:00Z")             # new data, so a merge would change them
        names = self.snapshot_names()
        for label, failure in (("replace fails", ("replace", OSError("disk full"))),
                               ("write fails", ("fdopen", OSError("disk full")))):
            with self.subTest(label), mock.patch.object(self.trend.os, failure[0], side_effect=failure[1]):
                with self.assertRaises(OSError):
                    self.daily()
                with self.assertRaises(OSError):
                    self.week("--write")
            self.assertEqual({n: (self.hist / n).read_bytes() for n in before}, before)
            self.assertEqual(self.snapshot_names(), names)             # no temp file left behind


class MalformedRecordTests(unittest.TestCase):
    """#467: trend skips unreadable records; checkpoint --aggregate-dir refuses bad items."""
    MALFORMED = ["null", "[1]", "3", '"s"',
                 json.dumps({"type": "assistant", "message": "x", "timestamp":
                             "2026-09-30T12:00:00Z", "requestId": "bad"}),
                 json.dumps({"type": "assistant", "message": [1]}),
                 # #469: well-formed but for a non-string identity. Each carries real usage,
                 # so a record that is not skipped changes the result (5 is even hashable).
                 json.dumps(rec("2026-09-30T12:00:07Z", ["a"], "m7", "claude-opus-5-5", 107,
                                stop="end_turn")),
                 json.dumps(rec("2026-09-30T12:00:08Z", "r8", {"a": 1}, "claude-opus-5-5", 108,
                                stop="end_turn")),
                 json.dumps(rec("2026-09-30T12:00:09Z", 5, "m9", "claude-opus-5-5", 109,
                                stop="end_turn")),
                 # #471: a truthy non-string model keys the rate card and the tiers.
                 json.dumps(rec("2026-09-30T12:00:10Z", "r10", "m10", ["claude-opus-5-5"], 110,
                                stop="end_turn"))]

    def _valid_lines(self):
        return [json.dumps(rec("2026-09-30T12:00:%02dZ" % i, "r%d" % i, "m%d" % i,
                               "claude-opus-5-5", 100 + i, stop="end_turn"))
                for i in range(3)]

    def _trend_run(self, lines):
        trend = load("usage_trend_malformed", HERE / "usage-trend.py")
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "s.jsonl").write_text("\n".join(lines) + "\n")
            trend.ROOT = root
            with redirect_stderr(err):
                selected = trend.selected_responses()
                days = trend.scan()
            keys = sorted((item["record"]["timestamp"], item["record"]["message"]["id"])
                          for item in selected.rows())
            return keys, json.loads(json.dumps(days)), err.getvalue()

    def test_trend_skips_malformed_records_and_reports_count(self):
        valid = self._valid_lines()
        clean_keys, clean_days, clean_err = self._trend_run(valid)
        self.assertEqual(len(clean_keys), 3)
        self.assertNotIn("skipped", clean_err)
        dirty = [self.MALFORMED[0], valid[0], self.MALFORMED[1], valid[1],
                 *self.MALFORMED[2:], valid[2]]
        keys, days, err = self._trend_run(dirty)
        self.assertEqual(keys, clean_keys)
        self.assertEqual(days, clean_days)
        self.assertIn("%d malformed transcript records skipped" % len(self.MALFORMED), err)

    def _trend_days_and_weeks(self, lines):
        trend = load("usage_trend_timestamps", HERE / "usage-trend.py")
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "s.jsonl").write_text("\n".join(lines) + "\n")
            trend.ROOT = root
            with redirect_stderr(err):
                days, weeks = trend.scan(), trend.scan_weeks()
            return json.loads(json.dumps(days)), json.loads(json.dumps(weeks)), err.getvalue()

    def test_trend_leaves_a_non_string_timestamp_undated(self):
        # #469: undated, exactly like an unparseable timestamp string -- not skipped as
        # malformed, not counted, and not attributed to any day or week.
        valid = self._valid_lines()
        clean_days, clean_weeks, _ = self._trend_days_and_weeks(valid)
        self.assertTrue(clean_days and clean_weeks)
        for ts in (5, 1.5, [1], {"a": 1}, True, "not a time"):
            with self.subTest(ts=ts):
                odd = rec("2026-09-30T12:00:30Z", "rt", "mt", "claude-opus-5-5", 500,
                          stop="end_turn")
                odd["timestamp"] = ts
                days, weeks, err = self._trend_days_and_weeks(valid + [json.dumps(odd)])
                self.assertEqual((days, weeks), (clean_days, clean_weeks))
                self.assertNotIn("skipped", err)

    def test_trend_reads_counters_as_the_shared_reader_does(self):
        # #471: an unreadable counter is the existing invalid counter (unpriced, no tokens),
        # identical to "abc"; a numeric string is its number, in the cache-read cost too.
        valid = self._valid_lines()
        def with_usage(**fields):
            odd = rec("2026-09-30T12:00:30Z", "rt", "mt", "claude-opus-5-5", 500,
                      cache_read=40, stop="end_turn")
            odd["message"]["usage"].update(fields)
            return self._trend_days_and_weeks(valid + [json.dumps(odd)])[:2]
        invalid = with_usage(output_tokens="abc")
        self.assertEqual(sum(d["unpriced_responses"] for d in invalid[0].values()), 1)
        for name, fields in (("output list", dict(output_tokens=[1])),
                             ("input dict", dict(input_tokens={"a": 1})),
                             ("cache_creation str", dict(cache_creation="x")),
                             ("cache_creation int", dict(cache_creation=5))):
            with self.subTest(name):
                self.assertEqual(with_usage(**fields), invalid)
        self.assertEqual(with_usage(cache_read_input_tokens="40"), with_usage())
        self.assertEqual(with_usage(cache_read_input_tokens=None),
                         with_usage(cache_read_input_tokens=0))

    def test_aggregate_refuses_mixed_rate_cards_naming_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._aggregate_dir(Path(tmp), lambda doc: doc.update(rate_card="old"))
            result = self._aggregate(out)
            self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
            self.assertTrue(result.stderr.startswith("REFUSE: "), result.stderr)
            self.assertIn(str(out / "bad.json") + ": mixed rate-card versions", result.stderr)

    def _aggregate_dir(self, root, mutate=None):
        checkpoint = load("usage_checkpoint_malformed", HERE / "usage-checkpoint.py")
        source = root / "projects" / "s.jsonl"
        source.parent.mkdir(exist_ok=True)
        source.write_text("\n".join(self._valid_lines()) + "\n")
        doc = checkpoint.capture(source, "run", "2026-09-30T13:00:00Z", "final")
        if mutate:
            mutate(doc)
        out = root / "checkpoints"
        out.mkdir(exist_ok=True)
        (out / "bad.json").write_text(doc if isinstance(doc, str) else json.dumps(doc))
        return out

    def _aggregate(self, out):
        return subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                               "--aggregate-dir", str(out)], capture_output=True, text=True)

    def test_aggregate_refuses_bad_items_naming_the_file(self):
        def item(change):
            def mutate(doc):
                change(doc["selected_responses"])
            return mutate
        def drop(name):
            return item(lambda items: items[0].pop(name))
        cases = {
            "not valid json": lambda doc: "{not json",
            "selected_responses not a list": lambda doc: doc.update(selected_responses=5),
            "selected_responses a dict": lambda doc: doc.update(selected_responses={"a": 1}),
            "item not an object": item(lambda items: items.append(7)),
            "item null": item(lambda items: items.append(None)),
            "item message string": item(lambda items: items[0].update(message="x")),
            "item model a list": item(lambda items: items[0]["message"].update(model=["x"])),
            "item missing source": drop("source"),
            "item missing line": drop("line"),
            "item missing role": drop("role"),
            # #469: the latest-checkpoint comparison keys and orders on these
            **{"missing " + name: (lambda name: lambda doc: doc.pop(name) and None)(name)
               for name in ("run_id", "session_id", "captured_at", "status")},
            "run_id a list": lambda doc: doc.update(run_id=["run"]),
            "session_id null": lambda doc: doc.update(session_id=None),
            "captured_at an int": lambda doc: doc.update(captured_at=5),
            "status a list": lambda doc: doc.update(status=["final"]),
        }
        for name, mutate in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                def apply(doc, mutate=mutate):
                    replaced = mutate(doc)
                    if isinstance(replaced, str):
                        raise _Raw(replaced)
                try:
                    out = self._aggregate_dir(Path(tmp), apply)
                except _Raw as raw:
                    out = Path(tmp) / "checkpoints"
                    out.mkdir(exist_ok=True)
                    (out / "bad.json").write_text(raw.text)
                result = self._aggregate(out)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertTrue(result.stderr.startswith("REFUSE: "), result.stderr)
                self.assertIn(str(out / "bad.json"), result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_aggregate_refuses_mixed_captured_at_types_naming_the_file(self):
        # #469: two checkpoints of one run and session, one captured_at an int, used to
        # die comparing them; the odd one is refused whichever the glob reads first.
        for int_name, str_name in (("a-int.json", "z-str.json"), ("z-int.json", "a-str.json")):
            with self.subTest(int_name=int_name), tempfile.TemporaryDirectory() as tmp:
                out = self._aggregate_dir(Path(tmp))
                good = json.loads((out / "bad.json").read_text())
                (out / "bad.json").unlink()
                (out / str_name).write_text(json.dumps(good))
                (out / int_name).write_text(json.dumps(dict(good, captured_at=1)))
                result = self._aggregate(out)
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                self.assertTrue(result.stderr.startswith("REFUSE: "), result.stderr)
                self.assertIn(str(out / int_name), result.stderr)
                self.assertIn("captured_at is not a string (int)", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_aggregate_validates_every_document_before_printing(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._aggregate_dir(Path(tmp))
            good = json.loads((out / "bad.json").read_text())
            (out / "bad.json").unlink()
            (out / "a-good.json").write_text(json.dumps(good))
            second = json.loads(json.dumps(good))
            second["run_id"] = "run2"
            second["selected_responses"][0]["message"] = "x"
            (out / "z-bad.json").write_text(json.dumps(second))
            result = self._aggregate(out)
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertIn("z-bad.json", result.stderr)
            (out / "z-bad.json").unlink()
            ok = self._aggregate(out)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(json.loads(ok.stdout)["all_in_responses"], 3)


class _Raw(Exception):
    def __init__(self, text):
        super().__init__(text)
        self.text = text


class SessionDiscoveryEdgeTests(ScanFixture):
    """#397: what decides which transcripts a session owns cannot be narrowed silently, by an
    unsearchable directory, by the shape of HOME, or by the working directory."""

    STAMP = ("--capture-at", "2026-09-29T00:01:00Z", "--status", "final")

    def checkpoint_into(self, session, out, run_id="r", cwd=None):
        return subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                               "--session", str(session), "--run-id", run_id, *self.STAMP,
                               "--out-dir", str(out)], capture_output=True, text=True, cwd=cwd)

    def test_an_unsearchable_dir_that_could_hold_children_is_a_refuse_in_both_scripts(self):
        new, old = self.recycled_session()
        main = new / (SPLIT + ".jsonl")
        write_records(self.projects / "-demo-mmm-other" / "x.jsonl", [priced_parent("ox")])
        for index, (label, target, mode) in enumerate((
                ("the old project dir", old, 0),
                ("the session's uuid dir in the old project dir", old / SPLIT, 0),
                ("another project dir, which could hold one", self.projects / "-demo-mmm-other", 0),
                ("the projects dir itself, unlistable", self.projects, 0o300))):
            with self.subTest(label):
                out = self.root / ("out-%d" % index)
                before = target.stat().st_mode & 0o777
                target.chmod(mode)
                try:
                    if not chmod_restricts(target):
                        self.skipTest("chmod does not restrict reading here (root, or a filesystem that ignores modes)")
                    captured = self.checkpoint_into(main, out)
                    row = self.run_row(main)
                finally:
                    target.chmod(before)
                for name, result in (("checkpoint", captured), ("row", row)):
                    self.assertEqual(result.returncode, 1, (name, result.stderr))
                    self.assertTrue(result.stderr.startswith("REFUSE: "), (name, result.stderr))
                    self.assertIn(str(target), result.stderr, name)
                    self.assertNotIn("Traceback", result.stderr, name)
                    self.assertEqual(result.stdout, "", name)
                self.assertEqual(list(out.glob("*")) if out.exists() else [], [])

    def test_an_unsearchable_dir_off_every_root_path_is_not_refused(self):
        new, _ = self.recycled_session()
        main = new / (SPLIT + ".jsonl")
        def captured():
            done = subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                                   "--session", str(main), *self.STAMP],
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout
        clean = captured()
        notes = new / "notes"                 # a project dir's own subdir, on no root's path
        notes.mkdir()
        unreadable(self, notes)
        self.assertEqual(captured(), clean)
        self.assertEqual(self.run_row(main).returncode, 0)

    def test_session_id_lookup_survives_glob_characters_in_home(self):
        home = self.root / "home[x]*"
        project = home / ".claude" / "projects" / "-p"
        write_records(project / (SPLIT + ".jsonl"), [priced_parent("gp")])
        write_records(project / SPLIT / "subagents" / "agent-g.jsonl", [priced_child("gc")])
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            captured = subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                                       "--session", SPLIT, *self.STAMP],
                                      capture_output=True, text=True)
            row = self.run_row(SPLIT)
        self.assertEqual(captured.returncode, 0, captured.stderr)
        doc = json.loads(captured.stdout)
        self.assertEqual(doc["session_id"], SPLIT)
        self.assertEqual(len(doc["source_coverage"]), 2)
        self.assertEqual(row.returncode, 0, row.stderr)
        self.assertIn(SPLIT[:8], row.stdout)

    def test_a_relative_session_path_stores_the_same_absolute_paths(self):
        new, _ = self.recycled_session()
        # The working directory comes back symlink-resolved (macOS /var is /private/var), so
        # the absolute run names the same directory the same way.
        absolute = subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                                   "--session", str(new.resolve() / (SPLIT + ".jsonl")),
                                   *self.STAMP],
                                  capture_output=True, text=True)
        relative = subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                                   "--session", SPLIT + ".jsonl", *self.STAMP],
                                  capture_output=True, text=True, cwd=new)
        self.assertEqual((absolute.returncode, relative.returncode), (0, 0), relative.stderr)
        doc = json.loads(relative.stdout)
        self.assertTrue(all(os.path.isabs(part["path"]) for part in doc["source_coverage"]))
        self.assertTrue(all(os.path.isabs(item["source"]) for item in doc["selected_responses"]))
        self.assertEqual(doc, json.loads(absolute.stdout))

    def test_an_absolute_path_through_a_symlink_and_dotdot_is_kept_as_given(self):
        # `lnk/..` names the directory above lnk's TARGET; collapsing `..` lexically would
        # name a different (here missing) file. An absolute path is stored exactly as given.
        new, _ = self.recycled_session()
        (new / "deep").mkdir()
        link = self.root / "lnk"
        link.symlink_to(new / "deep")
        given = str(link) + "/../" + SPLIT + ".jsonl"
        done = subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                               "--session", given, *self.STAMP], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["source_coverage"][0]["path"], given)

    def test_aggregate_counts_checkpoints_without_session_project_dirs(self):
        new, old = self.recycled_session()
        out = self.root / "checkpoints"
        for session, run_id in ((new / (SPLIT + ".jsonl"), "r1"), (old / (FOREIGN + ".jsonl"), "r2")):
            self.assertEqual(self.checkpoint_into(session, out, run_id).returncode, 0)
        def aggregate():
            done = self.run_checkpoint("--aggregate-dir", str(out))
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)
        self.assertEqual(aggregate()["quality"]["checkpoints_without_session_project_dirs"], 0)
        first = sorted(out.glob("*.json"))[0]
        doc = json.loads(first.read_text())
        del doc["session_project_dirs"]                 # as a checkpoint from before #394
        first.write_text(json.dumps(doc))
        self.assertEqual(aggregate()["quality"]["checkpoints_without_session_project_dirs"], 1)


class TrendArgumentTests(unittest.TestCase):
    """usage-trend.py refuses any undocumented argument, and answers -h/--help, before any
    side effect. On 2026-11-13 `usage-trend.py --help` fell through to the daily run, which
    scanned, committed and pushed the usage history. Every case runs the real __main__ in a
    subprocess against a temp HOME whose history repo pushes to a local bare repo, with
    global and system git config disabled; the bare run is the control that proves the
    fixture sees a sync when one happens."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home, self.remote = root / "home", root / "remote.git"
        self.hist = self.home / ".claude" / "usage-history"
        (self.home / ".claude" / "projects").mkdir(parents=True)
        self.env = dict(os.environ, HOME=str(self.home), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote))
        self.git("init", "-q", "-b", "main", str(self.hist))
        (self.hist / "README").write_text("fixture\n")
        self.git("-C", str(self.hist), "add", "README")
        self.git("-C", str(self.hist), "commit", "-q", "-m", "seed")
        self.git("-C", str(self.hist), "remote", "add", "origin", str(self.remote))
        self.git("-C", str(self.hist), "push", "-q", "-u", "origin", "main")

    def git(self, *args):
        return subprocess.run(["git", *args], env=self.env, check=True, capture_output=True,
                              text=True).stdout

    def state(self):
        files = {str(p.relative_to(self.home)): p.read_bytes()
                 for p in sorted(self.home.rglob("*")) if p.is_file()}
        return files, self.git("--git-dir", str(self.remote), "for-each-ref")

    def trend(self, *argv):
        return subprocess.run([sys.executable, str(HERE / "usage-trend.py"), *argv],
                              cwd=self.home, env=self.env, capture_output=True, text=True,
                              timeout=120)

    def test_help_prints_usage_and_touches_nothing(self):
        before = self.state()
        for argv in (["--help"], ["-h"], ["--no-sync", "--help"], ["--week", "--write", "-h"]):
            with self.subTest(argv=argv):
                result = self.trend(*argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Usage:", result.stdout)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.state(), before)

    def test_undocumented_arguments_are_refused_before_anything_runs(self):
        before = self.state()
        cases = ((["--hlep"], 2, "unknown argument '--hlep'"),
                 (["--json", "--bogus"], 2, "unknown argument '--bogus'"),
                 (["positional"], 2, "unknown argument 'positional'"),
                 (["--no-sync=1"], 2, "unknown argument '--no-sync=1'"),
                 (["--week", "--weeks"], 1, "--weeks needs a number"),
                 (["--week", "--weeks", "x"], 1, "--weeks needs a number"))
        for argv, code, message in cases:
            with self.subTest(argv=argv):
                result = self.trend(*argv)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.state(), before)

    def test_documented_flags_still_run_and_the_bare_run_still_syncs(self):
        before_refs = self.state()[1]
        for argv in (["--week", "--close-label"], ["--week", "--weeks", "3", "--oneline"],
                     ["--no-sync", "--json"], ["--no-sync", "--all"]):
            with self.subTest(argv=argv):
                result = self.trend(*argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.state()[1], before_refs)      # none of these pushes
        synced = self.trend()                  # the control: the daily run commits and pushes
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.assertNotEqual(self.state()[1], before_refs)
        self.assertIn("usage: ", self.git("--git-dir", str(self.remote), "log", "-1",
                                          "--format=%s", "main"))


class SessionFolderParityTests(SessionFixture):
    """review-result.py and the usage scripts find a session's children with two
    implementations, kept apart on purpose (skill-templates#481): a shared helper in either
    file would change what every install has to copy. This pins that the two agree, so
    neither can drift alone.

    review-result.py: resolve_session_dir(sid), then _session_folders and sidecar_dirs /
    iter_agent_jsonl (#384). The usage scripts: session_subagent_roots(transcript), then
    session_child_files (#254, #377, #397). Both are compared as SORTED REALPATH LISTS,
    not sets, so a lost realpath dedupe on either side shows up as a duplicate.

    The parity is over the folders and transcripts each side READS. Which folder
    resolve_session_dir picks does not reach that output (sidecar_dirs reads every folder of
    the session either way); only whether it resolves or REFUSES does. Two differences are
    deliberate and pinned below rather than hidden: depth below workflows/<run>/, and a
    session that review-result.py cannot attribute to one folder. One more is out of scope
    here: an unsearchable folder is counted as non-empty by review-result.py's resolver
    (_has_children) and REFUSED by the usage scripts (_refuse_hidden_roots, #397)."""

    def setUp(self):
        super().setUp()
        self.rr = load("review_result_parity", HERE / "review-result.py")

    def finders(self, transcript):
        """(review-result's view, the usage scripts' view): each is (subagents folders,
        agent transcripts), as sorted realpath lists."""
        sid = os.path.basename(str(transcript))[:-len(".jsonl")]
        session_dir = self.rr.resolve_session_dir(sid)
        # sidecar_dirs is what review-result.py reads from: each subagents/ folder plus its
        # workflows/<run>/ folders. Its subagents/ entries are the folders compared here.
        rr_folders = [d for d in self.rr.sidecar_dirs(session_dir) if os.path.basename(d) == "subagents"]
        rr_view = (sorted(os.path.realpath(d) for d in rr_folders),
                   sorted(os.path.realpath(p) for p in self.rr.iter_agent_jsonl(session_dir)))
        roots, _main_dir = usage_accounting.session_subagent_roots(str(transcript))
        files, _holding = usage_accounting.session_child_files(roots)
        ua_view = (sorted(os.path.realpath(r) for r in roots),
                   sorted(os.path.realpath(f) for f in files
                          if fnmatch.fnmatch(os.path.basename(f), "agent-*.jsonl")))
        return rr_view, ua_view

    def assert_agree(self, transcript, folders, agents):
        rr_view, ua_view = self.finders(transcript)
        self.assertEqual(rr_view, ua_view)
        # Agreement is not enough: two finders that both lost a folder would agree too.
        self.assertEqual(len(ua_view[0]), folders)
        self.assertEqual(len(ua_view[1]), agents)

    def child(self, project, *parts, sid=SPLIT):
        write_records(self.projects / project / sid / "subagents" / Path(*parts), [priced_child(parts[-1])])

    def main_transcript(self, project, sid=SPLIT):
        path = self.projects / project / (sid + ".jsonl")
        write_records(path, [priced_parent(project)])
        return path

    def test_one_project_dir_with_direct_and_workflow_children(self):
        transcript = self.main_transcript("-only")
        self.child("-only", "agent-a1.jsonl")
        self.child("-only", "workflows", "wf_1", "agent-b2.jsonl")
        self.child("-only", "workflows", "wf_1", "journal.jsonl")   # no agent: neither counts it
        self.child("-only", "workflows", "wf_2", "agent-c3.jsonl")
        self.assert_agree(transcript, folders=1, agents=3)

    def test_recycled_session_children_in_both_dirs(self):
        # The new dir sorts after the old one, so discovery order and sorted order differ.
        transcript = self.main_transcript("-zzz-new")
        self.child("-zzz-new", "agent-0e.jsonl")
        self.child("-aaa-old", "agent-0a.jsonl")
        self.child("-aaa-old", "workflows", "wf_x", "agent-0b.jsonl")
        self.main_transcript("-aaa-old", sid=FOREIGN)                            # another session's tree
        self.child("-aaa-old", "agent-ff.jsonl", sid=FOREIGN)
        self.assert_agree(transcript, folders=2, agents=3)

    def test_recycled_session_every_child_in_the_old_dir_no_folder_beside_the_transcript(self):
        transcript = self.main_transcript("-zzz-new")
        self.child("-aaa-old", "agent-0a.jsonl")
        self.child("-aaa-old", "workflows", "wf_x", "agent-0b.jsonl")
        self.assert_agree(transcript, folders=1, agents=2)

    def test_recycled_session_with_an_eager_empty_folder_beside_the_transcript(self):
        transcript = self.main_transcript("-zzz-new")
        (self.projects / "-zzz-new" / SPLIT / "subagents").mkdir(parents=True)
        self.child("-aaa-old", "agent-0a.jsonl")
        self.assert_agree(transcript, folders=2, agents=1)

    def test_three_dirs_one_holding_only_workflow_children(self):
        transcript = self.main_transcript("-mmm-now")
        self.child("-mmm-now", "agent-01.jsonl")
        self.child("-aaa-first", "agent-02.jsonl")
        self.child("-zzz-second", "workflows", "wf_y", "agent-03.jsonl")
        self.assert_agree(transcript, folders=3, agents=3)

    def test_a_symlinked_alias_of_a_project_dir_is_one_folder(self):
        transcript = self.main_transcript("-zzz-new")
        self.child("-zzz-new", "agent-0e.jsonl")
        self.child("-aaa-old", "agent-0a.jsonl")
        (self.projects / "-bbb-alias").symlink_to(self.projects / "-aaa-old", target_is_directory=True)
        self.assert_agree(transcript, folders=2, agents=2)

    def test_an_alias_of_the_transcripts_own_dir_still_resolves_to_one_session(self):
        # Without the realpath dedupe in review-result.py's matching, the alias would be a
        # second folder beside a main transcript, and resolution would REFUSE.
        transcript = self.main_transcript("-aaa-old")
        self.child("-aaa-old", "agent-0a.jsonl")
        (self.projects / "-bbb-alias").symlink_to(self.projects / "-aaa-old", target_is_directory=True)
        self.assert_agree(transcript, folders=1, agents=1)

    def test_a_subagents_folder_symlinked_to_another_is_read_once(self):
        transcript = self.main_transcript("-zzz-new")
        self.child("-zzz-new", "agent-0e.jsonl")
        self.child("-zzz-new", "workflows", "wf_x", "agent-0b.jsonl")
        (self.projects / "-aaa-old" / SPLIT).mkdir(parents=True)
        (self.projects / "-aaa-old" / SPLIT / "subagents").symlink_to(
            self.projects / "-zzz-new" / SPLIT / "subagents", target_is_directory=True)
        self.assert_agree(transcript, folders=1, agents=2)

    def test_two_holding_folders_with_no_transcript_beside_either_is_where_review_result_refuses(self):
        """The second deliberate difference: with the main transcript in a third dir that has
        no folder of its own, and children in two others, review-result.py cannot say which
        folder is the session's and REFUSES, while the usage scripts read both."""
        transcript = self.main_transcript("-mmm-now")
        self.child("-aaa-first", "agent-01.jsonl")
        self.child("-zzz-second", "agent-02.jsonl")
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            self.rr.resolve_session_dir(SPLIT)
        self.assertIn("none holds the main transcript and 2 are non-empty", err.getvalue())
        roots, _main_dir = usage_accounting.session_subagent_roots(str(transcript))
        files, _holding = usage_accounting.session_child_files(roots)
        self.assertEqual(sorted(os.path.basename(f) for f in files), ["agent-01.jsonl", "agent-02.jsonl"])

    def test_depth_beyond_a_workflow_run_is_where_the_two_differ(self):
        """The one known difference, kept on purpose: review-result.py looks one level into
        subagents/workflows/<run>/ (the deepest the harness writes), while
        session_child_files walks every depth. A change to either side's depth fails here,
        so the #481 decision is revisited rather than silently outgrown."""
        transcript = self.main_transcript("-only")
        self.child("-only", "agent-a1.jsonl")
        self.child("-only", "workflows", "wf_1", "nested", "agent-d4.jsonl")
        rr_view, ua_view = self.finders(transcript)
        self.assertEqual(rr_view[0], ua_view[0])
        self.assertEqual([os.path.basename(p) for p in rr_view[1]], ["agent-a1.jsonl"])
        self.assertEqual([os.path.basename(p) for p in ua_view[1]], ["agent-a1.jsonl", "agent-d4.jsonl"])


class CodexHostedSessionTests(ScanFixture):
    """usage-checkpoint.py and usage-benchmark-row.py accept a Codex-hosted session (#411)."""
    FIXTURE = HERE / "fixtures" / "codex-rollout-invented.jsonl"
    SID = "cdx-invented-0001"

    def setUp(self):
        super().setUp()
        self.codex = self.root / "codex"
        self.day = self.codex / "sessions" / "2030" / "01" / "02"
        self.day.mkdir(parents=True)
        self.rollout = self.day / ("rollout-2030-01-02T03-00-00-%s.jsonl" % self.SID)
        shutil.copy(self.FIXTURE, self.rollout)
        patch = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex)})
        patch.start()
        self.addCleanup(patch.stop)

    def test_checkpoint_by_id_records_host_and_leaves_cost_null(self):
        doc, _ = self.capture(self.SID)
        self.assertEqual(doc["host"], "codex")
        self.assertIsNone(doc["cost_usd"])
        self.assertFalse(doc["priced"])
        self.assertEqual(doc["session_id"], self.SID)
        self.assertEqual(doc["observed_cumulative_usage"]["total_tokens"], 300)
        self.assertEqual(doc["observation_count"], 2)
        self.assertEqual(doc["source_coverage"][0]["sha256"],
                         hashlib.sha256(self.FIXTURE.read_bytes()).hexdigest())
        self.assertNotIn("parent", doc)      # no Claude dollar sections to read by mistake

    def test_checkpoint_by_explicit_path_matches_by_id(self):
        by_id, _ = self.capture(self.SID)
        by_path, _ = self.capture(self.rollout)
        for doc in (by_id, by_path):
            doc.pop("captured_at")
        self.assertEqual(by_id, by_path)

    def test_checkpoint_missing_sources_refuse(self):
        shutil.rmtree(self.codex / "sessions")
        done = self.run_checkpoint("--session", self.SID)
        self.assertEqual(done.returncode, 1)
        self.assertIn("REFUSE: session ID resolves to 0 main transcripts", done.stderr)
        empty = self.root / "rollout-empty.jsonl"
        empty.write_text(json.dumps({"type": "session_meta", "payload": {"id": "cdx-empty"}}) + "\n")
        done = self.run_checkpoint("--session", str(empty))
        self.assertEqual(done.returncode, 1)
        self.assertIn("holds no measured token usage", done.stderr)
        self.assertEqual(done.stdout, "")

    def test_checkpoint_cross_host_id_refuses(self):
        write_records(self.projects / "-demo" / (self.SID + ".jsonl"), [priced_parent("p1")])
        done = self.run_checkpoint("--session", self.SID)
        self.assertEqual(done.returncode, 1)
        self.assertIn("both a Claude transcript and a Codex rollout", done.stderr)

    def test_checkpoint_two_rollouts_for_one_id_refuse(self):
        shutil.copy(self.FIXTURE, self.day / ("rollout-2030-01-02T05-00-00-%s.jsonl" % self.SID))
        done = self.run_checkpoint("--session", self.SID)
        self.assertEqual(done.returncode, 1)
        self.assertIn("resolves to 2 Codex rollouts", done.stderr)

    def test_aggregation_keeps_codex_out_of_claude_totals(self):
        write_records(self.projects / "-demo" / (SPLIT + ".jsonl"), [priced_parent("p1")])
        out = self.root / "checkpoints"
        for ref in (SPLIT, self.SID):
            done = self.run_checkpoint("--session", ref, "--out-dir", str(out), "--status", "final")
            self.assertEqual(done.returncode, 0, done.stderr)
        claude_only = self.root / "claude-only"
        claude_only.mkdir()
        for f in out.glob(SPLIT + "*.json"):
            shutil.copy(f, claude_only)
        both = subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                               "--aggregate-dir", str(out)], capture_output=True, text=True)
        only = subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                               "--aggregate-dir", str(claude_only)], capture_output=True, text=True)
        self.assertEqual(both.returncode, 0, both.stderr)
        merged, solo = json.loads(both.stdout), json.loads(only.stdout)
        self.assertEqual(merged.pop("codex_sessions_excluded_from_totals"), 1)
        sessions = merged.pop("codex_sessions")
        self.assertEqual(sessions[0]["session_id"], self.SID)
        self.assertIsNone(sessions[0]["cost_usd"])
        for doc in (merged, solo):          # checkpoint file names differ; the totals do not
            doc.pop("source_checkpoints")
        self.assertEqual(merged, solo)
        self.assertNotIn("codex_sessions", solo)

    def test_row_by_id_and_path_names_host_and_marks_unmeasured_na(self):
        want = ("| 01-02 | cdx-inve | 1.5 | n/a | n/a | n/a | n/a | <workload note> · host: codex"
                " · subagents: n/a · work: 0pr/0iss · cost: n/a |")
        for ref in (self.SID, str(self.rollout)):
            done = self.run_row(ref)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout.strip(), want)
        self.assertIn("total_tokens 300", done.stderr)

    def test_row_missing_source_and_cross_host_refuse(self):
        done = self.run_row("cdx-nosuch")
        self.assertEqual(done.returncode, 1)
        self.assertIn("no transcript matching 'cdx-nosuch' (looked in", done.stderr)
        self.assertEqual(done.stdout, "")
        write_records(self.projects / "-demo" / (self.SID + ".jsonl"), [priced_parent("p1")])
        done = self.run_row(self.SID)
        self.assertEqual(done.returncode, 1)
        self.assertIn("both a Claude transcript and a Codex rollout", done.stderr)
        self.assertEqual(done.stdout, "")


    # ---- review round 1 (#545): install gap, host provenance, one-read snapshot, bucket rules

    def test_claude_only_install_works_without_codex_usage(self):
        """An install of just the two scripts and the engine, no repo on PYTHONPATH, still
        gives a Claude row and checkpoint; a Codex input is a REFUSE naming the missing file."""
        install = self.root / "install"
        install.mkdir()
        for name in ("usage-benchmark-row.py", "usage-checkpoint.py", "usage_accounting.py"):
            shutil.copy(HERE / name, install / name)
        write_records(self.projects / "-demo" / (SPLIT + ".jsonl"), [priced_parent("p1")])
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PATH"] = "/usr/bin:/bin"
        def run(script, *args):
            return subprocess.run([sys.executable, "-B", str(install / script), *args],
                                  capture_output=True, text=True, env=env, cwd=str(self.root))
        row = run("usage-benchmark-row.py", SPLIT)
        self.assertEqual(row.returncode, 0, row.stderr)
        self.assertTrue(row.stdout.startswith("| "))
        self.assertNotIn("host:", row.stdout)
        cp = run("usage-checkpoint.py", "--session", SPLIT)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertNotIn("host", json.loads(cp.stdout))
        # Without codex_usage.py the host is still classified by usage_accounting.py: a rollout
        # renamed away from `rollout-*` (content) or kept under CODEX_HOME/sessions (place) is
        # a REFUSE too, never an empty Claude checkpoint.
        renamed = self.root / "copied-session.jsonl"
        shutil.copy(self.FIXTURE, renamed)
        placed = self.day / "session.jsonl"
        shutil.copy(self.FIXTURE, placed)
        for src in (self.rollout, renamed, placed):
            for script, args in (("usage-benchmark-row.py", (str(src),)),
                                 ("usage-checkpoint.py", ("--session", str(src)))):
                done = run(script, *args)
                self.assertEqual(done.returncode, 1, (script, src.name, done.stdout))
                self.assertIn("cp assets/scripts/codex_usage.py", done.stderr)
                self.assertEqual(done.stdout, "")

    def test_invalid_rollout_is_never_reclassified_as_claude(self):
        bad = self.day / "rollout-2030-01-02T06-00-00-cdx-badlead-0003.jsonl"
        bad.write_text("{not json\n" + self.FIXTURE.read_text())
        out = self.root / "ck"
        for ref in (str(bad), "cdx-badlead-0003"):
            done = self.run_checkpoint("--session", ref, "--out-dir", str(out))
            self.assertEqual(done.returncode, 1, ref)
            self.assertIn("REFUSE: Codex rollout", done.stderr)
            self.assertIn("malformed_json", done.stderr)
            self.assertNotIn("{not json", done.stderr)
            self.assertEqual(done.stdout, "")
            row = self.run_row(ref)
            self.assertEqual(row.returncode, 1, ref)
            self.assertIn("malformed_json", row.stderr)
            self.assertEqual(row.stdout, "")
        self.assertFalse(out.exists())     # nothing was written, so nothing can be aggregated

    def test_snapshot_derives_everything_from_one_read(self):
        before = self.FIXTURE.read_bytes()
        original = codex_usage.report
        def appending_report(paths, texts=None):
            result = original(paths, texts=texts)
            with open(paths[0], "a") as fh:     # a live writer lands a record mid-capture
                fh.write(json.dumps({"timestamp": "2030-01-02T09:00:00.000Z", "type": "event_msg",
                    "payload": {"type": "token_count", "info": {"total_token_usage": {
                        "input_tokens": 900, "output_tokens": 100, "total_tokens": 1000}}}}) + "\n")
            return result
        with mock.patch.object(codex_usage, "report", appending_report):
            snap = codex_usage.snapshot(str(self.rollout))
        self.assertEqual(snap["bytes"], len(before))
        self.assertEqual(snap["sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(snap["last"], "2030-01-02T04:30:00.000Z")
        self.assertEqual(snap["session"]["observed_cumulative_usage"]["total_tokens"], 300)

    def _capture(self, out, *args):
        done = self.run_checkpoint("--session", self.SID, "--out-dir", str(out), *args)
        self.assertEqual(done.returncode, 0, done.stderr)
        return Path(done.stdout.strip())

    def _aggregate(self, out):
        done = subprocess.run([sys.executable, str(HERE / "usage-checkpoint.py"),
                               "--aggregate-dir", str(out)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_codex_bucket_latest_only_never_summed(self):
        out = self.root / "ck"
        self._capture(out, "--run-id", "run-a", "--capture-at", "2030-01-02T05:00:00Z")
        with self.rollout.open("a") as fh:
            fh.write(json.dumps({"timestamp": "2030-01-02T06:00:00.000Z", "type": "event_msg",
                "payload": {"type": "token_count", "info": {"total_token_usage": {
                    "input_tokens": 350, "cached_input_tokens": 150, "output_tokens": 50,
                    "reasoning_output_tokens": 20, "total_tokens": 400}}}}) + "\n")
        self._capture(out, "--run-id", "run-a", "--status", "final", "--capture-at", "2030-01-02T07:00:00Z")
        agg = self._aggregate(out)
        self.assertEqual(agg["codex_sessions_excluded_from_totals"], 1)
        (item,) = agg["codex_sessions"]
        self.assertEqual((item["status"], item["observed_cumulative_usage"]["total_tokens"]), ("final", 400))
        self.assertEqual(agg["sessions"], 0)

    def test_codex_bucket_equal_timestamp_prefers_final(self):
        out = self.root / "ck"
        path = self._capture(out, "--run-id", "run-a", "--capture-at", "2030-01-02T05:00:00Z")
        doc = json.loads(path.read_text())
        doc["status"] = "final"
        doc["observed_cumulative_usage"] = dict(doc["observed_cumulative_usage"], total_tokens=999)
        (out / "tie-final.json").write_text(json.dumps(doc))
        (item,) = self._aggregate(out)["codex_sessions"]
        self.assertEqual((item["status"], item["observed_cumulative_usage"]["total_tokens"]), ("final", 999))

    def test_codex_bucket_separate_run_ids_stay_separate(self):
        out = self.root / "ck"
        self._capture(out, "--run-id", "run-a", "--capture-at", "2030-01-02T05:00:00Z")
        self._capture(out, "--run-id", "run-b", "--capture-at", "2030-01-02T05:00:01Z")
        agg = self._aggregate(out)
        self.assertEqual(agg["codex_sessions_excluded_from_totals"], 2)
        self.assertEqual([c["run_id"] for c in agg["codex_sessions"]], ["run-a", "run-b"])

    def test_codex_checkpoint_never_overwrites(self):
        out = self.root / "ck"
        args = ("--run-id", "run-a", "--capture-at", "2030-01-02T05:00:00Z")
        first = self._capture(out, *args)
        text = first.read_text()
        done = self.run_checkpoint("--session", self.SID, "--out-dir", str(out), *args)
        self.assertEqual(done.returncode, 1)
        self.assertIn("REFUSE:", done.stderr)
        self.assertEqual(first.read_text(), text)


class CodexFixtureUsageTests(unittest.TestCase):
    """Invented counter records only; no Codex home or real sessions are read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="codex-invented-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def fixture(self, name, sid="invented-root", rows=None):
        path = self.root / name
        records = [{"type": "session_meta", "payload": {"id": sid}}] + (rows or [])
        path.write_text("\n".join(json.dumps(x) for x in records) + "\n")
        return path

    def observation(self, minute, incoming=100, output=20, cached=40, reasoning=5):
        total = {"input_tokens": incoming, "output_tokens": output,
                 "total_tokens": incoming + output,
                 "cached_input_tokens": cached, "reasoning_output_tokens": reasoning}
        return {"type": "event_msg", "timestamp": f"2030-01-02T03:{minute:02}:00Z",
                "payload": {"type": "token_count", "info": {
                    "total_token_usage": total, "last_token_usage": dict(total)}}}

    def test_cumulative_replays_and_subsets_are_not_added_twice(self):
        a = self.observation(1)
        b = self.observation(2, incoming=150, output=30, cached=60, reasoning=8)
        first = self.fixture("first.jsonl", rows=[a, a, b])
        replay = self.fixture("replay.jsonl", rows=[a, b])
        before = {p: p.read_bytes() for p in (first, replay)}
        result = codex_usage.report([first, replay, first])
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["duplicate_input_paths"], 1)
        session = result["sessions"][0]
        self.assertEqual(session["observed_cumulative_usage"]["total_tokens"], 180)
        self.assertEqual(sum(session["disjoint_usage"].values()), 180)
        self.assertEqual(session["repeated_counter_observations"], 3)
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertEqual(set(self.root.iterdir()), set(before))

    def test_distinct_root_and_child_observations_have_no_grand_total(self):
        root = self.fixture("root.jsonl", rows=[self.observation(1)])
        child = self.fixture("child.jsonl", sid="invented-child", rows=[self.observation(1)])
        result = codex_usage.report([root, child])
        self.assertEqual(len(result["sessions"]), 2)
        self.assertIsNone(result["aggregate_usage"])
        self.assertFalse(result["coverage_complete"])
        self.assertEqual(result["hierarchy_coverage"], "unknown")
        self.assertEqual(result["pricing_coverage"], "unknown")
        self.assertTrue(all(s["cost_usd"] is None for s in result["sessions"]))

    def test_absent_subset_is_unknown_not_zero(self):
        row = self.observation(1)
        del row["payload"]["info"]["total_token_usage"]["cached_input_tokens"]
        result = codex_usage.report([self.fixture("missing-subset.jsonl", rows=[row])])
        session = result["sessions"][0]
        self.assertIsNone(session["disjoint_usage"]["uncached_input_tokens"])
        self.assertEqual(session["unknown_counter_fields"], ["cached_input_tokens"])

    def test_regressions_and_same_time_conflicts_are_not_guessed(self):
        for rows, expected in [([self.observation(1), self.observation(2, incoming=50)], "counter_regression"),
                               ([self.observation(1), self.observation(1, incoming=150)], "conflicting_observation_timestamp")]:
            with self.subTest(expected=expected):
                result = codex_usage.report([self.fixture("ambiguous.jsonl", rows=rows)])
                self.assertIsNone(result["sessions"][0]["observed_cumulative_usage"])
                self.assertIn(expected, [d["code"] for d in result["diagnostics"]])

    def test_invalid_counters_and_timestamps_are_not_zeroed(self):
        for key, value in [("input_tokens", True), ("output_tokens", -1),
                           ("cached_input_tokens", 101), ("reasoning_output_tokens", 21),
                           ("total_tokens", 999), ("input_tokens", float("nan"))]:
            with self.subTest(key=key, value=value):
                row = self.observation(1)
                row["payload"]["info"]["total_token_usage"][key] = value
                result = codex_usage.report([self.fixture("invalid.jsonl", rows=[row])])
                self.assertTrue(result["diagnostics"])
                self.assertIsNone(result["sessions"][0]["observed_cumulative_usage"])
        row = self.observation(1)
        row["timestamp"] = "2030-01-02T03:01:00"
        result = codex_usage.report([self.fixture("no-offset.jsonl", rows=[row])])
        self.assertIn("invalid_observation_timestamp", [d["code"] for d in result["diagnostics"]])

    def test_optional_regression_survives_omission_and_later_recovery(self):
        for field, values in [("cached_input_tokens", [40, None, 30, 50]),
                              ("reasoning_output_tokens", [5, None, 3, 8])]:
            with self.subTest(field=field):
                rows = [self.observation(n + 1, incoming=100 + n * 20, output=20 + n * 5)
                        for n in range(4)]
                for row, value in zip(rows, values):
                    usage = row["payload"]["info"]["total_token_usage"]
                    if value is None:
                        del usage[field]
                    else:
                        usage[field] = value
                path = self.fixture("gap-regression.jsonl", rows=rows)
                result = codex_usage.report([path])
                self.assertIsNone(result["sessions"][0]["observed_cumulative_usage"])
                self.assertIn({"code": "counter_regression", "source": str(path), "line": 4},
                              result["diagnostics"])

    def test_no_measurement_diagnostic_identifies_its_file(self):
        path = self.fixture("no-measurement.jsonl")
        result = codex_usage.report([path])
        self.assertEqual(result["diagnostics"], [{"code": "no_measured_usage",
                         "source": str(path), "line": 0}])

    def test_unknown_identity_and_last_only_never_make_totals(self):
        path = self.root / "no-identity.jsonl"
        path.write_text(json.dumps(self.observation(1)))
        result = codex_usage.report([path])
        self.assertEqual(result["sessions"], [])
        self.assertIn("missing_session_identity", [d["code"] for d in result["diagnostics"]])
        row = self.observation(1)
        del row["payload"]["info"]["total_token_usage"]
        result = codex_usage.report([self.fixture("last-only.jsonl", rows=[row])])
        self.assertIsNone(result["sessions"][0]["observed_cumulative_usage"])

    def test_diagnostics_do_not_copy_record_text_and_cli_never_discovers_home(self):
        path = self.fixture("bad.jsonl")
        with path.open("a") as stream:
            stream.write('{"invented_prompt":"DO_NOT_COPY_FIXTURE_TEXT"\n')
        result = codex_usage.report([path, self.root / "absent.jsonl"])
        self.assertNotIn("DO_NOT_COPY_FIXTURE_TEXT", json.dumps(result))
        scratch_cwd = self.root / "scratch-cwd"
        scratch_cwd.mkdir()
        with mock.patch.object(Path, "home", side_effect=AssertionError("home discovery forbidden")):
            codex_usage.report([path])
        run = subprocess.run([sys.executable, "-I", "-B", str(HERE / "codex_usage.py"), str(path)],
                             cwd=scratch_cwd, text=True, capture_output=True)
        self.assertEqual(run.returncode, 1)
        self.assertFalse(list(scratch_cwd.iterdir()))
        self.assertFalse(json.loads(run.stdout)["coverage_complete"])

    def test_conflicting_file_identities_and_unreadable_sources_are_visible(self):
        row = self.observation(1)
        path = self.fixture("conflicting.jsonl", rows=[row, {
            "type": "session_meta", "payload": {"id": "invented-other"}}])
        result = codex_usage.report([path, self.root / "absent.jsonl"])
        self.assertEqual(result["sessions"], [])
        self.assertEqual({d["code"] for d in result["diagnostics"]},
                         {"ambiguous_session_identity", "unreadable_source"})


if __name__ == "__main__":
    unittest.main()
