import hashlib
import hmac
import re
import time
"""Pruebas con datos simulados (no tocan GitHub). Correr: python3 -m unittest -v test_watcher"""
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import watcher as w


def pr(number, **kw):
    base = {
        "number": number, "title": f"PR {number}", "url": f"https://github.com/x/y/pull/{number}",
        "state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE", "reviewDecision": "",
        "statusCheckRollup": [{"__typename": "CheckRun", "name": "build-test", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        "latestReviews": [], "comments": [], "reviews": [], "updatedAt": "2026-12-14T10:00:00Z",
        "mergedAt": None, "closedAt": None, "headRefOid": "abc",
    }
    base.update(kw)
    return base


class FakeGH:
    def __init__(self):
        self.prs = {}
        self.inline = {}

    def json(self, args, timeout=90):
        if args[:2] == ["pr", "list"]:
            state = args[args.index("--state") + 1]
            want = {"open": "OPEN", "merged": "MERGED"}[state]
            return [p for p in self.prs.values() if p["state"] == want]
        if args[:2] == ["pr", "view"]:
            return self.prs.get(args[2])
        if args[0] == "api" and "/comments" in args[1]:
            n = int(args[1].split("/pulls/")[1].split("/")[0])
            return self.inline.get(n, [])
        if args[:2] == ["run", "view"]:
            return {"jobs": [{"name": "build-test", "conclusion": "failure", "steps": [{"name": "go test", "conclusion": "failure"}]}]}
        raise AssertionError(args)

    def text(self, args, timeout=90):
        if args[:2] == ["run", "view"] and "--log-failed" in args:
            return "build-test\tgo test\t--- FAIL: TestFoo (0.00s)\nbuild-test\tgo test\t    foo_test.go:12: expected 3 got 4\n"
        return ""


class Recorder(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Recorder.received.append((json.loads(body), dict(self.headers)))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


class LLMStub(BaseHTTPRequestHandler):
    mode = "ok"
    calls = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        LLMStub.calls.append(body)
        if LLMStub.mode == "reject_reasoning" and "reasoning_effort" in body:
            self.send_response(400); self.end_headers(); self.wfile.write(b'{"error":"unknown param"}'); return
        content = '<think>hmm</think>{"resumen": "TestFoo falla: esperaba 3 y obtuvo 4.", "clasificacion": "bloqueante"}'
        out = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out)

    def log_message(self, *a):
        pass


def serve(handler):
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


class WatcherTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hook, cls.hook_url = serve(Recorder)
        cls.llm, cls.llm_url = serve(LLMStub)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.gh = FakeGH()
        w.gh_json = self.gh.json
        w.gh_text = self.gh.text
        Recorder.received.clear(); LLMStub.calls.clear(); LLMStub.mode = "ok"
        for k in ("WEBHOOK_URL", "WEBHOOK_SECRET", "WEBHOOK_SECRET_FILE", "NOTIFY_BASELINE"):
            os.environ.pop(k, None)
        os.environ["DATA_DIR"] = self.tmp
        os.environ["LLM_BASE_URL"] = self.llm_url + "/engines/v1"
        os.environ["LLM_TIMEOUT"] = "5"

    def cfg(self):
        return w.Config()

    def events(self):
        p = os.path.join(self.tmp, "events.jsonl")
        if not os.path.exists(p):
            return []
        return [json.loads(l) for l in open(p, encoding="utf-8")]

    def test_baseline_then_no_change(self):
        self.gh.prs[1] = pr(1)
        self.assertEqual(w.run_cycle(self.cfg()), [])
        self.assertEqual(w.run_cycle(self.cfg()), [])
        self.assertEqual(self.events(), [])

    def test_ci_red_is_actionable_and_webhook(self):
        self.gh.prs[1] = pr(1)
        w.run_cycle(self.cfg())
        os.environ["WEBHOOK_URL"] = self.hook_url
        os.environ["WEBHOOK_SECRET"] = "s3cr3t"
        self.gh.prs[1] = pr(1, updatedAt="2026-12-14T11:00:00Z", statusCheckRollup=[
            {"__typename": "CheckRun", "name": "build-test", "status": "COMPLETED", "conclusion": "FAILURE",
             "detailsUrl": "https://github.com/x/y/actions/runs/123/job/9"}])
        evs = w.run_cycle(self.cfg())
        self.assertEqual([e["type"] for e in evs], ["ci_red"])
        self.assertTrue(evs[0]["llm"])
        self.assertEqual(evs[0]["classification"], "bloqueante")
        self.assertIn("TestFoo", evs[0]["summary"])
        self.assertIn("reasoning_effort", LLMStub.calls[0])
        self.assertEqual(LLMStub.calls[0]["reasoning_effort"], "none")
        self.assertEqual(len(Recorder.received), 1)
        body, headers = Recorder.received[0]
        self.assertEqual(body["events"][0]["type"], "ci_red")
        hdr = headers["X-Watcher-Signature"]
        m = re.fullmatch(r"t=(\d+),v1=([0-9a-f]{64})", hdr)
        self.assertIsNotNone(m, hdr)
        raw = json.dumps(body, ensure_ascii=False).encode()
        expected = hmac.new(b"s3cr3t", f"{m.group(1)}.".encode() + raw, hashlib.sha256).hexdigest()
        self.assertEqual(m.group(2), expected)
        self.assertLess(abs(int(m.group(1)) - time.time()), 60)
        # sigue rojo: no repite
        self.gh.prs[1]["updatedAt"] = "2026-12-14T11:30:00Z"
        self.assertEqual(w.run_cycle(self.cfg()), [])

    def test_ci_green_without_review_is_ready(self):
        red = [{"__typename": "CheckRun", "name": "build-test", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.gh.prs[1] = pr(1, statusCheckRollup=red)
        w.run_cycle(self.cfg())
        os.environ["WEBHOOK_URL"] = self.hook_url
        self.gh.prs[1] = pr(1, updatedAt="2026-12-14T12:00:00Z")
        evs = w.run_cycle(self.cfg())
        self.assertEqual([e["type"] for e in evs], ["ci_green", "ready_to_merge"])
        self.assertFalse(evs[0]["actionable"])
        self.assertTrue(evs[1]["actionable"])
        self.assertEqual([e["type"] for e in Recorder.received[0][0]["events"]], ["ready_to_merge"])

    def test_llm_rejects_reasoning_param_then_retries(self):
        LLMStub.mode = "reject_reasoning"
        self.gh.prs[1] = pr(1)
        w.run_cycle(self.cfg())
        self.gh.prs[1] = pr(1, updatedAt="x", statusCheckRollup=[
            {"__typename": "CheckRun", "name": "build-test", "status": "COMPLETED", "conclusion": "FAILURE"}])
        evs = w.run_cycle(self.cfg(), dry_run=True)
        self.assertTrue(evs[0]["llm"])
        self.assertGreaterEqual(len(LLMStub.calls), 2)

    def test_llm_down_falls_back_to_raw(self):
        os.environ["LLM_BASE_URL"] = "http://127.0.0.1:9/engines/v1"
        self.gh.prs[1] = pr(1)
        w.run_cycle(self.cfg())
        self.gh.prs[1] = pr(1, updatedAt="x", statusCheckRollup=[
            {"__typename": "CheckRun", "name": "build-test", "status": "COMPLETED", "conclusion": "FAILURE",
             "detailsUrl": "https://github.com/x/y/actions/runs/123/job/9"}])
        evs = w.run_cycle(self.cfg())
        self.assertFalse(evs[0]["llm"])
        self.assertIn("TestFoo", evs[0]["summary"])
        self.assertTrue(evs[0]["actionable"])

    def test_changes_conflict_ready_merged(self):
        self.gh.prs[1] = pr(1)
        w.run_cycle(self.cfg())
        os.environ["WEBHOOK_URL"] = self.hook_url
        # cambios pedidos + comentario
        self.gh.prs[1] = pr(1, updatedAt="a", reviewDecision="CHANGES_REQUESTED",
                            reviews=[{"id": "R1", "author": {"login": "samuel"}, "state": "CHANGES_REQUESTED",
                                      "submittedAt": "t", "body": "Falta test del spawn"}])
        evs = w.run_cycle(self.cfg())
        self.assertIn("changes_requested", [e["type"] for e in evs])
        # conflicto
        self.gh.prs[1] = dict(self.gh.prs[1], mergeable="CONFLICTING")  # sin cambiar updatedAt
        evs = w.run_cycle(self.cfg())
        self.assertEqual([e["type"] for e in evs], ["conflict"])
        # aprobado y listo
        self.gh.prs[1] = pr(1, updatedAt="b", reviewDecision="APPROVED")
        evs = w.run_cycle(self.cfg())
        self.assertEqual([e["type"] for e in evs], ["ready_to_merge"])
        # mergeado
        self.gh.prs[1] = pr(1, updatedAt="c", state="MERGED", reviewDecision="APPROVED")
        evs = w.run_cycle(self.cfg())
        self.assertEqual([e["type"] for e in evs], ["merged"])
        self.assertFalse(evs[0]["actionable"])
        sent = [e["type"] for body, _ in Recorder.received for e in body["events"]]
        self.assertEqual(sent, ["changes_requested", "conflict", "ready_to_merge"])

    def test_review_comment_classification(self):
        self.gh.prs[1] = pr(1)
        w.run_cycle(self.cfg())
        os.environ["WEBHOOK_URL"] = self.hook_url
        self.gh.inline[1] = [{"id": 55, "user": {"login": "copilot"}, "created_at": "t", "path": "a.go", "body": "nil pointer aqui"}]
        self.gh.prs[1] = pr(1, updatedAt="z")
        evs = w.run_cycle(self.cfg())
        self.assertEqual([e["type"] for e in evs], ["review_comments"])
        # el stub LLM clasifica bloqueante -> se vuelve accionable
        self.assertTrue(evs[0]["actionable"])
        self.assertEqual(len(Recorder.received), 1)

    def test_dry_run_without_webhook(self):
        self.gh.prs[1] = pr(1)
        w.run_cycle(self.cfg())
        self.gh.prs[1] = pr(1, mergeable="CONFLICTING", updatedAt="q")
        evs = w.run_cycle(self.cfg())
        self.assertEqual(evs[0]["type"], "conflict")
        self.assertEqual(Recorder.received, [])

    def test_active_hours(self):
        import datetime as dt
        from zoneinfo import ZoneInfo
        cfg = self.cfg()
        tz = ZoneInfo("America/Argentina/Buenos_Aires")
        self.assertTrue(w.in_active_hours(cfg, dt.datetime(2026, 12, 14, 9, 0, tzinfo=tz)))
        self.assertTrue(w.in_active_hours(cfg, dt.datetime(2026, 12, 14, 23, 59, tzinfo=tz)))
        self.assertFalse(w.in_active_hours(cfg, dt.datetime(2026, 12, 14, 3, 0, tzinfo=tz)))
        self.assertFalse(w.in_active_hours(cfg, dt.datetime(2026, 12, 14, 8, 59, tzinfo=tz)))

    def test_secret_from_file(self):
        path = os.path.join(self.tmp, ".webhook_secret")
        with open(path, "w") as f:
            f.write("filesecret\n")
        os.environ["WEBHOOK_SECRET_FILE"] = path
        self.assertEqual(w.load_webhook_secret(self.cfg()), "filesecret")
        os.environ["WEBHOOK_SECRET"] = "envsecret"
        self.assertEqual(w.load_webhook_secret(self.cfg()), "envsecret")
        os.environ["WEBHOOK_SECRET_FILE"] = os.path.join(self.tmp, "nope")
        os.environ.pop("WEBHOOK_SECRET")
        self.assertEqual(w.load_webhook_secret(self.cfg()), "")

    def test_sign_body_known_vector(self):
        sig = w.sign_body("k", b"{}", ts=1700000000)
        exp = hmac.new(b"k", b"1700000000.{}", hashlib.sha256).hexdigest()
        self.assertEqual(sig, f"t=1700000000,v1={exp}")

    def test_parse_llm_json(self):
        self.assertEqual(w.parse_llm_json('<think>x</think>{"resumen":"a","clasificacion":"Menor"}'), ("a", "menor"))
        self.assertEqual(w.parse_llm_json("texto suelto"), ("texto suelto", ""))


if __name__ == "__main__":
    unittest.main()
