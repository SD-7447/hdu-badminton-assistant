import http.client
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from venue_api import ApiError, HttpTransport
from venue_history import History
from test_venue_api import config, session


class HistoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cfg = config()
        self.history = History(self.root)
        self.run_id = "a" * 32
        self.attempt_id = "b" * 32

    def test_timeout_keeps_candidate_latency_and_reconciliation_without_secrets(self):
        self.history.start(self.run_id, self.cfg)
        self.history.record(self.run_id, {
            "event": "attempt", "phase": "prepare", "attempt_id": self.attempt_id,
            "candidate": {"site_id": 6, "start": "17:00", "end": "19:00", "token": "never-store"},
        })
        self.history.record(self.run_id, {
            "event": "request", "phase": "prepare", "attempt_id": self.attempt_id,
            "code": "READ_TIMEOUT", "elapsed_ms": 2010, "message": "never-store", "body": "never-store",
        })
        for phase, code in [("prepare", "READ_TIMEOUT"), ("reconcile", "NO_MATCH")]:
            self.history.record(self.run_id, {"event": "check", "phase": phase, "code": code, "attempt_id": self.attempt_id})
        self.history.finish(self.run_id, "UNKNOWN", self.cfg.target_date)
        reopened = History(self.root)
        item = reopened.list_runs(0)["runs"][0]
        self.assertEqual(item["state"], "UNKNOWN")
        for text in ("6 号场 17:00–19:00", "读取响应超时", "2010.00 ms", "查单未确认"):
            self.assertIn(text, item["summary"])
        self.assertNotIn("never-store", json.dumps(reopened.details(self.run_id, 0)))

    def test_legacy_prepare_remains_unspecified_and_import_is_idempotent(self):
        dated = self.root / "journals"
        dated.mkdir()
        journal = dated / "2026-11-28.json"
        journal.write_text(json.dumps({
            "target_date": "2026-11-28", "state": "UNKNOWN", "resume": "prepare",
            "updated_at": "2026-11-26T20:00:03.683308+08:00",
            "candidate": {"site_id": 6, "start": "17:00", "end": "19:00"},
        }), encoding="utf-8")
        for _ in range(2):
            self.history.import_legacy()
        rows = self.history.list_runs(0)["runs"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["summary"], "预提交结果不明确，查单未确认")

    def test_unavailable_order_service_does_not_count_as_an_empty_order_list(self):
        self.history.start(self.run_id, self.cfg)
        for phase, code in [("prepare", "HTTP_5XX"), ("reconcile", "RATE")]:
            self.history.record(self.run_id, {"event": "request", "phase": phase, "code": code})
        self.history.finish(self.run_id, "UNKNOWN", self.cfg.target_date)
        self.assertIn("查单未取得有效结果", self.history.list_runs(0)["runs"][0]["summary"])

    def test_crash_recovers_unknown_only_for_matching_pending_journal(self):
        other_id = "c" * 32
        self.history.start(self.run_id, self.cfg)
        self.history.start(other_id, self.cfg)
        dated = self.root / "journals"
        dated.mkdir()
        (dated / (self.cfg.target_date + ".json")).write_text(json.dumps({
            "state": "PREPARE_SENT", "run_id": self.run_id, "resume": "prepare",
        }), encoding="utf-8")
        self.history.recover()
        rows = {row["id"]: row for row in self.history.list_runs(0)["runs"]}
        self.assertEqual(rows[self.run_id]["state"], "UNKNOWN")
        self.assertIn("尚待查单", rows[self.run_id]["summary"])
        self.assertEqual(rows[other_id]["state"], "INTERRUPTED")

    def test_window_end_explains_conflict_release_state_and_rate_limit(self):
        self.history.start(self.run_id, self.cfg)
        for phase, code in [("prepare", "CONFLICT"), ("availability", "NOT_RELEASED"), ("prepare", "RATE")]:
            self.history.record(self.run_id, {"event": "request", "phase": phase, "code": code})
        self.history.finish(self.run_id, "NO_AVAILABILITY", self.cfg.target_date)
        item = self.history.list_runs(0)["runs"][0]
        for reason in ("场地冲突 1 次", "未放号 1 次", "接口限流 1 次"):
            self.assertIn(reason, item["summary"])

    def test_existing_order_is_named_without_storing_order_identifiers(self):
        self.history.start(self.run_id, self.cfg)
        self.history.record(self.run_id, {"event": "result", "state": "SUCCESS", "existing": True,
                                           "order": {"site_id": 6, "start": "17:00", "end": "19:00",
                                                     "order_num": "do-not-store"}})
        self.history.finish(self.run_id, "SUCCESS", self.cfg.target_date)
        self.assertEqual(self.history.list_runs(0)["runs"][0]["summary"], "已有预约，未重复提交 · 6 号场 17:00–19:00")
        self.assertNotIn("do-not-store", json.dumps(self.history.details(self.run_id, 0)))

    def test_http_error_codes_observed_without_changing_booking_error_kind(self):
        for failure, status, data, code in [
            (TimeoutError(), 0, b"", "READ_TIMEOUT"),
            (http.client.RemoteDisconnected(), 0, b"", "DISCONNECTED"),
            (None, 503, b"busy", "HTTP_5XX"),
            (None, 403, b"<html>Forbidden</html>", "HTTP_403_NON_JSON"),
            (None, 200, b"broken response", "INVALID_JSON"),
        ]:
            transport = HttpTransport(session())
            transport.connection = Mock()
            reply = transport.connection.getresponse.return_value
            reply.status = status
            reply.read.return_value = data
            transport.connection.getresponse.side_effect = failure
            transport.observe = Mock()
            with self.assertRaises(ApiError) as caught:
                transport.request("creat_book_info")
            self.assertEqual((caught.exception.kind, caught.exception.code), ("UNCERTAIN", code))
            self.assertEqual(transport.observe.call_args.args[:3], ("creat_book_info", status, code))
