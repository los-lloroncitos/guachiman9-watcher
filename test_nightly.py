"""Pruebas de la revision nocturna con datos simulados (no tocan GitHub ni el modelo).
Correr: python3 -m unittest -v test_nightly
"""
import datetime as dt
import hashlib
import hmac
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

import nightly as n
import watcher as w

TZ = ZoneInfo("America/Argentina/Buenos_Aires")
NOW = dt.datetime(2026, 12, 15, 3, 0, tzinfo=TZ)


def iso(hours_ago):
    return (NOW - dt.timedelta(hours=hours_ago)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGH:
    def __init__(self):
        self.merged = [
            {"number": 248, "title": "feat(audio): SFX con distancia", "body": "Agrega paneo", "mergedAt": iso(5),
             "url": "u248", "additions": 100, "deletions": 3, "changedFiles": 2,
             "files": [{"path": "audio/spatial.go"}, {"path": "audio/spatial_test.go"}]},
            {"number": 200, "title": "viejo", "body": "", "mergedAt": iso(80), "url": "u200",
             "additions": 1, "deletions": 1, "changedFiles": 1, "files": [{"path": "x.go"}]},
        ]
        self.issues_all = [
            {"number": 246, "title": "feat(audio): buses Armas/Impactos/UI y sliders de volumen", "body": "Separar buses",
             "labels": [{"name": "enhancement"}], "createdAt": iso(6), "state": "OPEN", "url": "i246"},
            {"number": 245, "title": "feat(audio): SFX con distancia, tope de voces", "body": "viejo",
             "labels": [], "createdAt": iso(6), "state": "CLOSED", "url": "i245"},
            {"number": 100, "title": "antiguo", "body": "", "labels": [], "createdAt": iso(200), "state": "OPEN", "url": "i100"},
        ]
        self.open = [
            {"number": 246, "title": "feat(audio): buses Armas/Impactos/UI y sliders de volumen", "body": "Separar buses",
             "labels": [], "createdAt": iso(6), "state": "OPEN", "url": "i246"},
            {"number": 244, "title": "feat(audio): SFX con distancia, tope de voces y categorías de volumen",
             "body": "tope de voces", "labels": [], "createdAt": iso(6), "state": "OPEN", "url": "i244"},
            {"number": 201, "title": "feat(track): ampliar las arenas", "body": "limites visibles",
             "labels": [], "createdAt": iso(300), "state": "OPEN", "url": "i201"},
            {"number": 100, "title": "antiguo", "body": "", "labels": [], "createdAt": iso(200), "state": "OPEN", "url": "i100"},
        ]
        self.diffs = {248: "diff --git a/audio/spatial.go b/audio/spatial.go\n+func Pan() {}\n"}
        self.fail = False

    def json(self, args, timeout=90):
        if self.fail:
            raise RuntimeError("gh caido")
        if args[:2] == ["pr", "list"]:
            return self.merged
        if args[:2] == ["issue", "list"]:
            return self.open if args[args.index("--state") + 1] == "open" else self.issues_all
        if args[:2] == ["label", "list"]:
            return [{"name": "bug", "description": ""}, {"name": "audio", "description": "Sonido"},
                    {"name": "enhancement", "description": ""}, {"name": "ui", "description": ""}]
        raise AssertionError(args)

    def text(self, args, timeout=90):
        if args[:2] == ["pr", "diff"]:
            return self.diffs.get(int(args[2]), "")
        return ""


class Recorder(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Recorder.received.append((body, json.loads(body), dict(self.headers)))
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
        if LLMStub.mode == "down":
            self.send_response(500); self.end_headers(); return
        if LLMStub.mode == "reject_reasoning" and "reasoning_effort" in body:
            self.send_response(400); self.end_headers(); self.wfile.write(b'{"error":"x"}'); return
        system = body["messages"][0]["content"]
        if "riesgos" in system:
            content = '<think>mmm</think>{"riesgos": ["El paneo no se limita a [-1, 1]."]}'
        else:
            # sugiere un label inexistente y un duplicado que no era candidato: deben descartarse
            content = json.dumps({"labels": ["audio", "inventado", "enhancement"],
                                  "duplicados": [{"numero": 244, "motivo": "mismo pedido de tope de voces"},
                                                 {"numero": 999, "motivo": "alucinado"}]})
        out = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out)

    def log_message(self, *a):
        pass


def serve(handler):
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


class NightlyTest(unittest.TestCase):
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
        for k in ("WEBHOOK_URL", "WEBHOOK_SECRET", "WEBHOOK_SECRET_FILE", "LLM_ENABLED", "NIGHTLY_AT"):
            os.environ.pop(k, None)
        os.environ["DATA_DIR"] = self.tmp
        os.environ["LLM_BASE_URL"] = self.llm_url + "/engines/v1"
        os.environ["LLM_TIMEOUT"] = "5"
        os.environ["REPO"] = "los-lloroncitos/guachiman9"

    def cfg(self):
        return n.NightlyConfig()

    def md_path(self, date="2026-12-15"):
        return os.path.join(self.tmp, "nightly", f"{date}.md")

    # --- recoleccion y analisis
    def test_window_and_one_call_per_item(self):
        res = n.build_review(self.cfg(), 24, now=NOW)
        self.assertEqual([p["number"] for p in res["merged_prs"]], [248])
        self.assertEqual(sorted(i["number"] for i in res["new_issues"]), [245, 246])
        self.assertEqual(len(LLMStub.calls), 3)  # 1 PR + 2 issues
        self.assertEqual(res["counts"]["llm_calls"], 3)
        self.assertTrue(all(c.get("reasoning_effort") == "none" for c in LLMStub.calls))

    def test_pr_risks_and_issue_validation(self):
        res = n.build_review(self.cfg(), 24, now=NOW)
        self.assertEqual(res["merged_prs"][0]["risks"], ["El paneo no se limita a [-1, 1]."])
        issue = next(i for i in res["new_issues"] if i["number"] == 246)
        self.assertEqual(issue["analysis"]["labels"], ["audio"])  # inexistente y ya puesto: fuera
        self.assertEqual([d["number"] for d in issue["analysis"]["duplicates"]], [244])  # 999 no era candidato
        self.assertGreaterEqual(res["counts"]["possible_duplicates"], 1)
        self.assertEqual(res["counts"]["prs_with_risks"], 1)

    def test_lexical_prefilter(self):
        issue = {"number": 246, "title": "feat(audio): buses Armas/Impactos/UI y sliders de volumen", "body": ""}
        opens = [n._issue_from_gh(self.cfg(), i) for i in self.gh.open]
        cands = n.duplicate_candidates(issue, opens)
        nums = [c["number"] for c in cands]
        self.assertNotIn(246, nums)
        self.assertLessEqual(len(cands), 5)
        self.assertEqual(n.normalize_tokens("Canción, la"), {"cancion"})

    def test_since_hours(self):
        res = n.build_review(self.cfg(), 100, now=NOW)
        self.assertEqual([p["number"] for p in res["merged_prs"]], [200, 248])

    def test_truncate_diff_by_file(self):
        d = "diff --git a/a.go b/a.go\n" + "+x\n" * 10 + "diff --git a/b.go b/b.go\n" + "+y\n" * 100
        out = n.truncate_diff(d, 120)
        self.assertIn("a.go", out)
        self.assertIn("archivos omitidos: b.go", out)
        self.assertEqual(n.truncate_diff("corto", 100), "corto")

    # --- LLM caido / parametros
    def test_llm_down_raw_list(self):
        LLMStub.mode = "down"
        res = n.run_nightly(self.cfg(), dry_run=True, now=NOW)
        self.assertFalse(res["llm_used"])
        self.assertEqual(len(LLMStub.calls), 1)  # no insiste con cada item
        self.assertIn("lista sin análisis", res["markdown"])
        self.assertIn("#248", res["markdown"])
        self.assertIn("#246", res["markdown"])

    def test_llm_rejects_reasoning_then_retries(self):
        LLMStub.mode = "reject_reasoning"
        res = n.build_review(self.cfg(), 24, now=NOW)
        self.assertTrue(res["llm_used"])
        self.assertIn("reasoning_effort", LLMStub.calls[0])
        self.assertTrue(any("reasoning_effort" not in c for c in LLMStub.calls))

    # --- salida
    def test_writes_file_and_posts_signed(self):
        os.environ["WEBHOOK_URL"] = self.hook_url
        os.environ["WEBHOOK_SECRET"] = "s3cr3t"
        res = n.run_nightly(self.cfg(), now=NOW)
        self.assertTrue(res["posted"])
        self.assertTrue(os.path.exists(self.md_path()))
        self.assertEqual(len(Recorder.received), 1)
        raw, payload, headers = Recorder.received[0]
        self.assertEqual(len(payload["events"]), 1)
        ev = payload["events"][0]
        self.assertEqual(ev["type"], "nightly_summary")
        self.assertEqual(ev["repo"], "los-lloroncitos/guachiman9")
        self.assertEqual(ev["date"], "2026-12-15")
        self.assertIn("# Revisión nocturna", ev["summary_markdown"])
        self.assertEqual(ev["counts"]["merged_prs"], 1)
        sig = headers["X-Watcher-Signature"]
        t = sig.split(",")[0][2:]
        mac = hmac.new(b"s3cr3t", f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
        self.assertEqual(sig, f"t={t},v1={mac}")

    def test_secret_from_file(self):
        os.environ["WEBHOOK_URL"] = self.hook_url
        with open(os.path.join(self.tmp, ".webhook_secret"), "w") as f:
            f.write("fromfile\n")
        n.run_nightly(self.cfg(), now=NOW)
        self.assertIn("X-Watcher-Signature", Recorder.received[0][2])

    def test_dry_run_no_post(self):
        os.environ["WEBHOOK_URL"] = self.hook_url
        n.run_nightly(self.cfg(), dry_run=True, now=NOW)
        self.assertEqual(Recorder.received, [])
        self.assertTrue(os.path.exists(self.md_path()))

    def test_no_news_writes_but_no_post(self):
        os.environ["WEBHOOK_URL"] = self.hook_url
        self.gh.merged = []
        self.gh.issues_all = []
        res = n.run_nightly(self.cfg(), now=NOW)
        self.assertFalse(res["posted"])
        self.assertEqual(Recorder.received, [])
        self.assertTrue(os.path.exists(self.md_path()))
        self.assertEqual(LLMStub.calls, [])
        self.assertNotIn("lista sin análisis", res["markdown"])

    def test_cli_once_dry_run(self):
        os.environ["WEBHOOK_URL"] = self.hook_url
        self.assertEqual(n.main(["--once", "--dry-run", "--since-hours", "48"]), 0)
        self.assertEqual(Recorder.received, [])
        self.assertTrue(os.listdir(os.path.join(self.tmp, "nightly")))

    # --- planificador
    def test_is_due(self):
        cfg = self.cfg()
        at = lambda h, m: dt.datetime(2026, 12, 15, h, m, tzinfo=TZ)
        self.assertFalse(n.is_due(cfg, at(2, 59), ""))
        self.assertTrue(n.is_due(cfg, at(3, 0), ""))
        self.assertTrue(n.is_due(cfg, at(7, 30), "2026-12-14"))  # corrida perdida: se recupera
        self.assertFalse(n.is_due(cfg, at(7, 30), "2026-12-15"))

    def test_scheduler_runs_once_per_day_and_persists(self):
        os.environ["WEBHOOK_URL"] = self.hook_url
        runs = []
        orig = n.run_nightly
        n.run_nightly = lambda cfg, **kw: runs.append(kw["now"]) or {"posted": True, "merged_prs": [], "new_issues": []}
        try:
            times = iter([dt.datetime(2026, 12, 15, 2, 0, tzinfo=TZ),
                          dt.datetime(2026, 12, 15, 3, 0, tzinfo=TZ),
                          dt.datetime(2026, 12, 15, 3, 1, tzinfo=TZ)])
            n.scheduler_loop(self.cfg(), False, 24, sleep=lambda s: None, clock=lambda: next(times), max_ticks=3)
            self.assertEqual(len(runs), 1)
            self.assertEqual(n.read_last_run(self.cfg()), "2026-12-15")
            # reinicio del contenedor: no repite
            n.scheduler_loop(self.cfg(), False, 24, sleep=lambda s: None,
                             clock=lambda: dt.datetime(2026, 12, 15, 4, 0, tzinfo=TZ), max_ticks=2)
            self.assertEqual(len(runs), 1)
        finally:
            n.run_nightly = orig

    def test_scheduler_retries_after_error(self):
        self.gh.fail = True
        sleeps = []
        n.scheduler_loop(self.cfg(), True, 24, sleep=sleeps.append,
                         clock=lambda: dt.datetime(2026, 12, 15, 3, 5, tzinfo=TZ), max_ticks=1)
        self.assertEqual(sleeps, [n.RETRY_AFTER_ERROR_MINUTES * 60])
        self.assertEqual(n.read_last_run(self.cfg()), "")


if __name__ == "__main__":
    unittest.main()

