"""Tests del agente de issues. Sin red: simulamos gh, git, go y aider."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent  # noqa: E402


def cp(args, rc=0, out="", err=""):
    return subprocess.CompletedProcess(args, rc, out, err)


class FakeWorld:
    """Reemplaza agent.run: responde como gh/git/go/aider segun el comando."""

    def __init__(self):
        self.calls = []
        self.issues = []
        self.open_prs = []
        self.test_results = [0]      # codigos de salida sucesivos de go test
        self.vet_results = [0]       # codigos de salida sucesivos de go vet
        self.vet_err = "cmd/client/screens/radio_banner.go:74:6: easeOutCubic redeclared"
        self.aider_changes = True
        self.aider_fix_changes = True
        self.aider_calls = 0
        self.dirty = None            # None => usa (aider_changes and not committed)
        self.porcelain_override = None
        self.merge_base_ok = True
        self.merge_ok = True
        self.branch = ""
        self.committed = False
        self.remote_branch = False
        self.local_branch = False
        self.ci_runs = []
        self.pr_state = "OPEN"

    def __call__(self, cmd, cwd=None, timeout=600, extra_env=None):
        self.calls.append(list(cmd))
        prog = cmd[0]
        if prog == "gh":
            return self.gh(cmd)
        if prog == "git":
            return self.git(cmd)
        if prog == "aider":
            self.aider_calls += 1
            if self.aider_calls == 1:
                self.dirty = bool(self.aider_changes)
            else:
                self.dirty = bool(self.aider_fix_changes)
            return cp(cmd, 0, "Implemente el cambio.\nTokens: 1k")
        if prog == "go":
            if cmd[1] == "vet":
                rc = self.vet_results.pop(0) if len(self.vet_results) > 1 else self.vet_results[0]
                return cp(cmd, rc, "" if rc == 0 else self.vet_err)
            if cmd[1] == "test":
                rc = self.test_results.pop(0) if len(self.test_results) > 1 else self.test_results[0]
                return cp(cmd, rc, "" if rc == 0 else "--- FAIL: TestX\n    x_test.go:3: esperaba 1")
            return cp(cmd, 0, "")
        return cp(cmd, 0, "")

    def gh(self, cmd):
        a = cmd[1:]
        if a[:2] == ["issue", "list"]:
            return cp(cmd, 0, json.dumps(self.issues))
        if a[:2] == ["issue", "view"]:
            n = int(a[2])
            it = next(i for i in self.issues if i["number"] == n)
            return cp(cmd, 0, json.dumps({**it, "body": "Hacer algo", "comments": []}))
        if a[:2] == ["pr", "list"]:
            return cp(cmd, 0, json.dumps(self.open_prs))
        if a[:2] == ["label", "list"]:
            return cp(cmd, 0, "[]")
        if a[:2] == ["pr", "create"]:
            return cp(cmd, 0, "https://github.com/los-lloroncitos/guachiman9/pull/300\n")
        if a[:2] == ["pr", "view"]:
            return cp(cmd, 0, json.dumps({"state": self.pr_state, "headRefOid": "abc123"}))
        if a[0] == "api" and "/actions/runs" in a[1]:
            return cp(cmd, 0, json.dumps({"workflow_runs": self.ci_runs}))
        if a[:2] == ["run", "view"]:
            return cp(cmd, 0, "--- FAIL: TestY\nError: boom")
        return cp(cmd, 0, "")

    def git(self, cmd):
        a = cmd[1:]
        if "clone" in a:  # el clone real lleva '-c credential.helper=...' antes de 'clone'
            os.makedirs(os.path.join(a[-1], ".git"), exist_ok=True)
            return cp(cmd)
        if a[:2] == ["checkout", "-B"] or (len(a) > 2 and a[0] == "checkout" and "-B" in a):
            self.branch = a[a.index("-B") + 1]
            return cp(cmd)
        if a[0] == "checkout" and len(a) == 2 and not a[1].startswith("--"):
            self.branch = a[1]
            return cp(cmd)
        if a[:2] == ["diff", "--name-only"] and self.committed and self.aider_changes:
            # r13.4: como git real, el diff de la rama lista lo que Aider cambio y ya se commiteo.
            return cp(cmd, 0, "pkg/x.go\n")
        if a[0] == "show-ref":
            return cp(cmd, 0 if self.local_branch else 1)
        if a[:2] == ["ls-remote", "--exit-code"]:
            return cp(cmd, 0 if self.remote_branch else 2)
        if a[:2] == ["rev-parse", "--abbrev-ref"]:
            return cp(cmd, 0, self.branch + "\n")
        if a[0] == "rev-parse":
            return cp(cmd, 0, "deadbeef\n")
        if a[:2] == ["status", "--porcelain"]:
            if self.porcelain_override is not None:
                return cp(cmd, 0, self.porcelain_override)
            is_dirty = (self.aider_changes and not self.committed) if self.dirty is None else self.dirty
            return cp(cmd, 0, " M pkg/x.go\n" if is_dirty else "")
        if a[:2] == ["rev-list", "--count"]:
            return cp(cmd, 0, "1\n" if self.committed else "0\n")
        if a[:3] == ["diff", "--cached", "--quiet"]:
            is_dirty = (self.aider_changes and not self.committed) if self.dirty is None else self.dirty
            return cp(cmd, 1 if is_dirty else 0)
        if a[0] == "commit":
            self.committed = True
            self.dirty = False
            return cp(cmd)
        if a[:2] == ["merge-base", "--is-ancestor"]:
            return cp(cmd, 0 if self.merge_base_ok else 1)
        if a[0] == "merge" and "--abort" not in a:
            return cp(cmd, 0 if self.merge_ok else 1, "", "" if self.merge_ok else "CONFLICT")
        return cp(cmd)

    def gh_calls(self, *prefix):
        return [c for c in self.calls if c[0] == "gh" and c[1:1 + len(prefix)] == list(prefix)]

    def git_calls(self, name):
        return [c for c in self.calls if c[0] == "git" and len(c) > 1 and c[1] == name]


def issue(n, labels, created="2026-12-01T00:00:00Z", title=None):
    return {"number": n, "title": title or f"feat(audio): cosa {n}", "createdAt": created,
            "labels": [{"name": l} for l in labels]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.envp = mock.patch.dict(os.environ, {
            "DATA_DIR": self.tmp.name, "AGENT_MODEL": "openai/test-model",
            "OPENAI_API_KEY": "clave-secreta-de-prueba", "AGENT_SMOKE": "false",
            # r13: la etapa final espera el CI real; los tests viejos la apagan y los nuevos la prueban aparte.
            "AGENT_TERMINAR_PR": "false",
        })
        self.envp.start()
        self.cfg = agent.Config()
        self.world = FakeWorld()
        self.runp = mock.patch.object(agent.config, "run", self.world)
        self.runp.start()

    def tearDown(self):
        self.runp.stop()
        self.envp.stop()
        self.tmp.cleanup()


class TestHelpers(Base):
    def test_api_base_con_y_sin_v1(self):
        self.assertEqual(agent.normalize_api_base("https://llm.4geeks.ai"), "https://llm.4geeks.ai/v1")
        self.assertEqual(agent.normalize_api_base("https://llm.4geeks.ai/"), "https://llm.4geeks.ai/v1")
        self.assertEqual(agent.normalize_api_base("https://llm.4geeks.ai/v1"), "https://llm.4geeks.ai/v1")
        self.assertEqual(agent.models_url("https://llm.4geeks.ai/v1/"), "https://llm.4geeks.ai/v1/models")

    def test_slug_y_rama(self):
        self.assertEqual(agent.branch_name(246, "feat(audio): buses Armas/Impactos y sliders"),
                         "agente/246-buses-armas-impactos-y-sliders")
        self.assertEqual(agent.branch_name(7, "¡Acción rápida!"), "agente/7-accion-rapida")

    def test_seguridad_solo_ramas_agente(self):
        for bad in ("main", "master", "roger/1-x", "agente/../main"):
            with self.assertRaises(agent.SafetyError):
                agent.assert_agent_branch(bad)
        agent.assert_agent_branch("agente/1-x")

    def test_push_nunca_force_ni_main(self):
        with self.assertRaises(agent.SafetyError):
            agent.push_rama(self.cfg, "main", dry_run=False)
        agent.push_rama(self.cfg, "agente/5-x", dry_run=False)
        pushes = self.world.git_calls("push")
        self.assertEqual(len(pushes), 1)
        self.assertNotIn("--force", pushes[0])
        self.assertNotIn("-f", pushes[0])
        self.assertEqual(pushes[0][-1], "refs/heads/agente/5-x:refs/heads/agente/5-x")

    def test_redact_oculta_secretos(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "github_pat_ABCDEFGHIJKLMNOPQRSTUVWXYZ123"}):
            out = agent.redact("tok github_pat_ABCDEFGHIJKLMNOPQRSTUVWXYZ123 key clave-secreta-de-prueba sk-abcdefghijklmnop1234")
        self.assertNotIn("github_pat_", out)
        self.assertNotIn("clave-secreta", out)
        self.assertNotIn("sk-abcdef", out)

    def test_pr_title(self):
        self.assertEqual(agent.pr_title(issue(246, ["audio"], title="feat(audio): buses")), "feat(audio): buses (#246)")
        self.assertEqual(agent.pr_title(issue(9, ["bug", "ui"], title="El HUD parpadea")), "fix(ui): El HUD parpadea (#9)")
        self.assertEqual(agent.pr_title(issue(9, [], title="Algo (#9)")), "feat: Algo (#9)")

    def test_horario_activo(self):
        import datetime as dt
        tz = self.cfg.tz
        self.assertTrue(agent.in_active_hours(self.cfg, dt.datetime(2026, 12, 15, 10, tzinfo=tz)))
        self.assertFalse(agent.in_active_hours(self.cfg, dt.datetime(2026, 12, 15, 3, tzinfo=tz)))


class TestBuscarIssue(Base):
    def test_filtra_por_labels_y_prs(self):
        self.world.issues = [
            issue(1, []),
            issue(2, ["agente", "agente:en-curso"]),
            issue(3, ["agente", "agente:pr-abierto"]),
            issue(4, ["agente", "agente:fallo"]),
            issue(5, ["agente"], created="2026-12-03T00:00:00Z"),
            issue(6, ["agente"], created="2026-12-02T00:00:00Z"),
            issue(7, ["agente"], created="2026-12-01T00:00:00Z"),
        ]
        self.world.open_prs = [{"number": 50, "headRefName": "agente/7-cosa"},
                               {"number": 51, "headRefName": "roger/6-cosa"}]
        chosen = agent.buscar_issue(self.cfg)
        self.assertEqual(chosen["number"], 6)  # el mas viejo elegible

    def test_sin_candidatos(self):
        self.world.issues = [issue(1, ["bug"])]
        self.assertIsNone(agent.buscar_issue(self.cfg))

    def test_issue_puntual_sin_label(self):
        self.world.issues = [issue(1, ["bug"]), issue(2, ["agente", "agente:fallo"])]
        self.assertEqual(agent.buscar_issue(self.cfg, only=1)["number"], 1)
        self.assertEqual(agent.buscar_issue(self.cfg, only=2)["number"], 2)


class TestCiclo(Base):
    def test_flujo_feliz_abre_pr(self):
        self.world.issues = [issue(246, ["agente"], title="feat(audio): buses")]
        agent.run_cycle(self.cfg)
        creates = self.world.gh_calls("pr", "create")
        self.assertEqual(len(creates), 1)
        self.assertIn("feat(audio): buses (#246)", creates[0])
        self.assertEqual(creates[0][creates[0].index("--head") + 1], "agente/246-buses")
        body = creates[0][creates[0].index("--body") + 1]
        self.assertIn("Closes #246", body)
        self.assertIn("agente local", body)
        edits = [" ".join(c) for c in self.world.gh_calls("issue", "edit")]
        self.assertTrue(any("--add-label agente:en-curso" in e for e in edits))
        self.assertTrue(any("--add-label agente:pr-abierto" in e for e in edits))
        state = agent.load_state(self.cfg)
        self.assertEqual(state["watching"][0]["pr"], 300)
        self.assertEqual(agent.issues_today(self.cfg, state), 1)
        # commits con identidad del agente y sin push a main
        for p in self.world.git_calls("push"):
            self.assertNotIn("main", p[-1])

    def test_dry_run_no_toca_github(self):
        self.world.issues = [issue(246, ["agente"])]
        agent.run_cycle(self.cfg, dry_run=True)
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        self.assertEqual(self.world.gh_calls("issue", "edit"), [])
        self.assertEqual(self.world.git_calls("push"), [])
        self.assertFalse(os.path.exists(self.cfg.state_path) and agent.load_state(self.cfg).get("days"))

    def test_tests_fallan_y_aider_corrige(self):
        self.world.issues = [issue(10, ["agente"])]
        # Dos fallos seguidos descartan test flaky y disparan el intento de arreglo de Aider.
        self.world.test_results = [1, 1, 0]
        agent.run_cycle(self.cfg)
        aider = [c for c in self.world.calls if c[0] == "aider"]
        self.assertEqual(len(aider), 2)  # implementacion + 1 fix
        self.assertEqual(len(self.world.gh_calls("pr", "create")), 1)

    def test_falla_definitiva_no_pushea_ni_abre_pr(self):
        # r13.4: si los tests siguen fallando despues de los arreglos, no se sube codigo roto.
        self.world.issues = [issue(10, ["agente"])]
        self.world.test_results = [1]
        agent.run_cycle(self.cfg)
        aider = [c for c in self.world.calls if c[0] == "aider"]
        self.assertEqual(len(aider), 3)  # implementacion + 2 fixes
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        self.assertEqual(self.world.git_calls("push"), [])
        agregados = [" ".join(c) for c in self.world.gh_calls("issue", "edit")]
        self.assertTrue(any("agente:fallo" in e for e in agregados))
        # Por regla del equipo (AGENT_COMMENTS=false por defecto), no comenta en GitHub.
        self.assertEqual(self.world.gh_calls("issue", "comment"), [])
        edits = [" ".join(c) for c in self.world.gh_calls("issue", "edit")]
        self.assertTrue(any("--add-label agente:fallo" in e for e in edits))
        self.assertTrue(any("--remove-label agente:en-curso" in e for e in edits))

    def test_aider_no_cambia_nada(self):
        self.world.issues = [issue(10, ["agente"])]
        self.world.aider_changes = False
        self.world.aider_fix_changes = False  # r13.2: tampoco el reintento con bloques de edicion cambia nada
        agent.run_cycle(self.cfg)
        self.assertEqual(self.world.aider_calls, 2)  # implementacion + un reintento
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        self.assertEqual(self.world.gh_calls("issue", "comment"), [])
        edits = [" ".join(c) for c in self.world.gh_calls("issue", "edit")]
        self.assertTrue(any("--add-label agente:fallo" in e for e in edits))

    def test_limite_diario(self):
        self.world.issues = [issue(10, ["agente"])]
        state = {"days": {agent.now_local(self.cfg).strftime("%Y-%m-%d"): 3}, "watching": []}
        agent.save_state(self.cfg, state)
        agent.run_cycle(self.cfg)
        self.assertEqual([c for c in self.world.calls if c[0] == "aider"], [])

    def test_recupera_issue_interrumpido(self):
        agent.save_state(self.cfg, {"days": {}, "watching": [], "current": {"issue": 42}})
        agent.run_cycle(self.cfg)
        edits = [" ".join(c) for c in self.world.gh_calls("issue", "edit")]
        self.assertTrue(any("42" in e and "agente:fallo" in e for e in edits))
        self.assertIsNone(agent.load_state(self.cfg)["current"])


class TestCI(Base):
    def runs(self, *concls, status="completed"):
        return [{"id": i, "workflow_id": i, "name": f"wf{i}", "status": status,
                 "conclusion": c, "created_at": "2026", "run_attempt": 1} for i, c in enumerate(concls)]

    def test_ci_state(self):
        self.world.ci_runs = self.runs("success", "success")
        self.assertEqual(agent.ci_state(self.cfg, "abc")[0], "success")
        self.world.ci_runs = self.runs("success", "failure")
        self.assertEqual(agent.ci_state(self.cfg, "abc")[0], "failure")
        self.world.ci_runs = self.runs("success", None, status="in_progress")
        self.assertEqual(agent.ci_state(self.cfg, "abc")[0], "pending")
        self.world.ci_runs = []
        self.assertEqual(agent.ci_state(self.cfg, "abc")[0], "none")

    def test_ci_verde_deja_de_vigilar(self):
        os.makedirs(self.cfg.repo_dir, exist_ok=True)
        state = {"watching": [{"issue": 1, "pr": 300, "branch": "agente/1-x", "sha": "a", "ci_attempts": 0}]}
        self.world.ci_runs = self.runs("success")
        agent.vigilar_ci(self.cfg, state, dry_run=False)
        self.assertEqual(state["watching"], [])

    def test_ci_rojo_pide_arreglo(self):
        os.makedirs(os.path.join(self.cfg.repo_dir, ".git"), exist_ok=True)
        self.world.branch = "agente/1-x"
        state = {"watching": [{"issue": 1, "pr": 300, "branch": "agente/1-x", "sha": "a", "ci_attempts": 0}]}
        self.world.ci_runs = self.runs("failure")
        agent.vigilar_ci(self.cfg, state, dry_run=False)
        self.assertEqual(len([c for c in self.world.calls if c[0] == "aider"]), 1)
        self.assertEqual(state["watching"][0]["ci_attempts"], 1)
        self.assertEqual(len(self.world.git_calls("push")), 1)

    def test_ci_rojo_agota_intentos(self):
        state = {"watching": [{"issue": 1, "pr": 300, "branch": "agente/1-x", "sha": "a", "ci_attempts": 2}]}
        self.world.ci_runs = self.runs("failure")
        agent.vigilar_ci(self.cfg, state, dry_run=False)
        self.assertEqual([c for c in self.world.calls if c[0] == "aider"], [])
        self.assertEqual(state["watching"], [])

    def test_pr_cerrado_deja_de_vigilar(self):
        self.world.pr_state = "MERGED"
        state = {"watching": [{"issue": 1, "pr": 300, "branch": "agente/1-x", "sha": "a", "ci_attempts": 0}]}
        agent.vigilar_ci(self.cfg, state, dry_run=False)
        self.assertEqual(state["watching"], [])


class TestAiderCmd(Base):
    def test_flags_y_sin_clave_en_argumentos(self):
        cmd = agent.aider_cmd(self.cfg, "/tmp/m.md")
        for flag in ("--yes-always", "--no-auto-commits", "--message-file", "--openai-api-base"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--openai-api-base") + 1], "https://llm.4geeks.ai/v1")
        self.assertNotIn("clave-secreta-de-prueba", " ".join(cmd))


class TestCheckpoints(Base):
    def leer(self, n, dry=False):
        return agent.load_checkpoint(self.cfg, n, dry)

    def test_guardar_y_cargar_checkpoint_atomico(self):
        cp = agent.new_checkpoint(self.cfg, {"number": 203, "title": "algo"})
        agent.mark_stage(self.cfg, cp, "claimed")
        agent.mark_stage(self.cfg, cp, "branch_ready", branch="agente/203-algo")
        loaded = self.leer(203)
        self.assertEqual(loaded["issue"], 203)
        self.assertEqual(loaded["branch"], "agente/203-algo")
        self.assertIn("claimed", loaded["stages"])
        self.assertIn("branch_ready", loaded["stages"])
        self.assertEqual(agent.ultima_etapa(loaded), "branch_ready")
        # no quedan temporales de la escritura atomica
        self.assertEqual([f for f in os.listdir(agent.checkpoints_dir(self.cfg)) if f.endswith(".tmp")], [])
        # dry-run usa otro archivo
        self.assertIsNone(self.leer(203, dry=True))

    def test_checkpoint_corrupto_no_rompe(self):
        os.makedirs(agent.checkpoints_dir(self.cfg), exist_ok=True)
        with open(agent.checkpoint_path(self.cfg, 5), "w") as f:
            f.write("{roto")
        self.assertIsNone(agent.load_checkpoint(self.cfg, 5))

    def test_flujo_feliz_guarda_todas_las_etapas(self):
        self.world.issues = [issue(246, ["agente"])]
        agent.run_cycle(self.cfg)
        cp = self.leer(246)
        for s in ("claimed", "cloned", "branch_ready", "aider_done", "committed", "tests_run",
                  "pushed", "pr_opened", "done"):
            self.assertIn(s, cp["stages"])
        self.assertEqual(cp["status"], "done")
        self.assertEqual(cp["pr"]["number"], 300)
        self.assertEqual(cp["attempts"], 1)

    def test_wip_no_se_sube_antes_de_verificar(self):
        # r13.4: el WIP queda local; el primer push va despues de go test.
        self.world.issues = [issue(246, ["agente"])]
        agent.run_cycle(self.cfg)
        primer_push = next(i for i, c in enumerate(self.world.calls) if c[:2] == ["git", "push"])
        primer_test = next(i for i, c in enumerate(self.world.calls) if c[:2] == ["go", "test"])
        self.assertLess(primer_test, primer_push)


class TestResume(Base):
    def checkpoint(self, n, stages, **extra):
        cp = agent.new_checkpoint(self.cfg, {"number": n, "title": f"feat(audio): cosa {n}"})
        cp["branch"] = f"agente/{n}-cosa-{n}"
        cp["attempts"] = 1
        for s in stages:
            cp["stages"][s] = "2026-12-15T10:00:00-03:00"
        cp.update(extra)
        agent.save_checkpoint(self.cfg, cp)
        return cp

    def test_retoma_sin_volver_a_llamar_a_aider(self):
        self.world.issues = [issue(10, ["agente", "agente:en-curso"])]
        self.checkpoint(10, ["claimed", "cloned", "branch_ready", "aider_done", "committed"])
        self.world.local_branch = True
        self.world.committed = True
        agent.run_cycle(self.cfg)
        self.assertEqual([c for c in self.world.calls if c[0] == "aider"], [])
        self.assertEqual(len(self.world.gh_calls("pr", "create")), 1)
        # no descarta la rama local
        self.assertFalse(any(c[:3] == ["git", "reset", "--hard"] for c in self.world.calls))
        cp = agent.load_checkpoint(self.cfg, 10)
        self.assertEqual(cp["attempts"], 2)
        self.assertEqual(cp["status"], "done")

    def test_retoma_usa_rama_remota_si_no_hay_local(self):
        self.world.issues = [issue(10, ["agente", "agente:en-curso"])]
        self.checkpoint(10, ["claimed", "cloned", "branch_ready", "aider_done", "committed", "pushed"])
        self.world.remote_branch = True
        self.world.committed = True
        agent.run_cycle(self.cfg)
        self.assertTrue(any(c[:2] == ["git", "checkout"] and "origin/agente/10-cosa-10" in c for c in self.world.calls))
        self.assertEqual(len(self.world.gh_calls("pr", "create")), 1)

    def test_en_curso_sin_checkpoint_sigue_salteado(self):
        self.world.issues = [issue(10, ["agente", "agente:en-curso"])]
        agent.run_cycle(self.cfg)
        self.assertEqual([c for c in self.world.calls if c[0] == "aider"], [])

    def test_restart_descarta_checkpoint(self):
        self.world.issues = [issue(10, ["agente", "agente:en-curso"])]
        self.checkpoint(10, ["claimed", "cloned", "branch_ready", "aider_done", "committed"])
        agent.run_cycle(self.cfg, only=10, restart=True)
        self.assertEqual(len([c for c in self.world.calls if c[0] == "aider"]), 1)
        self.assertEqual(agent.load_checkpoint(self.cfg, 10)["attempts"], 1)

    def test_interrumpido_con_checkpoint_no_se_marca_fallido(self):
        agent.save_state(self.cfg, {"days": {}, "watching": [], "current": {"issue": 10}})
        self.checkpoint(10, ["claimed", "cloned", "branch_ready"])
        self.world.issues = [issue(10, ["agente", "agente:en-curso"])]
        agent.run_cycle(self.cfg)
        edits = [" ".join(c) for c in self.world.gh_calls("issue", "edit")]
        self.assertFalse(any("--add-label agente:fallo" in e for e in edits))
        self.assertEqual(len(self.world.gh_calls("pr", "create")), 1)  # retomo y termino

    def test_pr_existente_se_actualiza_sin_duplicar(self):
        self.world.issues = [issue(10, ["agente"])]
        self.world.open_prs = [{"number": 250, "url": "https://github.com/x/pull/250",
                                "headRefName": "agente/10-cosa-10", "isDraft": True}]
        # con --issue y restart se ignora el PR abierto previo en la busqueda, pero no se duplica
        agent.run_cycle(self.cfg, only=10, restart=True)
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        edits = self.world.gh_calls("pr", "edit")
        self.assertEqual(len(edits), 1)
        self.assertIn("250", edits[0])
        self.assertEqual(len(self.world.gh_calls("pr", "ready")), 1)  # de borrador a listo


class TestFallas(Base):
    def test_sin_cambios_no_abre_pr(self):
        self.world.issues = [issue(10, ["agente"])]
        self.world.aider_changes = False
        self.world.aider_fix_changes = False  # r13.2: tampoco el reintento con bloques de edicion cambia nada
        agent.run_cycle(self.cfg)
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        self.assertEqual(self.world.git_calls("push"), [])
        self.assertEqual(agent.load_checkpoint(self.cfg, 10)["status"], "sin_cambios")

    def test_timeout_con_cambios_deja_pr_borrador(self):
        self.world.issues = [issue(10, ["agente"])]
        original = self.world

        def verificar_timeout(cfg, deadline):
            raise agent.AgentError("se agoto el tiempo maximo por issue")
        with mock.patch.object(agent.verificacion, "verificar", verificar_timeout):
            agent.run_cycle(self.cfg)
        creates = original.gh_calls("pr", "create")
        self.assertEqual(len(creates), 1)
        self.assertIn("--draft", creates[0])
        self.assertIn("agoto el tiempo", creates[0][creates[0].index("--body") + 1])

    def test_sigterm_guarda_checkpoint_y_abre_borrador(self):
        self.world.issues = [issue(10, ["agente"])]

        def verificar_corte(cfg, deadline):
            raise agent.Interrupted(15)
        with mock.patch.object(agent.verificacion, "verificar", verificar_corte):
            agent.run_cycle(self.cfg)
        creates = self.world.gh_calls("pr", "create")
        self.assertEqual(len(creates), 1)
        self.assertIn("--draft", creates[0])
        cp = agent.load_checkpoint(self.cfg, 10)
        self.assertIn("committed", cp["stages"])
        self.assertIn("SIGTERM", cp["interrupted"])

    def test_ci_rojo_agotado_pasa_a_borrador(self):
        state = {"watching": [{"issue": 1, "pr": 300, "branch": "agente/1-x", "sha": "a", "ci_attempts": 2}]}
        self.world.ci_runs = [{"id": 1, "workflow_id": 1, "name": "wf", "status": "completed",
                               "conclusion": "failure", "created_at": "2026", "run_attempt": 1}]
        agent.vigilar_ci(self.cfg, state, dry_run=False)
        undo = [c for c in self.world.gh_calls("pr", "ready") if "--undo" in c]
        self.assertEqual(len(undo), 1)


class TestDryRunYResumen(Base):
    def correr_main(self, *args):
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = agent.main(list(args))
        return rc, buf.getvalue()

    def test_dry_run_avisa_al_final(self):
        self.world.issues = [issue(203, ["agente"])]
        rc, out = self.correr_main("--issue", "203", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("DRY RUN: no se hizo push ni PR", out)
        self.assertIn("hubiera hecho push de agente/203-cosa-203", out)
        self.assertIn("RESUMEN issue #203", out)
        self.assertIn("modo DRY-RUN", out)
        self.assertEqual(self.world.git_calls("push"), [])
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        self.assertIsNone(agent.load_checkpoint(self.cfg, 203))  # no pisa el checkpoint real
        self.assertIsNotNone(agent.load_checkpoint(self.cfg, 203, dry_run=True))

    def test_dry_run_sin_issue_tambien_avisa(self):
        self.world.issues = []
        rc, out = self.correr_main("--dry-run")
        self.assertIn("DRY RUN: no se hizo push ni PR", out)

    def test_resumen_final_en_corrida_real(self):
        self.world.issues = [issue(10, ["agente"])]
        rc, out = self.correr_main("--issue", "10")
        self.assertEqual(rc, 0)
        self.assertIn("RESUMEN issue #10", out)
        self.assertIn("https://github.com/los-lloroncitos/guachiman9/pull/300", out)
        self.assertIn("etapas completadas:", out)
        self.assertNotIn("DRY RUN", out)
        with open(os.path.join(self.cfg.logs_dir, f"agente-{agent.now_local(self.cfg).strftime('%Y%m%d')}.log")) as f:
            self.assertIn("RESUMEN issue #10", f.read())


class TestArreglosReales(Base):
    def test_aider_cmd_usa_edit_format_diff_y_pasa_files(self):
        files = [f"pkg/f{i}.go" for i in range(20)] + ["pkg/f0.go"]
        cmd = agent.aider_cmd(self.cfg, "/tmp/m.md", files=files)
        self.assertIn("--edit-format", cmd)
        self.assertEqual(cmd[cmd.index("--edit-format") + 1], "diff")
        self.assertIn("--no-show-model-warnings", cmd)
        self.assertIn("--no-gitignore", cmd)
        passed = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--file"]
        self.assertEqual(len(passed), 15)  # deduplicado y topeado en 15
        self.assertEqual(passed[0], "pkg/f0.go")

    def test_limpia_espacios_finales_en_texto_y_no_toca_binarios(self):
        os.makedirs(self.cfg.repo_dir, exist_ok=True)
        readme = os.path.join(self.cfg.repo_dir, "README.md")
        with open(readme, "w", encoding="utf-8", newline="") as f:
            f.write("linea uno   \nlinea dos\t\t\r\n- item  \n")
        img = os.path.join(self.cfg.repo_dir, "sprite.png")
        raw_bin = b"\x89PNG\r\n\x1a\n\x00\x00trailing   \n"
        with open(img, "wb") as f:
            f.write(raw_bin)
        limpiados = agent.limpiar_espacios_finales(self.cfg, ["README.md", "sprite.png", "no-existe.txt"])
        self.assertEqual(limpiados, ["README.md"])
        with open(readme, "r", encoding="utf-8", newline="") as f:
            self.assertEqual(f.read(), "linea uno\nlinea dos\r\n- item\n")
        with open(img, "rb") as f:
            self.assertEqual(f.read(), raw_bin)

    def test_ensure_git_exclude_agrega_aider_sin_duplicar(self):
        os.makedirs(os.path.join(self.cfg.repo_dir, ".git"), exist_ok=True)
        agent.ensure_git_exclude(self.cfg)
        agent.ensure_git_exclude(self.cfg)
        exclude = os.path.join(self.cfg.repo_dir, ".git", "info", "exclude")
        with open(exclude, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
        self.assertIn(".aider*", lines)
        self.assertIn(".aider.chat.history.md", lines)
        self.assertIn(".aider.tags.cache.v4/", lines)
        self.assertEqual(lines.count(".aider*"), 1)

    def test_commit_usa_no_verify_y_excluye_aider(self):
        self.world.branch = "agente/1-x"
        self.assertTrue(agent.commit_cambios(self.cfg, "agente/1-x", "wip"))
        commits = self.world.git_calls("commit")
        self.assertEqual(len(commits), 1)
        self.assertIn("--no-verify", commits[0])
        adds = self.world.git_calls("add")
        self.assertIn(":(exclude).aider*", adds[0])

    def test_es_ruta_sospechosa_y_recuperar_ruta_destino(self):
        os.makedirs(os.path.join(self.cfg.repo_dir, "cmd"), exist_ok=True)
        bogus = "Let's produce the file listing.cmd/client/screens/radio_banner.go"
        self.assertTrue(agent.es_ruta_sospechosa(bogus))
        self.assertEqual(agent.recuperar_ruta_destino(bogus, self.cfg.repo_dir),
                         "cmd/client/screens/radio_banner.go")
        self.assertFalse(agent.es_ruta_sospechosa("cmd/client/screens/radio_banner.go"))
        self.assertTrue(agent.es_ruta_sospechosa("../afuera.go"))

    def test_sanear_archivos_sospechosos_mueve_y_limpia_dirs(self):
        os.makedirs(os.path.join(self.cfg.repo_dir, "cmd", "client", "screens"), exist_ok=True)
        bogus_rel = "Let's produce the file listing.cmd/client/screens/radio_banner.go"
        bogus_full = os.path.join(self.cfg.repo_dir, bogus_rel)
        os.makedirs(os.path.dirname(bogus_full), exist_ok=True)
        with open(bogus_full, "w", encoding="utf-8") as f:
            f.write("package screens\n")
        self.world.porcelain_override = f'?? "{bogus_rel}"\n'
        acciones = agent.sanear_archivos_sospechosos(self.cfg)
        self.assertEqual(len(acciones), 1)
        self.assertIn("movi el contenido", acciones[0])
        self.assertFalse(os.path.exists(bogus_full))
        self.assertFalse(os.path.exists(os.path.join(self.cfg.repo_dir, "Let's produce the file listing.cmd")))
        dest = os.path.join(self.cfg.repo_dir, "cmd", "client", "screens", "radio_banner.go")
        self.assertTrue(os.path.isfile(dest))
        with open(dest, encoding="utf-8") as f:
            self.assertEqual(f.read(), "package screens\n")

    def test_sanear_archivos_sospechosos_borra_si_destino_ya_existe(self):
        dest = os.path.join(self.cfg.repo_dir, "cmd", "client", "screens", "radio_banner.go")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write("// real\n")
        bogus_rel = "Let's produce the file listing.cmd/client/screens/radio_banner.go"
        bogus_full = os.path.join(self.cfg.repo_dir, bogus_rel)
        os.makedirs(os.path.dirname(bogus_full), exist_ok=True)
        with open(bogus_full, "w", encoding="utf-8") as f:
            f.write("// duplicado\n")
        self.world.porcelain_override = f'?? "{bogus_rel}"\n'
        acciones = agent.sanear_archivos_sospechosos(self.cfg)
        self.assertEqual(len(acciones), 1)
        self.assertIn("borre archivo", acciones[0])
        self.assertFalse(os.path.exists(bogus_full))
        with open(dest, encoding="utf-8") as f:
            self.assertEqual(f.read(), "// real\n")

    def test_fix_prompt_incluye_contexto_y_pasa_files_a_aider(self):
        target = os.path.join(agent.carpeta_del_issue(self.cfg, 203), "cmd", "client", "screens", "radio_banner.go")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write("package screens\n")
        self.world.issues = [issue(203, ["agente"], title="feat(ui): aviso")]
        self.world.vet_results = [1, 0]
        agent.run_cycle(self.cfg)
        aider_calls = [c for c in self.world.calls if c[0] == "aider"]
        self.assertEqual(len(aider_calls), 2)  # implementacion + fix-1
        fix_cmd = aider_calls[1]
        self.assertIn("--file", fix_cmd)
        self.assertIn("cmd/client/screens/radio_banner.go", fix_cmd)
        msg_file = fix_cmd[fix_cmd.index("--message-file") + 1]
        with open(msg_file, encoding="utf-8") as f:
            prompt = f.read()
        self.assertIn("go vet ./...", prompt)
        self.assertIn("easeOutCubic redeclared", prompt)
        self.assertIn("Hacer algo", prompt)
        self.assertIn("cmd/client/screens/radio_banner.go", prompt)

    def test_fix_sin_cambios_corta_reintentos_y_no_pushea(self):
        self.world.issues = [issue(203, ["agente"])]
        self.world.vet_results = [1]
        self.world.aider_fix_changes = False
        agent.run_cycle(self.cfg)
        aider_calls = [c for c in self.world.calls if c[0] == "aider"]
        self.assertEqual(len(aider_calls), 3)  # implementacion + fix-1 + reintento de fix-1 (no gasta fix-2)
        # r13.4: sin push ni PR si la verificacion sigue fallando.
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        self.assertEqual(self.world.git_calls("push"), [])

    def test_ensure_clone_config_idempotente_en_repo_git_real(self):
        # Usamos git real (sin FakeWorld) para comprobar que correr ensure_clone varias veces
        # no falla con 'credential.helper has multiple values'.
        self.runp.stop()
        try:
            os.makedirs(self.cfg.repo_dir, exist_ok=True)
            subprocess.run(["git", "init", "-q"], cwd=self.cfg.repo_dir, check=True)
            subprocess.run(["git", "remote", "add", "origin", "https://github.com/x/y.git"],
                           cwd=self.cfg.repo_dir, check=True)
            agent.ensure_clone(self.cfg)
            agent.ensure_clone(self.cfg)
            agent.ensure_clone(self.cfg)
            res = subprocess.run(["git", "config", "--get-all", "credential.helper"],
                                 cwd=self.cfg.repo_dir, text=True, capture_output=True, check=True)
            self.assertEqual(res.stdout.splitlines(), ["", "!gh auth git-credential"])
        finally:
            self.runp.start()

    def test_retoma_rama_limpia_actualiza_con_origin_main(self):
        self.world.local_branch = True
        self.world.committed = True
        self.world.dirty = False
        self.world.merge_base_ok = False
        self.world.merge_ok = True
        agent.preparar_rama(self.cfg, issue(10, ["agente"]), resume=True, saved_branch="agente/10-cosa-10")
        merges = self.world.git_calls("merge")
        self.assertEqual(len(merges), 1)
        self.assertIn("origin/main", merges[0])

    def test_retoma_rama_conflicto_merge_aborta_y_sigue(self):
        self.world.local_branch = True
        self.world.committed = True
        self.world.dirty = False
        self.world.merge_base_ok = False
        self.world.merge_ok = False
        branch = agent.preparar_rama(self.cfg, issue(10, ["agente"]), resume=True, saved_branch="agente/10-cosa-10")
        self.assertEqual(branch, "agente/10-cosa-10")
        merges = self.world.git_calls("merge")
        self.assertEqual(len(merges), 2)
        self.assertIn("--abort", merges[1])

    def test_retoma_checkpoint_failed_sin_pr_como_195(self):
        # Simula exactamente el checkpoint trabado de #195: status=failed, aider_done, sin done ni PR.
        cp = agent.new_checkpoint(self.cfg, {"number": 195, "title": "enhancement(audio): feature flags"})
        cp["branch"] = "agente/195-enhancement-audio-feature-flags"
        cp["status"] = "failed"
        cp["failure_reason"] = "el diff contiene errores de formato"
        cp["stages"] = {
            "claimed": "2026-12-16T11:41:48-03:00",
            "cloned": "2026-12-16T11:41:50-03:00",
            "branch_ready": "2026-12-16T11:41:50-03:00",
            "aider_done": "2026-12-16T11:45:09-03:00",
        }
        agent.save_checkpoint(self.cfg, cp)
        self.assertTrue(agent.es_retomable(self.cfg, 195))

        # Un checkpoint en 'failed' que YA tiene PR y 'done' (como #203) NO es retomable.
        cp203 = agent.new_checkpoint(self.cfg, {"number": 203, "title": "otro"})
        cp203["status"] = "failed"
        cp203["stages"] = {"claimed": "t", "done": "t"}
        cp203["pr"] = {"number": 252, "url": "https://github.com/x/pull/252", "draft": True}
        agent.save_checkpoint(self.cfg, cp203)
        self.assertFalse(agent.es_retomable(self.cfg, 203))

        # Corremos --issue 195: retoma sin volver a llamar a Aider, commitea, verifica y abre PR.
        self.world.issues = [issue(195, ["agente", "agente:en-curso"], title="enhancement(audio): feature flags")]
        self.world.local_branch = True
        self.world.committed = False
        self.world.dirty = True
        agent.run_cycle(self.cfg, only=195)
        self.assertEqual([c for c in self.world.calls if c[0] == "aider"], [])
        self.assertEqual(len(self.world.gh_calls("pr", "create")), 1)
        final_cp = agent.load_checkpoint(self.cfg, 195)
        self.assertEqual(final_cp["status"], "done")
        self.assertIn("pr_opened", final_cp["stages"])




class TestRevisionTito(Base):
    """Tests para los 8 ajustes surgidos de la revision de Tito sobre #252 y #284."""

    def _init_git_repo_with_origin(self):
        """Crea un repo git real con origin/main para probar diffs, CRLF y saneamiento."""
        origin = os.path.join(self.tmp.name, "origin.git")
        repo = self.cfg.repo_dir
        os.makedirs(repo, exist_ok=True)
        subprocess.run(["git", "init", "--bare", origin], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "init", "-b", "main", repo], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "-C", repo, "config", "user.name", "test"], check=True)
        subprocess.run(["git", "-C", repo, "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", repo, "remote", "add", "origin", origin], check=True)
        return origin, repo

    def test_pr_title_no_duplica_prefijo_enhancement(self):
        it = issue(195, ["audio", "enhancement"], title="enhancement(audio): feature flags para la música")
        self.assertEqual(agent.pr_title(it), "enhancement(audio): feature flags para la música (#195)")
        it2 = issue(203, ["ui"], title="feat(ui): cartel de radio")
        self.assertEqual(agent.pr_title(it2), "feat(ui): cartel de radio (#203)")

    def test_max_open_prs_frena_issue_nuevo(self):
        self.world.issues = [issue(10, ["agente"])]
        self.world.open_prs = [{"number": i, "headRefName": f"otra/{i}"} for i in range(1, 6)]
        agent.run_cycle(self.cfg)
        self.assertEqual([c for c in self.world.calls if c[0] == "aider"], [])
        self.assertEqual(self.world.gh_calls("pr", "create"), [])

    def test_max_open_prs_permite_si_hay_menos_del_tope(self):
        self.world.issues = [issue(10, ["agente"])]
        self.world.open_prs = [{"number": i, "headRefName": f"otra/{i}"} for i in range(1, 5)]
        agent.run_cycle(self.cfg)
        self.assertEqual(len(self.world.gh_calls("pr", "create")), 1)

    def test_agent_comments_false_no_comenta_y_true_si_comenta(self):
        # Con AGENT_COMMENTS=false (default), vigilar_ci tampoco comenta en el PR.
        state = {"watching": [{"issue": 1, "pr": 300, "branch": "agente/1-x", "sha": "a", "ci_attempts": 2}]}
        self.world.ci_runs = [{"id": 1, "workflow_id": 1, "name": "ci", "status": "completed",
                               "conclusion": "failure", "created_at": "2026", "run_attempt": 1}]
        agent.vigilar_ci(self.cfg, state, dry_run=False)
        self.assertEqual(self.world.gh_calls("pr", "comment"), [])

        # Con AGENT_COMMENTS=true, las rutas de comentario siguen funcionando.
        self.cfg.comments_enabled = True
        agent.comment_issue(self.cfg, 10, "hola", dry_run=False)
        agent.comment_pr(self.cfg, 300, "hola pr", dry_run=False)
        self.assertEqual(len(self.world.gh_calls("issue", "comment")), 1)
        self.assertEqual(len(self.world.gh_calls("pr", "comment")), 1)

    def test_flaky_test_reintenta_una_vez_y_no_manda_a_borrador(self):
        self.world.issues = [issue(195, ["agente"])]
        self.world.test_results = [1, 0]  # falla la 1ra, pasa en el reintento
        agent.run_cycle(self.cfg)
        aider = [c for c in self.world.calls if c[0] == "aider"]
        self.assertEqual(len(aider), 1)  # no llamo a Aider para arreglar
        creates = self.world.gh_calls("pr", "create")
        self.assertEqual(len(creates), 1)
        self.assertNotIn("--draft", creates[0])
        body = creates[0][creates[0].index("--body") + 1]
        self.assertIn("flaky", body.lower())
        self.assertIn("TestX", body)

    def test_build_fix_prompt_incluye_bloques_fail_concretos(self):
        out = (
            "$ go test ./...\n"
            "ok  \tgithub.com/SamuelCarmona83/guachiman9/pkg/a\t0.1s\n"
            "--- FAIL: TestInvertNotifyMultipleTriggers (0.01s)\n"
            "    gameplay_test.go:42: got alpha 0, want 1\n"
            "FAIL\tgithub.com/SamuelCarmona83/guachiman9/cmd/client/screens\t0.2s\n"
        )
        msg = agent.build_fix_prompt(self.cfg, issue(203, ["ui"]), "go test ./...", out, ["cmd/client/screens/gameplay.go"])
        self.assertIn("Concrete test failures", msg)
        self.assertIn("TestInvertNotifyMultipleTriggers", msg)
        self.assertIn("gameplay_test.go:42", msg)
        self.assertIn("cmd/client/screens", msg)

    def test_chequear_alcance_go_detecta_funcion_sin_uso_fuera_de_tests(self):
        self.runp.stop()
        try:
            _, repo = self._init_git_repo_with_origin()
            os.makedirs(os.path.join(repo, "pkg/audio"), exist_ok=True)
            with open(os.path.join(repo, "pkg/audio/music.go"), "w", encoding="utf-8") as f:
                f.write("package audio\n\nfunc Existing() bool { return true }\n")
            subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "init"], check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "origin", "main"], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-qb", "agente/195-music"], check=True)

            # Agregamos dos funciones nuevas: MusicEnabled (sin uso en produccion) y UsedHelper (llamada).
            with open(os.path.join(repo, "pkg/audio/music.go"), "w", encoding="utf-8") as f:
                f.write(
                    "package audio\n\n"
                    "func Existing() bool { return UsedHelper() }\n"
                    "func UsedHelper() bool { return true }\n"
                    "func MusicEnabled() bool { return true }\n"
                )
            with open(os.path.join(repo, "pkg/audio/music_test.go"), "w", encoding="utf-8") as f:
                f.write("package audio\nimport \"testing\"\nfunc TestM(t *testing.T) { _ = MusicEnabled() }\n")
            subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "wip"], check=True)

            unused = agent.chequear_alcance_go(self.cfg)
            names = [u["name"] for u in unused]
            self.assertEqual(names, ["MusicEnabled"])
        finally:
            self.runp.start()

    def test_restaurar_fines_de_linea_y_sanear_ya_commiteado(self):
        self.runp.stop()
        try:
            _, repo = self._init_git_repo_with_origin()
            # README en origin/main con CRLF.
            with open(os.path.join(repo, "README.md"), "wb") as f:
                f.write(b"linea 1\r\nlinea 2\r\nlinea 3\r\n")
            subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "init"], check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "origin", "main"], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-qb", "agente/195-readme"], check=True)

            # Aider convierte README a LF y deja espacios finales + archivo basura YA commiteados.
            with open(os.path.join(repo, "README.md"), "wb") as f:
                f.write(b"linea 1   \nlinea 2\nlinea 3\nlinea 4\n")
            bogus = os.path.join(repo, "Let's produce.cmd/client/ok.go")
            os.makedirs(os.path.dirname(bogus), exist_ok=True)
            with open(bogus, "w", encoding="utf-8") as f:
                f.write("package client\n")
            subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "wip sucio"], check=True)

            # commit_cambios corre postprocesar sobre archivos ya commiteados en la rama.
            committed = agent.commit_cambios(self.cfg, "agente/195-readme", "limpieza")
            self.assertTrue(committed)
            with open(os.path.join(repo, "README.md"), "rb") as f:
                raw = f.read()
            self.assertEqual(raw, b"linea 1\r\nlinea 2\r\nlinea 3\r\nlinea 4\r\n")
            self.assertFalse(os.path.exists(bogus))
            self.assertTrue(os.path.isfile(os.path.join(repo, "cmd/client/ok.go")))
        finally:
            self.runp.start()

    def test_revierte_archivo_solo_ruido_espacios(self):
        self.runp.stop()
        try:
            _, repo = self._init_git_repo_with_origin()
            with open(os.path.join(repo, "doc.txt"), "w", encoding="utf-8") as f:
                f.write("uno\n  dos\ntres\n")
            subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-qm", "init"], check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "origin", "main"], check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-qb", "agente/195-ws"], check=True)

            # Solo cambia indentacion (0 lineas reales con git diff -w).
            with open(os.path.join(repo, "doc.txt"), "w", encoding="utf-8") as f:
                f.write("uno\n    dos\ntres\n")
            warnings = agent.detectar_y_limpiar_ruido_formato(self.cfg, paths=["doc.txt"])
            self.assertEqual(warnings, [])
            with open(os.path.join(repo, "doc.txt"), "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "uno\n  dos\ntres\n")
        finally:
            self.runp.start()

    def test_pr_body_plantilla_equipo_visual_y_decisiones_samuel(self):
        it = {
            "number": 195,
            "title": "enhancement(audio): feature flags",
            "body": "- [ ] Samuel definió el default de `audio.music` (`true` o `false`).\n## Fuera de alcance\n- Nada mas",
            "labels": [{"name": "audio"}],
        }
        prompt = agent.build_prompt(self.cfg, it)
        self.assertIn("Do NOT reformat", prompt)
        self.assertIn("Fuera de alcance", prompt)
        self.assertIn("Open decisions reserved for Samuel", prompt)

        decisions = agent.detectar_decisiones_abiertas(it)
        self.assertEqual(len(decisions), 1)

        visual = agent.es_cambio_visual(["cmd/client/screens/hud.go", "pkg/audio/flags.go", "cmd/client/screens/hud_test.go"])
        self.assertEqual(visual, ["cmd/client/screens/hud.go"])

        body = agent.pr_body(
            self.cfg, it, "Agregue flags de musica.", "agente/195-flags",
            draft_reasons=["cambio visual: faltan capturas"],
            visual_files=visual, open_decisions=decisions,
            unused_exports=[{"name": "MusicEnabled", "file": "pkg/audio/flags.go"}],
            flaky_tests=["TestHeadlessDemoFinishes"],
            touched_files=["cmd/client/screens/hud.go", "pkg/audio/flags.go"],
        )
        for sec in ("## Qué cambia para el jugador", "## Por qué", "## Cómo probarlo (2 minutos)",
                    "## Capturas / clip", "## Assets", "## Riesgo", "## Detalle técnico", "Closes #195"):
            self.assertIn(sec, body)
        self.assertIn("scripts/pr-shots.sh", body)
        self.assertIn("MusicEnabled", body)
        self.assertIn("TestHeadlessDemoFinishes", body)
        self.assertIn("Decisiones abiertas reservadas a Samuel", body)


    def test_etapa_publicar_manda_a_borrador_por_alcance_visual_o_decision(self):
        self.world.issues = [issue(195, ["agente"], title="enhancement(audio): flags musica")]
        with mock.patch.object(agent.verificacion, "chequear_alcance_go", return_value=[{"name": "MusicEnabled", "file": "pkg/audio/m.go"}]), \
             mock.patch.object(agent.verificacion, "es_cambio_visual", return_value=["cmd/client/screens/hud.go"]):
            agent.run_cycle(self.cfg)
        creates = self.world.gh_calls("pr", "create")
        self.assertEqual(len(creates), 1)
        self.assertIn("--draft", creates[0])
        body = creates[0][creates[0].index("--body") + 1]
        self.assertIn("MusicEnabled", body)
        self.assertIn("scripts/pr-shots.sh", body)
        self.assertEqual(self.world.gh_calls("issue", "comment"), [])



class TestRevisionTitoR3(Base):
    """Tests para la ronda 3 de mejoras (revision de Tito sobre PR #287)."""

    def test_resumen_invalido_o_codigo_cae_al_issue(self):
        it = {
            "number": 195,
            "title": "enhancement(audio): feature flags para la música",
            "body": "Permite apagar la radio o temas sueltos mediante flags.json y G9_FLAGS.\n\n## Criterios\n- algo",
            "labels": [{"name": "audio"}],
        }
        # Caso real del PR #287: codigo Go crudo en vez de prosa.
        raw_code = 'dir := t.TempDir()\nrosterPath := filepath.Join(dir, "roster.json")\nfunc TestX(t *testing.T) {\n}\n'
        self.assertFalse(agent.es_resumen_valido(raw_code))
        self.assertFalse(agent.es_resumen_valido("<<<<<<< SEARCH\nfoo\n=======\nbar\n>>>>>>> REPLACE"))
        self.assertFalse(agent.es_resumen_valido("Summarizer unexpectedly failed\n" + "`" * 3 + "go\nfunc a() {}\n" + "`" * 3))
        self.assertTrue(agent.es_resumen_valido("Agregue los flags de musica y los cablee en cmd/client/audio."))

        res = agent.summarize_aider(raw_code, it)
        self.assertIn("Implementa #195", res)
        self.assertNotIn("t.TempDir()", res)

        body = agent.pr_body(self.cfg, it, raw_code, "agente/195-musica")
        self.assertIn("Permite apagar la radio", body)
        self.assertNotIn("dir := t.TempDir()", body)

    def test_known_env_failure_no_manda_a_borrador_y_anota_en_pr(self):
        self.world.issues = [issue(195, ["agente"])]
        # Ambos intentos de go test fallan SOLO con TestHeadlessDemoFinishes (entorno contenedor).
        self.world.test_results = [1, 1]
        orig_call = self.world.__call__

        def custom_call(cmd, cwd=None, timeout=600, extra_env=None):
            if cmd[0] == "go" and len(cmd) > 1 and cmd[1] == "test":
                return cp(cmd, 1, "--- FAIL: TestHeadlessDemoFinishes (0.10s)\n    exit status 3\nFAIL\tgithub.com/SamuelCarmona83/guachiman9/cmd/client/screens\t0.2s")
            return orig_call(cmd, cwd=cwd, timeout=timeout, extra_env=extra_env)

        with mock.patch.object(agent.config, "run", side_effect=custom_call):
            agent.run_cycle(self.cfg)
        creates = self.world.gh_calls("pr", "create")
        self.assertEqual(len(creates), 1)
        self.assertNotIn("--draft", creates[0])
        body = creates[0][creates[0].index("--body") + 1]
        self.assertIn("TestHeadlessDemoFinishes", body)
        self.assertIn("CI de GitHub decide", body)

    def test_known_env_failure_mas_otro_test_real_si_falla(self):
        out = (
            "--- FAIL: TestHeadlessDemoFinishes (0.10s)\n"
            "--- FAIL: TestRealBug (0.01s)\n"
            "FAIL\tgithub.com/SamuelCarmona83/guachiman9/cmd/client/screens\t0.2s"
        )
        self.assertEqual(agent._solo_fallos_conocidos_de_entorno(self.cfg, out), [])

    def test_gofmt_en_postprocesar_y_verificar(self):
        os.makedirs(os.path.join(self.cfg.repo_dir, "pkg/audio"), exist_ok=True)
        go_path = os.path.join(self.cfg.repo_dir, "pkg/audio/m.go")
        with open(go_path, "w", encoding="utf-8") as f:
            f.write("package audio\nfunc A(){}\n")
        self.world.porcelain_override = " M pkg/audio/m.go\n"

        agent.formatear_go(self.cfg)
        gofmt_w = [c for c in self.world.calls if c[0] == "gofmt" and "-w" in c]
        self.assertEqual(len(gofmt_w), 1)
        self.assertIn("pkg/audio/m.go", gofmt_w[0])

        # Si gofmt -l reporta un archivo sin formatear, verificar debe fallar.
        orig_call = self.world.__call__

        def fail_gofmt(cmd, cwd=None, timeout=600, extra_env=None):
            if cmd[0] == "gofmt" and "-l" in cmd:
                return cp(cmd, 0, "pkg/audio/m.go\n")
            return orig_call(cmd, cwd=cwd, timeout=timeout, extra_env=extra_env)

        with mock.patch.object(agent.config, "run", side_effect=fail_gofmt):
            ok, out = agent.verificar(self.cfg, agent.Deadline(5))
        self.assertFalse(ok)
        self.assertIn("gofmt -l", out)
        self.assertIn("pkg/audio/m.go", out)

    def test_build_prompt_sugiere_cableado_por_area(self):
        it_audio = issue(195, ["audio"], title="enhancement(audio): feature flags para la música")
        p_audio = agent.build_prompt(self.cfg, it_audio)
        self.assertIn("Wiring requirement", p_audio)
        self.assertIn("cmd/client/audio", p_audio)

        it_ui = issue(203, ["ui"], title="feat(ui): cartel de radio")
        p_ui = agent.build_prompt(self.cfg, it_ui)
        self.assertIn("cmd/client/screens", p_ui)

    def test_decisiones_samuel_archivo_y_cli_resuelven_borrador(self):
        os.makedirs(self.cfg.decisiones_dir, exist_ok=True)
        with open(os.path.join(self.cfg.decisiones_dir, "issue-195.md"), "w", encoding="utf-8") as f:
            f.write("# Decisiones\n- audio.music apagada por defecto\n")
        decs = agent.cargar_decisiones_samuel(self.cfg, 195, ["quitar TODO(Samuel) y cablear en cmd/client/audio"])
        self.assertEqual(len(decs), 2)
        self.assertIn("audio.music apagada por defecto", decs[0])

        it = {
            "number": 195,
            "title": "enhancement(audio): feature flags para la música",
            "body": "- [ ] Samuel definió el default de `audio.music` (`true` o `false`).",
            "labels": [{"name": "audio"}],
        }
        prompt = agent.build_prompt(self.cfg, it, decisions=decs)
        self.assertIn("Binding decisions from Samuel", prompt)
        self.assertNotIn("Open decisions reserved for Samuel", prompt)

    def test_continuar_pr_existente_con_decisiones_samuel(self):
        # Issue #195 ya tiene agente:pr-abierto y PR #287 en draft sobre agente/195-feature-flags-para-la-musica.
        self.world.issues = [issue(195, ["agente", "agente:pr-abierto", "audio"],
                                   title="enhancement(audio): feature flags para la música")]
        self.world.open_prs = [{
            "number": 287,
            "url": "https://github.com/los-lloroncitos/guachiman9/pull/287",
            "headRefName": "agente/195-feature-flags-para-la-musica",
            "isDraft": True,
        }]
        self.world.remote_branch = True

        agent.run_cycle(self.cfg, only=195, decisions=["audio.music apagada por defecto"])

        # Debe actualizar el PR #287 existente (sin crear uno nuevo) y marcarlo como listo.
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        edits = self.world.gh_calls("pr", "edit")
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0][3], "287")
        body = edits[0][edits[0].index("--body") + 1]
        self.assertIn("Decisiones de Samuel aplicadas", body)
        self.assertIn("audio.music apagada por defecto", body)
        readies = self.world.gh_calls("pr", "ready")
        self.assertEqual(len(readies), 1)
        self.assertNotIn("--undo", readies[0])


class TestReportePorRun(Base):
    """Tests para el reporte Markdown por corrida en data/agent/runs/."""

    def test_parsear_tokens_aider(self):
        out = "Aider v0.86.2\nTokens: 12k sent, 1.5k received. Cost: $0.02 message, $0.05 session.\nListo."
        self.assertEqual(agent.parsear_tokens_aider(out), "12k sent, 1.5k received. Cost: $0.02 message, $0.05 session.")
        self.assertEqual(agent.parsear_tokens_aider("Salida sin tokens"), "n/d")

    def test_corrida_real_escribe_reporte_completo_y_lo_loguea(self):
        self.world.issues = [issue(195, ["agente", "audio"], title="enhancement(audio): flags musica")]
        logs = []
        orig_log = agent.config.log
        def capture_log(cfg, msg):
            logs.append(msg)
            orig_log(cfg, msg)

        with mock.patch.object(agent.etapas, "log", side_effect=capture_log):
            agent.run_cycle(self.cfg, only=195, decisions=["audio.music apagada por defecto"])

        runs_dir = self.cfg.runs_dir
        self.assertTrue(os.path.isdir(runs_dir))
        files = [f for f in os.listdir(runs_dir) if f.startswith("issue-195-") and f.endswith(".md")]
        self.assertEqual(len(files), 1)
        report_path = os.path.join(runs_dir, files[0])
        with open(report_path, encoding="utf-8") as f:
            md = f.read()
        for sec in ("# Reporte de corrida — Issue #195", "## Línea de tiempo de etapas",
                    "## Llamadas al LLM / Aider", "## Archivos tocados", "## Verificación",
                    "## Acciones de post-proceso", "## Decisiones de Samuel aplicadas", "## Logs crudos"):
            self.assertIn(sec, md)
        self.assertIn("audio.music apagada por defecto", md)
        self.assertIn("openai/test-model", md)
        self.assertIn("1k", md)  # tokens del FakeWorld ("Tokens: 1k")
        self.assertIn("https://github.com/los-lloroncitos/guachiman9/pull/300", md)
        self.assertTrue(any(report_path in m for m in logs), "el resumen final debe loguear la ruta del reporte")

    def test_dry_run_tambien_escribe_reporte(self):
        self.world.issues = [issue(203, ["agente"])]
        agent.run_cycle(self.cfg, dry_run=True)
        files = [f for f in os.listdir(self.cfg.runs_dir) if f.startswith("issue-203-") and f.endswith(".md")]
        self.assertEqual(len(files), 1)
        with open(os.path.join(self.cfg.runs_dir, files[0]), encoding="utf-8") as f:
            md = f.read()
        self.assertIn("`dry-run`", md)
        self.assertIn("ninguno (dry-run)", md)

    def test_interrumpido_escribe_reporte_en_rescate(self):
        self.world.issues = [issue(10, ["agente"])]
        def verificar_corte(cfg, deadline):
            raise agent.Interrupted("recibi SIGTERM")
        with mock.patch.object(agent.verificacion, "verificar", verificar_corte):
            agent.run_cycle(self.cfg)
        files = [f for f in os.listdir(self.cfg.runs_dir) if f.startswith("issue-10-") and f.endswith(".md")]
        self.assertEqual(len(files), 1)
        with open(os.path.join(self.cfg.runs_dir, files[0]), encoding="utf-8") as f:
            md = f.read()
        self.assertIn("rescate", md)
        self.assertIn("SIGTERM", md)


class TestTrazasPhoenix(Base):
    """Trazas opcionales hacia Arize Phoenix. Sin Phoenix real: probamos el camino apagado y los casos de falla."""

    def _reset(self):
        agent.trazas._S.update(checked=False, enabled=False, provider=None, tracer=None, endpoint="")
        agent.trazas._RUN.update(span=None, token=None, trace_id="", stages={})

    def setUp(self):
        super().setUp()
        self._reset()

    def tearDown(self):
        self._reset()
        super().tearDown()

    def _reporte(self, n):
        files = [f for f in os.listdir(self.cfg.runs_dir) if f.startswith(f"issue-{n}-") and f.endswith(".md")]
        self.assertEqual(len(files), 1)
        with open(os.path.join(self.cfg.runs_dir, files[0]), encoding="utf-8") as f:
            return f.read()

    def test_apagado_por_defecto_no_cambia_nada(self):
        self.assertFalse(agent.trazas.pedido_por_configuracion())
        self.assertFalse(agent.trazas.activo())
        self.world.issues = [issue(203, ["agente"])]
        agent.run_cycle(self.cfg, dry_run=True)
        aider_cmds = [c for c in self.world.calls if c[0] == "aider"]
        self.assertTrue(aider_cmds, "con trazas apagadas se llama a 'aider' directamente")
        self.assertFalse([c for c in self.world.calls if "guachiman_agent.aider_otel" in c])
        self.assertNotIn("Traza en Phoenix", self._reporte(203))

    def test_agent_tracing_false_gana_aunque_haya_endpoint(self):
        with mock.patch.dict(os.environ, {"AGENT_TRACING": "false", "PHOENIX_COLLECTOR_ENDPOINT": "http://phoenix:6006"}):
            self.assertFalse(agent.trazas.pedido_por_configuracion())

    def test_endpoint_solo_tambien_prende_y_completa_la_ruta(self):
        with mock.patch.dict(os.environ, {"PHOENIX_COLLECTOR_ENDPOINT": "http://phoenix:6006"}):
            os.environ.pop("AGENT_TRACING", None)
            self.assertTrue(agent.trazas.pedido_por_configuracion())
            self.assertEqual(agent.trazas.endpoint_collector(), "http://phoenix:6006/v1/traces")
        self.assertEqual(agent.trazas.endpoint_collector(), "http://phoenix:6006/v1/traces")

    def test_phoenix_caido_no_rompe_la_corrida(self):
        # Puerto cerrado: Phoenix no responde.
        with mock.patch.dict(os.environ, {"AGENT_TRACING": "true",
                                          "PHOENIX_COLLECTOR_ENDPOINT": "http://127.0.0.1:9/v1/traces"}):
            self._reset()
            self.assertFalse(agent.trazas.activo())
            self.world.issues = [issue(204, ["agente"])]
            self.assertTrue(agent.run_cycle(self.cfg, dry_run=True) is None)
        self.assertTrue([c for c in self.world.calls if c[0] == "aider"])
        self.assertNotIn("Traza en Phoenix", self._reporte(204))

    def test_librerias_faltantes_no_rompen(self):
        with mock.patch.dict(os.environ, {"AGENT_TRACING": "true"}), \
             mock.patch.object(agent.trazas, "phoenix_responde", return_value=True), \
             mock.patch.dict(sys.modules, {"phoenix.otel": None}):
            self._reset()
            self.assertFalse(agent.trazas.activo())

    def test_parse_tokens_de_aider(self):
        p = agent.trazas._parse_tokens("12k sent, 1.5k received. Cost: $0.02 message, $0.05 session.")
        self.assertEqual(p, {"prompt": 12000, "completion": 1500, "cost": 0.02})
        self.assertEqual(agent.trazas._parse_tokens("100 sent, 20 received."), {"prompt": 100, "completion": 20})
        self.assertEqual(agent.trazas._parse_tokens("n/d"), {})

    def test_llamada_aider_apagada_devuelve_el_comando_original(self):
        with agent.trazas.LlamadaAider(self.cfg, "implementacion") as ll:
            cmd, extra = ll.comando_y_entorno(["aider", "--model", "x"])
            self.assertEqual(cmd, ["aider", "--model", "x"])
            self.assertEqual(extra, {})
            ll.terminar(0)

    def _activar_en_memoria(self):
        """Prende las trazas con un exportador en memoria (sin red ni Phoenix)."""
        try:
            from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor
            from phoenix.otel import register
        except ImportError:
            self.skipTest("librerias de trazas no instaladas")
        provider = register(endpoint="http://127.0.0.1:9/v1/traces", verbose=False, set_global_tracer_provider=False)
        # Sacamos el exportador real y ponemos uno en memoria.
        for proc in list(getattr(provider, "_active_span_processor")._span_processors):
            provider._active_span_processor._span_processors = ()
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        agent.trazas._S.update(checked=True, enabled=True, provider=provider,
                               tracer=provider.get_tracer("test"), endpoint="http://phoenix:6006/v1/traces")
        return exporter

    def test_corrida_con_trazas_arma_arbol_y_link_en_reporte(self):
        exporter = self._activar_en_memoria()
        self.world.issues = [issue(205, ["agente"])]
        with mock.patch.object(agent.trazas, "link_traza", side_effect=lambda tid: f"http://localhost:6006/t/{tid}"):
            agent.run_cycle(self.cfg, dry_run=True)
        spans = exporter.get_finished_spans()
        by_id = {s.context.span_id: s for s in spans}
        names = [s.name for s in spans]
        self.assertIn("corrida issue #205", names)
        root = next(s for s in spans if s.name == "corrida issue #205")
        self.assertIsNone(root.parent)
        self.assertEqual(root.attributes["guachiman.issue"], 205)
        etapas = [s for s in spans if s.name.startswith("etapa: ")]
        self.assertTrue(etapas)
        for s in etapas:
            self.assertEqual(s.parent.span_id, root.context.span_id)
        aider_spans = [s for s in spans if s.name.startswith("aider: ")]
        self.assertTrue(aider_spans)
        for s in aider_spans:
            padre = by_id[s.parent.span_id]
            self.assertTrue(padre.name.startswith("etapa: "), padre.name)
        # La llamada a Aider paso por el arranque con trazas y llevo el traceparent del padre.
        self.assertTrue([c for c in self.world.calls if "guachiman_agent.aider_otel" in c])
        self.assertIn("Traza en Phoenix", self._reporte(205))
        self.assertEqual(len({s.context.trace_id for s in spans}), 1)

    def test_etapa_que_falla_cierra_su_span_con_error(self):
        exporter = self._activar_en_memoria()
        self.world.issues = [issue(206, ["agente"])]
        def verificar_corte(cfg, deadline):
            raise agent.Interrupted("recibi SIGTERM")
        with mock.patch.object(agent.verificacion, "verificar", verificar_corte), \
             mock.patch.object(agent.trazas, "link_traza", return_value=""):
            agent.run_cycle(self.cfg)
        names = [s.name for s in exporter.get_finished_spans()]
        self.assertIn("etapa: verificar", names)
        self.assertIn("corrida issue #206", names)
        self.assertEqual(agent.trazas._RUN["span"], None)


class TestFeedbackTitoRonda3(Base):
    """Ronda 3 de feedback de Tito: PRs reemplazados, cableado (#287), gofmt final y Markdown."""

    def _repo(self, archivos_base: dict):
        _, repo = self._init_git_repo_with_origin()
        for rel, contenido in archivos_base.items():
            full = os.path.join(repo, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            modo = "wb" if isinstance(contenido, bytes) else "w"
            with open(full, modo, **({} if modo == "wb" else {"encoding": "utf-8"})) as f:
                f.write(contenido)
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-qm", "init"], check=True)
        subprocess.run(["git", "-C", repo, "push", "-q", "origin", "main"], check=True)
        subprocess.run(["git", "-C", repo, "checkout", "-qb", "agente/195-flags"], check=True)
        return repo

    def _escribir_y_commitear(self, repo, archivos: dict):
        for rel, contenido in archivos.items():
            full = os.path.join(repo, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            modo = "wb" if isinstance(contenido, bytes) else "w"
            with open(full, modo, **({} if modo == "wb" else {"encoding": "utf-8"})) as f:
                f.write(contenido)
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-qm", "wip"], check=True)

    def _init_git_repo_with_origin(self):
        """Crea un repo git real con origin/main para probar diffs, CRLF y saneamiento."""
        origin = os.path.join(self.tmp.name, "origin.git")
        repo = self.cfg.repo_dir
        os.makedirs(repo, exist_ok=True)
        subprocess.run(["git", "init", "--bare", origin], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "init", "-b", "main", repo], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "-C", repo, "config", "user.name", "test"], check=True)
        subprocess.run(["git", "-C", repo, "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", repo, "remote", "add", "origin", origin], check=True)
        return origin, repo

    # ---- 2. cableado
    def test_alcance_reproduce_caso_287_musicenabled_usado_solo_por_simbolo_nuevo(self):
        self.runp.stop()
        try:
            repo = self._repo({"cmd/client/audio/music.go": "package audio\n\nfunc initMusic() {}\n",
                               "pkg/game/featureflags/featureflags.go":
                               "package featureflags\n\ntype Config struct{}\n\nvar active Config\n\n"
                               "func Enabled(id string) bool { return true }\n"})
            # Reproduce #287: funcion de paquete + metodo nuevos; TracksForScene llama a MusicEnabled.
            self._escribir_y_commitear(repo, {
                "pkg/game/featureflags/featureflags.go":
                    "package featureflags\n\ntype Config struct{}\n\nvar active Config\n\n"
                    "func Enabled(id string) bool { return true }\n\n"
                    "func MusicEnabled() bool { return active.MusicEnabled() }\n\n"
                    "func TracksForScene(scene string) []string { return active.TracksForScene(scene) }\n\n"
                    "func (c Config) MusicEnabled() bool { return true }\n\n"
                    "func (c Config) TracksForScene(scene string) []string {\n"
                    "\tif !c.MusicEnabled() {\n\t\treturn nil\n\t}\n\treturn nil\n}\n",
                "pkg/game/featureflags/featureflags_test.go":
                    "package featureflags\nimport \"testing\"\nfunc TestM(t *testing.T) { _ = MusicEnabled(); _ = TracksForScene(\"menu\") }\n",
            })
            names = sorted(u["name"] for u in agent.chequear_alcance_go(self.cfg))
            self.assertEqual(names, ["MusicEnabled", "TracksForScene"])

            # Despues de cablear MusicEnabled en cmd/client/audio, solo queda TracksForScene (estado final de #287).
            self._escribir_y_commitear(repo, {"cmd/client/audio/music.go":
                "package audio\n\nimport \"x/pkg/game/featureflags\"\n\n"
                "func initMusic() {\n\tif !featureflags.MusicEnabled() {\n\t\treturn\n\t}\n}\n"})
            names = [u["name"] for u in agent.chequear_alcance_go(self.cfg)]
            self.assertEqual(names, ["TracksForScene"])

            # Si el juego usa TracksForScene, ya no queda nada suelto.
            self._escribir_y_commitear(repo, {"cmd/client/audio/music.go":
                "package audio\n\nimport \"x/pkg/game/featureflags\"\n\n"
                "func initMusic() {\n\tif !featureflags.MusicEnabled() {\n\t\treturn\n\t}\n"
                "\t_ = featureflags.TracksForScene(\"menu\")\n}\n"})
            self.assertEqual(agent.chequear_alcance_go(self.cfg), [])
        finally:
            self.runp.start()

    def test_alcance_detecta_tipos_y_variables_exportadas_nuevas_sin_uso(self):
        self.runp.stop()
        try:
            repo = self._repo({"pkg/a/a.go": "package a\n\nfunc Existing() {}\n"})
            self._escribir_y_commitear(repo, {"pkg/a/a.go":
                "package a\n\nfunc Existing() {}\n\ntype MusicState struct{}\n\nconst DefaultMusic = false\n"})
            names = sorted(u["name"] for u in agent.chequear_alcance_go(self.cfg))
            self.assertEqual(names, ["DefaultMusic", "MusicState"])
        finally:
            self.runp.start()

    def test_cableado_vuelve_a_aider_y_si_sigue_suelto_va_a_borrador(self):
        self.world.issues = [issue(195, ["agente", "audio"], title="enhancement(audio): flags musica")]
        suelto = [{"name": "TracksForScene", "file": "pkg/game/featureflags/featureflags.go", "kind": "func"}]
        with mock.patch.object(agent.verificacion, "chequear_alcance_go", return_value=suelto):
            agent.run_cycle(self.cfg)
        prompts_cableado = [c for c in self.world.calls if c[0] == "aider"]
        self.assertGreaterEqual(len(prompts_cableado), 2)  # implementacion + arreglo de cableado
        creates = self.world.gh_calls("pr", "create")
        self.assertEqual(len(creates), 1)
        self.assertIn("--draft", creates[0])
        body = creates[0][creates[0].index("--body") + 1]
        self.assertIn("TracksForScene", body)

    def test_prompt_de_cableado_nombra_simbolos_y_pistas(self):
        it = issue(195, ["audio"], title="enhancement(audio): feature flags para la música")
        msg = agent.prompts.build_wiring_prompt(self.cfg, it, [{"name": "TracksForScene", "file": "pkg/f.go"}], [])
        self.assertIn("TracksForScene", msg)
        self.assertIn("cmd/client/audio", msg)

    # ---- 1. PRs reemplazados
    def test_pr_nuevo_cierra_pr_anterior_del_mismo_issue_sin_comentar(self):
        self.world.issues = [issue(195, ["agente", "audio"], title="enhancement(audio): feature flags para la música")]
        self.world.open_prs = [
            {"number": 284, "url": "u284", "headRefName": "agente/195-enhancement-audio-feature-flags-para-la", "isDraft": True},
            {"number": 290, "url": "u290", "headRefName": "roger/charco-ajustes"},
            {"number": 285, "url": "u285", "headRefName": "agente/203-aviso"},
        ]
        agent.run_cycle(self.cfg, only=195, restart=True)
        creates = self.world.gh_calls("pr", "create")
        self.assertEqual(len(creates), 1)
        body = creates[0][creates[0].index("--body") + 1]
        self.assertIn("Reemplaza a #284", body)
        self.assertNotIn("#290", body)
        self.assertNotIn("#285", body)
        closes = self.world.gh_calls("pr", "close")
        self.assertEqual([c[3] for c in closes], ["284"])
        self.assertNotIn("--comment", closes[0])
        self.assertEqual(self.world.gh_calls("pr", "comment"), [])
        self.assertEqual(self.world.gh_calls("issue", "comment"), [])
        runs = os.path.join(self.cfg.runs_dir)
        textos = [open(os.path.join(runs, f), encoding="utf-8").read() for f in os.listdir(runs)]
        self.assertTrue(any("Reemplaza a #284" in t for t in textos))

    def test_dry_run_no_cierra_prs_anteriores(self):
        self.world.issues = [issue(195, ["agente", "audio"], title="enhancement(audio): flags")]
        self.world.open_prs = [{"number": 284, "headRefName": "agente/195-viejo", "isDraft": True}]
        agent.run_cycle(self.cfg, only=195, restart=True, dry_run=True)
        self.assertEqual(self.world.gh_calls("pr", "close"), [])
        self.assertEqual(self.world.gh_calls("pr", "create"), [])

    # ---- 3. gofmt final
    def test_gofmt_final_sucio_manda_a_borrador(self):
        self.world.porcelain_override = " M pkg/x.go\n"
        os.makedirs(os.path.join(self.cfg.repo_dir, "pkg"), exist_ok=True)
        with open(os.path.join(self.cfg.repo_dir, "pkg/m.go"), "w", encoding="utf-8") as f:
            f.write("package pkg\n")
        self.world.porcelain_override = " M pkg/m.go\n"
        orig = self.world.__call__

        def sucio(cmd, cwd=None, timeout=600, extra_env=None):
            if cmd[0] == "gofmt" and "-l" in cmd:
                self.world.calls.append(list(cmd))
                return cp(cmd, 0, "pkg/m.go\n")
            return orig(cmd, cwd=cwd, timeout=timeout, extra_env=extra_env)

        with mock.patch.object(agent.config, "run", side_effect=sucio):
            problemas = agent.postproceso.verificar_gofmt_final(self.cfg)
        self.assertEqual(len(problemas), 1)
        self.assertIn("pkg/m.go", problemas[0])

    def test_publicar_con_gofmt_sucio_abre_borrador(self):
        WD = agent.carpeta_del_issue(self.cfg, 203)  # carpeta propia del issue
        self.world.issues = [issue(203, ["agente"])]
        self.world.porcelain_override = " M pkg/x.go\n"
        os.makedirs(os.path.join(WD, "pkg"), exist_ok=True)
        with open(os.path.join(WD, "pkg/x.go"), "w", encoding="utf-8") as f:
            f.write("package pkg\n")
        orig = self.world.__call__

        def sucio(cmd, cwd=None, timeout=600, extra_env=None):
            if cmd[0] == "gofmt" and "-l" in cmd:
                self.world.calls.append(list(cmd))
                return cp(cmd, 0, "pkg/x.go\n")
            return orig(cmd, cwd=cwd, timeout=timeout, extra_env=extra_env)

        with mock.patch.object(agent.config, "run", side_effect=sucio):
            agent.run_cycle(self.cfg)
        # r13.4: gofmt sucio hace fallar la verificacion, asi que no se pushea ni se abre PR.
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        self.assertEqual(self.world.git_calls("push"), [])

    # ---- 4. Markdown
    def test_markdown_restaura_crlf_y_espacios_como_en_287(self):
        base = b"Titulo\r\n\n## Aviso\n\nlinea uno\nlinea dos  \r\n\r\nfin\r\n"
        actual = b"Titulo\r\n\n## Aviso\r\n\r\nlinea uno\r\nlinea dos\r\n\r\n### Musica\r\n\r\nnuevo\r\n\r\nfin\r\n"
        out = agent.postproceso.restaurar_markdown_cosmetico(base, actual)
        self.assertEqual(out, b"Titulo\r\n\n## Aviso\n\nlinea uno\nlinea dos  \r\n\r\n### Musica\r\n\r\nnuevo\r\n\r\nfin\r\n")
        self.assertFalse(agent.postproceso.quedan_cambios_cosmeticos_md(base, out))

    def test_markdown_tablas_vinetas_y_cortes_de_linea(self):
        base = b"| Flag | Default |\n|---|---|\n| a | b |\n\n- uno\n- dos\n\nParrafo largo que\nsigue aca.\n"
        actual = b"|Flag|Default|\n| --- | --- |\n| a |  b |\n\n* uno\n+ dos\n\nParrafo largo que sigue aca.\n\nNuevo.\n"
        out = agent.postproceso.restaurar_markdown_cosmetico(base, actual)
        self.assertEqual(out, base + b"\nNuevo.\n")

    def test_markdown_conserva_cambios_reales(self):
        base = b"uno\n dos\ntres\n"
        actual = b"uno\ndos\ntres cambiado\ncuatro\n"
        out = agent.postproceso.restaurar_markdown_cosmetico(base, actual)
        self.assertIn(b"tres cambiado", out)
        self.assertIn(b"cuatro", out)
        self.assertNotIn(b"tres\n", out.replace(b"tres cambiado", b""))

    def test_markdown_en_repo_real_deja_solo_cambios_reales(self):
        self.runp.stop()
        try:
            repo = self._repo({"README.md": b"# Juego\r\n\r\n## Aviso\n\ntexto\n\r\nfin\r\n"})
            self._escribir_y_commitear(repo, {"README.md": b"# Juego\r\n\r\n## Aviso\r\n\r\ntexto\r\n\r\n## Nuevo\r\n\r\nfin\r\n"})
            corregidos, avisos = agent.postproceso.limpiar_reformateo_markdown(self.cfg)
            self.assertEqual(corregidos, ["README.md"])
            self.assertEqual(avisos, [])
            with open(os.path.join(repo, "README.md"), "rb") as f:
                self.assertEqual(f.read(), b"# Juego\r\n\r\n## Aviso\n\ntexto\n\r\n## Nuevo\r\n\r\nfin\r\n")
        finally:
            self.runp.start()


class TestCandadoYCarpetaPorIssue(Base):
    """Candado global de corridas y carpeta de trabajo propia por issue (bug del 26/12: #176 se mezclo en #287)."""

    def _logs(self):
        d = self.cfg.logs_dir
        out = ""
        if os.path.isdir(d):
            for n in os.listdir(d):
                with open(os.path.join(d, n), encoding="utf-8") as f:
                    out += f.read()
        return out

    def _otro_proceso_toma_candado(self, contenido=None):
        """Simula OTRA corrida: un proceso hijo abre el archivo y toma el flock.

        Tiene que ser otro proceso porque flock es por proceso: el mismo proceso podria
        volver a tomarlo."""
        import fcntl  # noqa: F401  (lo usa el hijo)
        ruta = agent.ruta_candado(self.cfg)
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        codigo = (
            "import fcntl, os, sys, time\n"
            f"fd = os.open({ruta!r}, os.O_RDWR | os.O_CREAT)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            f"datos = {json.dumps(contenido or {})!r}.encode()\n"
            "os.ftruncate(fd, 0); os.write(fd, datos)\n"
            "print('listo', flush=True)\n"
            "sys.stdin.readline()\n"  # mantiene el candado hasta que le mandamos una linea
        )
        proc = subprocess.Popen([sys.executable, "-c", codigo], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)
        self.assertEqual(proc.stdout.readline().strip(), "listo")
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    def _soltar(self, proc):
        proc.stdin.write("\n")
        proc.stdin.flush()
        proc.wait(timeout=10)

    def test_candado_exclusivo_entre_procesos(self):
        proc = self._otro_proceso_toma_candado({"pid": 1, "hostname": "otro", "modo": "polling"})
        lock = agent.CandadoCorrida(self.cfg)
        self.assertFalse(lock.intentar())  # otro proceso lo tiene
        self._soltar(proc)
        self.assertTrue(lock.intentar())   # al terminar el otro, queda libre
        lock.soltar()

    def test_candado_se_libera_si_el_dueno_muere(self):
        # Caso viejo por PID muerto: si el proceso muere, el kernel suelta el flock solo.
        proc = self._otro_proceso_toma_candado({"pid": 999999, "hostname": "x"})
        proc.kill()
        proc.wait(timeout=10)
        lock = agent.CandadoCorrida(self.cfg)
        self.assertTrue(lock.intentar())
        lock.soltar()

    def test_candado_viejo_por_pid_muerto_o_por_edad(self):
        import socket
        muerto = {"pid": 999999, "hostname": socket.gethostname(), "desde_epoch": __import__("time").time()}
        _, viejo = agent.candado.describir_dueno(self.cfg, muerto)
        self.assertTrue(viejo)
        antiguo = {"pid": os.getpid(), "hostname": socket.gethostname(),
                   "desde_epoch": __import__("time").time() - (self.cfg.issue_timeout_min + agent.candado.MARGEN_CANDADO_MIN + 5) * 60}
        texto, viejo = agent.candado.describir_dueno(self.cfg, antiguo)
        self.assertTrue(viejo)
        self.assertIn("desde hace", texto)
        reciente = {"pid": os.getpid(), "hostname": socket.gethostname(), "desde_epoch": __import__("time").time()}
        self.assertFalse(agent.candado.describir_dueno(self.cfg, reciente)[1])

    def test_archivo_de_candado_viejo_sin_dueno_vivo_se_toma_y_avisa(self):
        # Quedo el archivo con datos de una corrida vieja, pero nadie tiene el flock.
        ruta = agent.ruta_candado(self.cfg)
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        with open(ruta, "w", encoding="utf-8") as f:
            json.dump({"pid": 999999, "hostname": "contenedor-viejo", "desde_epoch": 0, "issue": 176}, f)
        lock = agent.CandadoCorrida(self.cfg)
        self.assertTrue(lock.intentar())
        self.assertIn("estaba viejo", self._logs())
        with open(ruta, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["pid"], os.getpid())
        lock.soltar()

    def test_polling_saltea_el_ciclo_si_hay_otra_corrida(self):
        proc = self._otro_proceso_toma_candado({"pid": 7, "hostname": "otro", "issue": 176, "modo": "polling"})
        self.world.issues = [issue(185, ["agente"])]
        agent.run_cycle(self.cfg, polling=True)
        self.assertEqual([c for c in self.world.calls if c[0] in ("gh", "aider")], [])
        self.assertIn("salteo este ciclo", self._logs())
        self.assertIn("issue #176", self._logs())
        self._soltar(proc)

    def test_corrida_manual_espera_y_sigue_cuando_se_libera(self):
        import threading
        proc = self._otro_proceso_toma_candado({"pid": 7, "hostname": "otro", "issue": 176})
        self.world.issues = [issue(195, ["agente"])]
        t = threading.Timer(1.0, self._soltar, args=(proc,))
        t.start()
        agent.run_cycle(self.cfg, only=195)
        t.join()
        logs = self._logs()
        self.assertIn("espero a que termine", logs)
        self.assertIn("se libero", logs)
        self.assertTrue([c for c in self.world.calls if c[0] == "aider"])

    def test_candado_se_suelta_aunque_el_ciclo_falle(self):
        with mock.patch.object(agent.pipeline, "_run_cycle_con_candado", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                agent.run_cycle(self.cfg)
        lock = agent.CandadoCorrida(self.cfg)
        self.assertTrue(lock.intentar())
        lock.soltar()

    def test_cada_issue_usa_su_propia_carpeta(self):
        self.world.issues = [issue(176, ["agente"])]
        cwds = []
        orig = self.world.__call__

        def grabar(cmd, cwd=None, timeout=600, extra_env=None):
            if cmd[0] in ("git", "aider", "go"):
                cwds.append(cwd)
            return orig(cmd, cwd=cwd, timeout=timeout, extra_env=extra_env)

        with mock.patch.object(agent.config, "run", side_effect=grabar):
            agent.run_cycle(self.cfg)
        esperada = agent.carpeta_del_issue(self.cfg, 176)
        self.assertTrue(cwds)
        # Todo git/aider/go del issue corre dentro de SU carpeta, nunca en la compartida.
        self.assertEqual({c for c in cwds if c}, {esperada})
        self.assertEqual(agent.carpeta_del_issue(self.cfg, 176), os.path.join(self.cfg.agent_dir, "work", "issue-176"))
        self.assertNotEqual(agent.carpeta_del_issue(self.cfg, 176), agent.carpeta_del_issue(self.cfg, 195))
        self.assertTrue(os.path.isdir(os.path.join(agent.carpeta_del_issue(self.cfg, 176), ".git")))
        self.assertFalse(os.path.exists(self.cfg.shared_repo_dir))  # ya no se trabaja en el clon compartido
        self.assertEqual(self.cfg.repo_dir, agent.carpeta_del_issue(self.cfg, 176))

    def test_siembra_desde_el_clon_compartido_sin_bajar_de_github(self):
        self.runp.stop()
        try:
            viejo = self.cfg.shared_repo_dir
            os.makedirs(viejo, exist_ok=True)
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=viejo, check=True)
            subprocess.run(["git", "-C", viejo, "-c", "user.name=t", "-c", "user.email=t@t",
                            "commit", "-q", "--allow-empty", "-m", "base"], check=True)
            agent.usar_carpeta_del_issue(self.cfg, 195)
            agent.ensure_clone(self.cfg)
            destino = agent.carpeta_del_issue(self.cfg, 195)
            self.assertTrue(os.path.isdir(os.path.join(destino, ".git")))
            a = subprocess.run(["git", "-C", viejo, "rev-parse", "HEAD"], text=True, capture_output=True).stdout
            b = subprocess.run(["git", "-C", destino, "rev-parse", "HEAD"], text=True, capture_output=True).stdout
            self.assertEqual(a, b)
            # El clon del issue es independiente: su .git es una carpeta propia.
            self.assertFalse(os.path.islink(os.path.join(destino, ".git")))
        finally:
            self.runp.start()




class TestLimpiezaSimbolosSinUso(Base):
    """NB: el chequeo de alcance ya no fuerza a cablear simbolos muertos; por defecto los borra (caso #287, 450226b)."""

    _repo = TestFeedbackTitoRonda3._repo
    _escribir_y_commitear = TestFeedbackTitoRonda3._escribir_y_commitear
    _init_git_repo_with_origin = TestFeedbackTitoRonda3._init_git_repo_with_origin

    BASE_FF = ("package featureflags\n\ntype Config struct {\n\tMusic bool\n}\n\nvar active Config\n\n"
               "func Enabled(id string) bool { return active.Music }\n")
    BASE_MUSIC = ('package main\n\nimport "x/pkg/game/featureflags"\n\nfunc initMusic() {\n'
                  '\tif !featureflags.Enabled("audio.music") {\n\t\treturn\n\t}\n}\n\nfunc main() { initMusic() }\n')
    # Estado tipo 8a1c679: TracksForScene (y su helper y campos nuevos) sin uso; initMusic usa MusicEnabled.
    PR_FF = ("package featureflags\n\nimport \"strings\"\n\ntype Config struct {\n\tMusic  bool\n\tScene  string\n\tTracks []string\n}\n\n"
             "var active Config\n\nfunc Enabled(id string) bool { return active.Music }\n\n"
             "func MusicEnabled() bool { return active.Music }\n\n"
             "func TracksForScene(scene string) []string { return active.tracksForScene(scene) }\n\n"
             "func (c Config) tracksForScene(scene string) []string {\n\tif !c.MusicEnabled() {\n\t\treturn nil\n\t}\n"
             "\treturn append(c.Tracks, strings.TrimSpace(c.Scene))\n}\n")
    PR_TEST = ("package featureflags\n\nimport \"testing\"\n\nfunc TestTracksForScene(t *testing.T) {\n\t_ = TracksForScene(\"menu\")\n}\n\n"
               "func TestEnabled(t *testing.T) {\n\t_ = Enabled(\"x\")\n}\n")
    PR_MUSIC = ('package main\n\nimport "x/pkg/game/featureflags"\n\nfunc initMusic() {\n'
                '\tif !featureflags.MusicEnabled() {\n\t\treturn\n\t}\n}\n\nfunc main() { initMusic() }\n')

    def _armar(self):
        repo = self._repo({"go.mod": "module x\n\ngo 1.22\n",
                           "pkg/game/featureflags/featureflags.go": self.BASE_FF,
                           "cmd/client/music.go": self.BASE_MUSIC})
        self._escribir_y_commitear(repo, {"pkg/game/featureflags/featureflags.go": self.PR_FF,
                                         "pkg/game/featureflags/featureflags_test.go": self.PR_TEST,
                                         "cmd/client/music.go": self.PR_MUSIC})
        return repo

    def _leer(self, repo, rel):
        with open(os.path.join(repo, rel), encoding="utf-8") as f:
            return f.read()

    def test_borra_simbolo_nuevo_sin_uso_con_helpers_campos_tests_e_imports(self):
        self.runp.stop()
        try:
            repo = self._armar()
            sueltos = agent.chequear_alcance_go(self.cfg)
            self.assertEqual([s["name"] for s in sueltos], ["TracksForScene"])
            res = agent.limpieza.borrar_simbolos_nuevos_sin_uso(self.cfg, sueltos)
            ff = self._leer(repo, "pkg/game/featureflags/featureflags.go")
            self.assertNotIn("TracksForScene", ff)
            self.assertNotIn("tracksForScene", ff)
            self.assertNotIn("Scene", ff)
            self.assertNotIn("Tracks []", ff)
            self.assertNotIn("strings", ff)  # import que quedo sin uso
            self.assertIn("func MusicEnabled()", ff)  # lo usa initMusic: se queda
            tests = self._leer(repo, "pkg/game/featureflags/featureflags_test.go")
            self.assertNotIn("TestTracksForScene", tests)
            self.assertIn("TestEnabled", tests)
            # El camino que funcionaba no se toca.
            self.assertEqual(self._leer(repo, "cmd/client/music.go"), self.PR_MUSIC)
            self.assertIn("TestTracksForScene (pkg/game/featureflags/featureflags_test.go)", res["tests"])
            subprocess.run(["git", "-C", repo, "commit", "-qam", "limpieza"], check=True)
            self.assertEqual(agent.chequear_alcance_go(self.cfg), [])
            vet = subprocess.run(["go", "vet", "./..."], cwd=repo, capture_output=True, text=True)
            self.assertEqual(vet.returncode, 0, vet.stderr)
        finally:
            self.runp.start()

    def test_no_borra_codigo_que_existia_en_la_base(self):
        self.runp.stop()
        try:
            repo = self._armar()
            # Pedimos borrar Enabled, que existe en la base: no debe tocarlo.
            agent.limpieza.borrar_simbolos_nuevos_sin_uso(self.cfg, [{"name": "Enabled", "file": "x"}])
            self.assertIn("func Enabled(", self._leer(repo, "pkg/game/featureflags/featureflags.go"))
        finally:
            self.runp.start()

    def test_intencion_por_defecto_borrar_y_cablear_solo_si_lo_piden(self):
        sep = agent.limpieza.separar_por_intencion
        sueltos = [{"name": "TracksForScene", "file": "f.go"}, {"name": "NuevoHelper", "file": "f.go"}]
        issue = {"title": "enhancement(audio): flags", "body": "Agregar flags de musica."}
        borrar, cablear = sep(sueltos, issue, ["Borrar Roster.Music, Item.Scene, TracksForScene (Config y paquete)"])
        self.assertEqual([s["name"] for s in borrar], ["TracksForScene", "NuevoHelper"])
        self.assertEqual(cablear, [])
        # Solo nombrarlo no alcanza.
        borrar, cablear = sep(sueltos, {"body": "TracksForScene filtra temas"}, [])
        self.assertEqual(cablear, [])
        # Pedir usarlo si.
        borrar, cablear = sep(sueltos, issue, ["cablear TracksForScene en initMusic"])
        self.assertEqual([s["name"] for s in cablear], ["TracksForScene"])
        borrar, cablear = sep(sueltos, {"body": "initMusic debe usar TracksForScene"}, [])
        self.assertEqual([s["name"] for s in cablear], ["TracksForScene"])
        # Negacion: no usar.
        borrar, cablear = sep(sueltos, {"body": "no usar TracksForScene"}, [])
        self.assertEqual(cablear, [])

    def test_detecta_llamada_previa_reemplazada(self):
        L = agent.limpieza
        base = {"cmd/client/music.go": 'package main\n\nfunc initMusic() {\n\t_ = featureflags.Enabled("audio.music")\n}\n'}
        antes = {"cmd/client/music.go": 'package main\n\nfunc initMusic() {\n\t_ = featureflags.Enabled("audio.music")\n}\n'}
        despues = {"cmd/client/music.go": 'package main\n\nfunc initMusic() {\n\t_ = featureflags.TracksForScene("menu")\n}\n'}
        self.assertEqual(L.llamadas_previas_perdidas(antes, despues, base), ["initMusic ya no llama a Enabled"])
        self.assertEqual(L.llamadas_previas_perdidas(antes, antes, base), [])

    def test_prompts_de_limpieza_y_cableado(self):
        it = issue(195, ["audio"], title="enhancement(audio): flags")
        d = agent.prompts.build_delete_unused_prompt(self.cfg, it, [{"name": "TracksForScene", "file": "f.go"}], [])
        self.assertIn("DELETE", d)
        self.assertIn("Do NOT make existing code call it", d)
        w = agent.prompts.build_wiring_prompt(self.cfg, it, [{"name": "TracksForScene", "file": "f.go"}], [])
        self.assertIn("NEVER replace", w)
        self.assertIn("TracksForScene", w)


    def _run(self, decisions=None):
        it = issue(195, ["agente", "audio"], title="enhancement(audio): flags")
        it["body"] = "Agregar flags de musica."
        run = agent.etapas.Run(self.cfg, it, {}, {"branch": "agente/195-flags", "issue": 195}, dry_run=True, resume=False,
                               decisions=decisions or [])
        run.branch = "agente/195-flags"
        return run

    def test_etapa_borra_y_commitea_refactor_sin_llamar_a_aider(self):
        self.runp.stop()
        try:
            repo = self._armar()
            run = self._run()
            with mock.patch.object(agent.verificacion, "verificar", return_value=(True, "$ go test ./... ok")), \
                 mock.patch.object(agent.aider, "implementar") as aid:
                quedan = agent.etapas.limpiar_simbolos_sin_uso(run)
            self.assertEqual(quedan, [])
            aid.assert_not_called()
            log = subprocess.run(["git", "-C", repo, "log", "--format=%s"], capture_output=True, text=True).stdout
            self.assertIn("refactor: eliminar simbolos sin uso", log)
            self.assertNotIn("cableado de simbolos", log)
            self.assertNotIn("TracksForScene", self._leer(repo, "pkg/game/featureflags/featureflags.go"))
            self.assertIn("featureflags.MusicEnabled()", self._leer(repo, "cmd/client/music.go"))
        finally:
            self.runp.start()

    def test_etapa_deshace_si_la_verificacion_falla(self):
        self.runp.stop()
        try:
            repo = self._armar()
            antes = self._leer(repo, "pkg/game/featureflags/featureflags.go")
            run = self._run()
            with mock.patch.object(agent.verificacion, "verificar", return_value=(False, "$ go test ./... FAIL")), \
                 mock.patch.object(agent.aider, "implementar") as aid:
                agent.etapas.limpiar_simbolos_sin_uso(run)
            # Aider de prueba no cambia nada: al final el arbol vuelve al estado previo y queda limpio.
            self.assertEqual(self._leer(repo, "pkg/game/featureflags/featureflags.go"), antes)
            self.assertEqual(subprocess.run(["git", "-C", repo, "status", "--porcelain"], capture_output=True, text=True).stdout, "")
            self.assertIsNone(run.failure)
        finally:
            self.runp.start()

    def test_etapa_cablea_solo_si_una_decision_lo_pide(self):
        self.runp.stop()
        try:
            self._armar()
            run = self._run(decisions=["cablear TracksForScene en initMusic"])
            with mock.patch.object(agent.verificacion, "verificar", return_value=(True, "")), \
                 mock.patch.object(agent.aider, "implementar") as aid:
                agent.etapas.limpiar_simbolos_sin_uso(run)
            self.assertEqual(aid.call_count, 1)
            self.assertIn("NEVER replace", aid.call_args[0][2])
        finally:
            self.runp.start()


class RedisFalso:
    """Cliente Redis minimo en memoria: misma interfaz que ClienteUpstash.comando."""

    def __init__(self):
        self.datos = {}

    def comando(self, *args):
        args = [str(a) for a in args]
        op = args[0].upper()
        if op == "RPUSH":
            self.datos.setdefault(args[1], []).append(args[2])
            return len(self.datos[args[1]])
        if op == "LRANGE":
            return list(self.datos.get(args[1], []))
        if op == "LREM":
            lista = self.datos.get(args[1], [])
            if args[3] in lista:
                lista.remove(args[3])
                return 1
            return 0
        if op == "SADD":
            self.datos.setdefault(args[1], set()).add(args[2])
            return 1
        if op == "SMEMBERS":
            return sorted(self.datos.get(args[1], set()))
        if op == "GET":
            return self.datos.get(args[1])
        if op == "INCR":
            self.datos[args[1]] = str(int(self.datos.get(args[1]) or 0) + 1)
            return int(self.datos[args[1]])
        if op == "DECR":
            self.datos[args[1]] = str(int(self.datos.get(args[1]) or 0) - 1)
            return int(self.datos[args[1]])
        if op == "SET":
            self.datos[args[1]] = args[2]
            return "OK"
        if op == "DEL":
            return 1 if self.datos.pop(args[1], None) is not None else 0
        if op == "RPOP":
            lista = self.datos.get(args[1], [])
            return lista.pop() if lista else None
        raise AssertionError(f"comando no simulado: {op}")


def entrada_cola(issue=185, pr=291, sha="179adb8", decisiones=None, creado="2026-12-27T10:00:00-03:00",
                 aprobado=False):
    d = {"issue": issue, "pr": pr, "sha_revisado": sha,
         "decisiones": decisiones or ["usar assets/audio/music"],
         "autor": "tito", "creado": creado}
    if aprobado:
        d["aprobado_samuel"] = True
    return json.dumps(d, ensure_ascii=False)


class ColaHelpers:
    def setUp(self):
        super().setUp()
        from guachiman_agent import cola_decisiones
        self.cola = cola_decisiones
        self.redis = RedisFalso()
        self.cfg.upstash_url = "https://ejemplo.upstash.io"
        self.cfg.upstash_token = "token-de-prueba"
        self.cfg.max_rondas_auto = 3
        self.world.issues = [issue(185, ["agente", "agente:pr-abierto"], title="ci: check de audio")]
        self.world.open_prs = [{"number": 291, "url": "https://github.com/los-lloroncitos/guachiman9/pull/291",
                                "headRefName": "agente/185-check-audio", "isDraft": False}]
        self.world.remote_branch = True
        self.world.pr_state = "OPEN"
        self.world.head = "179adb8fffffffffffffffffffffffffffffffff"
        original = self.world.gh

        def gh(cmd, _orig=original):
            a = cmd[1:]
            if a[:2] == ["pr", "view"] and "headRefOid" in " ".join(a):
                self.world.calls.append(list(cmd))
                return cp(cmd, 0, json.dumps({"state": self.world.pr_state, "headRefOid": self.world.head, "number": 291}))
            return _orig(cmd)
        self.world.gh = gh

    def encolar(self, **kw):
        self.redis.comando("RPUSH", "g9:decisiones:185", entrada_cola(**kw))
        self.redis.comando("SADD", "g9:decisiones:indice", "185")

    def pendientes(self):
        return self.redis.comando("LRANGE", "g9:decisiones:185", "0", "-1")

    def correr_polling(self):
        with mock.patch.object(self.cola, "cliente_desde_config", return_value=self.redis):
            agent.run_cycle(self.cfg, polling=True)

class TestColaDecisiones(ColaHelpers, Base):
    def test_entrada_valida_corre_como_decision_y_sale_de_la_cola(self):
        self.encolar()
        self.correr_polling()
        self.assertEqual(self.pendientes(), [])
        self.assertEqual(self.redis.comando("GET", "g9:rondas:291"), "1")
        # Continuo el PR existente en vez de abrir uno nuevo, igual que --issue 185 --decision.
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        edits = self.world.gh_calls("pr", "edit")
        self.assertTrue(edits, "tenia que actualizar el PR existente")
        runs = [f for f in os.listdir(self.cfg.runs_dir) if f.startswith("issue-185-")]
        self.assertEqual(len(runs), 1)
        with open(os.path.join(self.cfg.runs_dir, runs[0]), encoding="utf-8") as f:
            md = f.read()
        self.assertIn("cola de decisiones de tito", md)
        self.assertIn("ronda automática 1; tope blando 3, tope duro 6", md)

    def test_sha_viejo_se_descarta_sin_correr(self):
        self.encolar(sha="0000000")
        self.correr_polling()
        self.assertEqual(self.pendientes(), [])
        self.assertIsNone(self.redis.comando("GET", "g9:rondas:291"))
        self.assertEqual(self.world.aider_calls, 0)
        descartes = self.redis.comando("LRANGE", "g9:descartes", "0", "-1")
        self.assertEqual(len(descartes), 1)
        self.assertIn("SHA viejo", descartes[0])

    def historial(self, *cantidades):
        for i, c in enumerate(cantidades, 1):
            self.redis.comando("RPUSH", "g9:rondas_hist:291", json.dumps(
                {"ronda": i, "decisiones": c, "sha_revisado": f"aaa{i}000", "creado": f"2026-12-27T0{i}:00:00-03:00"}))

    def fallo_puesto(self):
        return bool([c for c in self.world.gh_calls("issue", "edit") if "agente:fallo" in c])

    def logs_cola(self, fn):
        logs = []
        with mock.patch.object(self.cola, "log", side_effect=lambda cfg, msg: logs.append(msg)):
            fn()
        return logs

    def test_tope_blando_sin_progreso_pausa_sin_fallar(self):
        # 3 rondas hechas: la proxima seria la 4, pasada el blando. Sin historial no hay progreso: se pausa.
        self.encolar()
        self.redis.datos["g9:rondas:291"] = "3"
        self.correr_polling()
        self.assertEqual(self.world.aider_calls, 0)
        self.assertEqual(self.redis.comando("GET", "g9:rondas:291"), "3")
        self.assertFalse(self.fallo_puesto(), "la pausa no pone agente:fallo")
        self.assertEqual(len(self.pendientes()), 1, "la entrada queda esperando")
        self.assertEqual(self.redis.comando("LRANGE", "g9:descartes", "0", "-1"), [])
        pausas = [f for f in os.listdir(self.cfg.runs_dir) if f.startswith("pausa-cola-")]
        self.assertEqual(len(pausas), 1)
        with open(os.path.join(self.cfg.runs_dir, pausas[0]), encoding="utf-8") as f:
            self.assertIn("espera OK de Samuel", f.read())

    def test_pausa_avisa_una_sola_vez_y_sigue_con_otros_issues(self):
        self.encolar()
        self.redis.datos["g9:rondas:291"] = "3"
        self.world.issues.append(issue(10, ["agente"]))
        logs = self.logs_cola(self.correr_polling)
        self.assertEqual(sum("pausado: ronda 4 supera el tope blando sin progreso; espera OK de Samuel" in m
                             for m in logs), 1)
        # El ciclo siguio y tomo el issue nuevo.
        self.assertTrue(self.world.gh_calls("pr", "create"))
        logs2 = self.logs_cola(self.correr_polling)
        self.assertFalse(any("pausado:" in m for m in logs2), "no repite el aviso en cada ciclo")
        self.assertEqual(len(self.pendientes()), 1)

    def test_pasado_el_blando_con_progreso_corre_sola(self):
        self.encolar(decisiones=["a", "b"])
        self.redis.datos["g9:rondas:291"] = "3"
        self.historial(5, 4, 3)
        self.correr_polling()
        self.assertEqual(self.pendientes(), [])
        self.assertEqual(self.redis.comando("GET", "g9:rondas:291"), "4")
        hist = self.redis.comando("LRANGE", "g9:rondas_hist:291", "0", "-1")
        self.assertEqual(json.loads(hist[-1])["decisiones"], 2)
        self.assertEqual(json.loads(hist[-1])["ronda"], 4)

    def test_pasado_el_blando_con_mismas_decisiones_se_pausa(self):
        self.encolar(decisiones=["a", "b", "c"])
        self.redis.datos["g9:rondas:291"] = "4"
        self.historial(5, 4, 3, 3)
        self.correr_polling()
        self.assertEqual(len(self.pendientes()), 1)
        self.assertEqual(self.world.aider_calls, 0)
        self.assertFalse(self.fallo_puesto())

    def test_pasado_el_blando_con_ok_de_samuel_corre(self):
        self.encolar(decisiones=["a", "b", "c"], aprobado=True)
        self.redis.datos["g9:rondas:291"] = "3"
        self.historial(5, 4, 3)
        self.correr_polling()
        self.assertEqual(self.pendientes(), [])
        self.assertEqual(self.redis.comando("GET", "g9:rondas:291"), "4")

    def test_tope_duro_marca_agente_fallo_aunque_haya_ok(self):
        self.encolar(decisiones=["a"], aprobado=True)
        self.redis.datos["g9:rondas:291"] = "6"
        self.historial(6, 5, 4, 3, 3, 2)
        self.correr_polling()
        self.assertEqual(self.world.aider_calls, 0)
        self.assertEqual(self.redis.comando("GET", "g9:rondas:291"), "6")
        self.assertTrue(self.fallo_puesto(), "tenia que poner agente:fallo")
        self.assertEqual(self.pendientes(), [])
        descartes = self.redis.comando("LRANGE", "g9:descartes", "0", "-1")
        self.assertIn("tope duro", descartes[0])

    def test_ronda_6_es_la_ultima_permitida(self):
        self.encolar(decisiones=["a"], aprobado=True)
        self.redis.datos["g9:rondas:291"] = "5"
        self.correr_polling()
        self.assertEqual(self.redis.comando("GET", "g9:rondas:291"), "6")
        self.assertEqual(self.pendientes(), [])

    def test_regla_decidir_ronda(self):
        d = self.cola.decidir_ronda
        self.assertEqual(d(3, 3, 6, 9, 1, False), "auto")
        self.assertEqual(d(4, 3, 6, 2, 3, False), "auto_progreso")
        self.assertEqual(d(4, 3, 6, 3, 3, False), "pausa")
        self.assertEqual(d(5, 3, 6, 4, None, False), "pausa")
        self.assertEqual(d(6, 3, 6, 4, 4, True), "auto_aprobado")
        self.assertEqual(d(7, 3, 6, 1, 5, True), "tope_duro")

    def test_historial_ignora_la_misma_entrada_retomada(self):
        hist = [{"ronda": 3, "decisiones": 4, "sha_revisado": "bbb0000", "creado": "x"},
                {"ronda": 4, "decisiones": 2, "sha_revisado": "179adb8", "creado": "y"}]
        self.assertEqual(self.cola.decisiones_ronda_anterior(hist, {"sha_revisado": "179adb8ff", "creado": "y"}), 4)
        self.assertEqual(self.cola.decisiones_ronda_anterior(hist, {"sha_revisado": "ccc0000", "creado": "z"}), 2)
        self.assertIsNone(self.cola.decisiones_ronda_anterior([], {}))

    def test_sin_credenciales_no_rompe_y_sigue_el_ciclo(self):
        self.cfg.upstash_url = ""
        self.cfg.upstash_token = ""
        self.world.issues = [issue(10, ["agente"])]
        self.world.open_prs = []
        logs = []
        orig = agent.config.log

        def cap(cfg, msg):
            logs.append(msg)
        with mock.patch.object(self.cola, "log", side_effect=cap):
            agent.run_cycle(self.cfg, polling=True)
        self.assertTrue(any("cola de decisiones desactivada" in m for m in logs))
        # El ciclo normal siguio: tomo el issue nuevo.
        self.assertTrue(self.world.gh_calls("pr", "create"))

    def test_corrida_manual_no_toca_la_cola(self):
        self.encolar()
        with mock.patch.object(self.cola, "cliente_desde_config", return_value=self.redis):
            agent.run_cycle(self.cfg, only=185, decisions=["manual"])
        self.assertEqual(len(self.pendientes()), 1)



class TestPasosMecanicos(unittest.TestCase):
    """Pasos mecanicos (borrar, ejecutable, cuerpo-pr) con un repo git real y gh simulado."""

    def setUp(self):
        from guachiman_agent import mecanicos
        self.m = mecanicos
        self.tmp = tempfile.TemporaryDirectory()
        self.envp = mock.patch.dict(os.environ, {"DATA_DIR": self.tmp.name, "AGENT_MODEL": "openai/test"})
        self.envp.start()
        self.cfg = agent.Config()
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(os.path.join(self.repo, "scripts"))
        os.makedirs(os.path.join(self.repo, "cmd"))
        self.cfg.repo_dir = self.repo
        self.git("init", "-q", "-b", "agente/185-x")
        self.git("config", "user.email", "t@t")
        self.git("config", "user.name", "t")
        with open(os.path.join(self.repo, "scripts", "check-audio.sh"), "w") as f:
            f.write("#!/bin/sh\necho ok\n")
        with open(os.path.join(self.repo, "cmd", "audio_size_test.go"), "w") as f:
            f.write("package audio\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def tearDown(self):
        self.envp.stop()
        self.tmp.cleanup()

    def git(self, *a):
        return subprocess.run(["git", *a], cwd=self.repo, capture_output=True, text=True, check=True).stdout

    def test_clasifica_prefijos_y_texto_libre(self):
        mec, libres = self.m.separar_decisiones([
            "borrar: cmd/audio_size_test.go",
            "ejecutable: scripts/check-audio.sh",
            "cuerpo-pr: ## Cómo probarlo\\ntexto",
            "Borrar cmd/audio_size_test.go: duplica los topes del script.",
            "Dejar scripts/check-audio.sh ejecutable en git con: git update-index --chmod=+x scripts/check-audio.sh",
            "Dejar scripts/check-audio.sh ejecutable (chmod +x)",
            "Contar solo archivos de audio (*.ogg, *.mp3)",
            "Borrar el comentario viejo del README",
        ])
        self.assertEqual([p["tipo"] for p in mec], ["borrar", "ejecutable", "cuerpo-pr", "borrar", "ejecutable"])
        self.assertEqual(mec[3]["valor"], "cmd/audio_size_test.go")
        self.assertEqual(mec[4]["valor"], "scripts/check-audio.sh")
        self.assertEqual(libres, ["Dejar scripts/check-audio.sh ejecutable (chmod +x)",
                                  "Contar solo archivos de audio (*.ogg, *.mp3)",
                                  "Borrar el comentario viejo del README"])
        self.assertEqual(self.m.cuerpo_pedido(mec), "## Cómo probarlo\\ntexto")

    def test_borrar_archivo(self):
        ok, detalle = self.m.paso_borrar(self.cfg, "cmd/audio_size_test.go", False)
        self.assertTrue(ok, detalle)
        self.assertFalse(os.path.exists(os.path.join(self.repo, "cmd", "audio_size_test.go")))
        self.assertNotIn("cmd/audio_size_test.go", self.git("ls-files"))

    def test_ejecutable_queda_100755(self):
        ok, detalle = self.m.paso_ejecutable(self.cfg, "scripts/check-audio.sh", False)
        self.assertTrue(ok, detalle)
        self.assertTrue(self.git("ls-files", "--stage", "scripts/check-audio.sh").startswith("100755"))

    def test_ruta_invalida_falla(self):
        for ruta in ("../fuera.txt", "/etc/passwd", ".git/config"):
            ok, detalle = self.m.paso_borrar(self.cfg, ruta, False)
            self.assertFalse(ok, ruta)
        ok, detalle = self.m.paso_ejecutable(self.cfg, "scripts/no-existe.sh", False)
        self.assertFalse(ok)
        self.assertIn("no existe", detalle)

    def test_cuerpo_pr_usa_body_file_y_conserva_closes(self):
        llamadas = []
        cuerpos = []

        def fake_ok(cfg, args, what, timeout=90):
            llamadas.append(args)
            with open(args[args.index("--body-file") + 1], encoding="utf-8") as f:
                cuerpos.append(f.read())
            return True
        with mock.patch.object(agent.github, "gh_ok", side_effect=fake_ok):
            ok, detalle = self.m.aplicar_cuerpo_pr(self.cfg, {"number": 291}, "## Cómo probarlo\\nEvidencia", 185, False)
        self.assertTrue(ok, detalle)
        self.assertEqual(llamadas[0][:3], ["pr", "edit", "291"])
        self.assertIn("--body-file", llamadas[0])
        self.assertIn("Evidencia", cuerpos[0])
        self.assertIn("Closes #185", cuerpos[0])

    def test_pipeline_pasos_mecanicos_sin_aider_y_cuerpo(self):
        # Integracion: continuar un PR existente solo con decisiones mecanicas.
        pass



class TestTopesRondasConfig(unittest.TestCase):
    """Lectura de los topes blando/duro desde el entorno, con compatibilidad hacia atras."""

    def cfg_con(self, **env):
        base = {k: v for k, v in os.environ.items()
                if k not in ("AGENT_RONDAS_BLANDO", "AGENT_RONDAS_DURO", "AGENT_MAX_RONDAS_AUTO")}
        base.update(env)
        with mock.patch.dict(os.environ, base, clear=True):
            return agent.Config()

    def test_por_defecto_blando_3_duro_6(self):
        c = self.cfg_con()
        self.assertEqual((c.rondas_blando, c.rondas_duro), (3, 6))

    def test_variable_vieja_es_el_tope_blando(self):
        c = self.cfg_con(AGENT_MAX_RONDAS_AUTO="4")
        self.assertEqual((c.rondas_blando, c.rondas_duro), (4, 6))

    def test_blando_nuevo_gana_a_la_variable_vieja(self):
        c = self.cfg_con(AGENT_MAX_RONDAS_AUTO="4", AGENT_RONDAS_BLANDO="2", AGENT_RONDAS_DURO="5")
        self.assertEqual((c.rondas_blando, c.rondas_duro), (2, 5))

    def test_duro_nunca_queda_debajo_del_blando(self):
        c = self.cfg_con(AGENT_RONDAS_BLANDO="8", AGENT_RONDAS_DURO="6")
        self.assertEqual((c.rondas_blando, c.rondas_duro), (8, 8))


class TestEncolarDecisiones(unittest.TestCase):
    """tools/encolar_decisiones.py con Upstash simulado: pronostico de la ronda y --aprobado-samuel."""

    def setUp(self):
        import importlib.util
        ruta = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "encolar_decisiones.py")
        spec = importlib.util.spec_from_file_location("encolar_decisiones", ruta)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.datos = {}
        self.tool.leer_secretos = lambda path: {"UPSTASH_REDIS_REST_URL": "https://x", "UPSTASH_REDIS_REST_TOKEN": "t"}

        def comando(url, token, *args):
            a = [str(x) for x in args]
            op = a[0]
            if op == "RPUSH":
                self.datos.setdefault(a[1], []).append(a[2]); return 1
            if op == "LRANGE":
                return list(self.datos.get(a[1], []))
            if op == "SADD":
                return 1
            if op == "LLEN":
                return len(self.datos.get(a[1], []))
            if op == "GET":
                return self.datos.get(a[1])
            raise AssertionError(op)
        self.tool.comando = comando

    def correr(self, *argv):
        import contextlib
        import io
        salida = io.StringIO()
        with contextlib.redirect_stdout(salida):
            rc = self.tool.main(["--issue", "203", "--pr", "292", "--sha", "80a9fc5", *argv])
        self.assertEqual(rc, 0)
        return salida.getvalue()

    def test_pronostico_dentro_del_blando(self):
        out = self.correr("--decision", "a")
        self.assertIn("ronda automatica 1", out)
        self.assertIn("corre sola", out)

    def test_pronostico_pausa_y_aprobado(self):
        self.datos["g9:rondas:292"] = "3"
        out = self.correr("--decision", "a", "--decision", "b")
        self.assertIn("ronda automatica 4", out)
        self.assertIn("se PAUSA", out)
        out = self.correr("--decision", "a", "--decision", "b", "--aprobado-samuel")
        self.assertIn("OK de Samuel", out)
        ultima = json.loads(self.datos["g9:decisiones:203"][-1])
        self.assertTrue(ultima["aprobado_samuel"])

    def test_pronostico_progreso_y_tope_duro(self):
        self.datos["g9:rondas:292"] = "3"
        self.datos["g9:rondas_hist:292"] = [json.dumps({"ronda": 3, "decisiones": 5, "sha_revisado": "111aaaa", "creado": "c"})]
        self.assertIn("por progreso", self.correr("--decision", "a"))
        self.datos["g9:rondas:292"] = "6"
        self.assertIn("tope duro", self.correr("--decision", "a"))

    def test_ver_muestra_historial(self):
        self.datos["g9:rondas_hist:292"] = [json.dumps({"ronda": 1, "decisiones": 5, "sha_revisado": "bd43c6d", "creado": "c"})]
        out = self.correr("--ver")
        self.assertIn("historial de rondas del PR #292", out)
        self.assertIn("ronda 1: 5 decision(es)", out)


# ---------------------------------------------------------------- r13: terminar PRs solo

def _png_rgb(path, w, h, pixel):
    """Escribe un PNG RGB de 8 bits; pixel(x, y) devuelve (r, g, b)."""
    import struct, zlib
    filas = b"".join(b"\x00" + b"".join(bytes(pixel(x, y)) for x in range(w)) for y in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    data = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(filas)) + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(data)


class TestDiffMinimo(unittest.TestCase):
    def test_restaura_hunk_de_solo_espacios_y_conserva_cambios_reales(self):
        from guachiman_agent.diff_minimo import quitar_hunks_cosmeticos
        base = "var a bool\nvar b bool\n\nvar carModelMinY float32         // fondo\n\nfunc f() {\n}\n"
        actual = "var a bool\nvar b bool\n\n\nvar carModelMinY float32 // fondo\n\nfunc f() {\n\tx()\n}\n"
        limpio, n = quitar_hunks_cosmeticos(base, actual)
        self.assertEqual(n, 1)
        self.assertIn("var carModelMinY float32         // fondo", limpio)
        self.assertNotIn("\n\n\nvar carModelMinY", limpio)
        self.assertIn("\tx()", limpio)

    def test_no_toca_cambios_de_codigo(self):
        from guachiman_agent.diff_minimo import quitar_hunks_cosmeticos, hunk_solo_espacios
        base = "a := 1\n"
        actual = "a := 2\n"
        limpio, n = quitar_hunks_cosmeticos(base, actual)
        self.assertEqual((limpio, n), (actual, 0))
        self.assertFalse(hunk_solo_espacios(["a := 1\n"], ["a := 2\n"]))
        self.assertTrue(hunk_solo_espacios(["\n", "x  y\n"], ["x y\n"]))


ESCENARIOS = {
    "kill-feed": "Kill feed arriba a la derecha",
    "steer-notice": "Aviso de DIRECCIÓN INVERTIDA abajo al centro",
    "invert-tags": "Línea de controles con Invertir dirección",
    "pause-defaults": "Menú de pausa",
}


class TestEleccionEscenarios(unittest.TestCase):
    def test_elige_escenario_agregado_por_el_diff(self):
        from guachiman_agent.capturas import elegir_escenarios
        diff = ('+++ b/cmd/client/screens/hudshot.go\n@@ -451,6 +451,12 @@\n'
                '+\t{\n+\t\tName: "steer-notice",\n+\t\tDesc: "Aviso",\n')
        elegidos, _ = elegir_escenarios(diff, ESCENARIOS, set(ESCENARIOS) - {"steer-notice"},
                                        {"title": "aviso"}, [])
        self.assertEqual(elegidos, ["steer-notice"])

    def test_sin_escenario_en_el_diff_usa_parecido_al_issue(self):
        from guachiman_agent.capturas import elegir_escenarios
        elegidos, motivo = elegir_escenarios(
            "+++ b/cmd/client/screens/killfeed.go\n+\tdrawKillFeed()\n", ESCENARIOS, set(ESCENARIOS),
            {"title": "fix: kill feed tapado"}, ["cmd/client/screens/killfeed.go"], maximo=1)
        self.assertEqual(elegidos, ["kill-feed"])
        self.assertIn("parecidos", motivo)

    def test_respeta_el_maximo(self):
        from guachiman_agent.capturas import elegir_escenarios
        diff = "".join(f'+++ b/cmd/client/screens/hudshot.go\n+\t\tName: "{n}",\n'
                       for n in ["kill-feed", "steer-notice", "invert-tags", "pause-defaults"])
        elegidos, _ = elegir_escenarios(diff, ESCENARIOS, set(), {"title": "x"}, [], maximo=3)
        self.assertEqual(len(elegidos), 3)


class TestControlCapturas(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _img(self, nombre, marca):
        from guachiman_agent.capturas import leer_png
        p = os.path.join(self.tmp.name, nombre)
        # Fondo gris; si marca > 0, un rectangulo claro de marca x 20 pixeles (el "aviso").
        _png_rgb(p, 80, 40, lambda x, y: (250, 250, 250) if (marca and 10 <= x < 10 + marca and 25 <= y < 35) else (90, 80, 70))
        return leer_png(p)

    def test_lector_png_coincide_con_los_pixeles(self):
        img = self._img("a.png", 10)
        self.assertEqual(img[0:2], (80, 40))
        self.assertEqual(img[2][(27 * 80 + 12) * 3:(27 * 80 + 12) * 3 + 3], bytes((250, 250, 250)))

    def test_escenario_nuevo_que_no_muestra_nada_falla(self):
        from guachiman_agent.capturas import revisar_captura
        base = {"hud": self._img("base.png", 0)}
        roto = self._img("roto.png", 0)
        res = revisar_captura("steer-notice", roto, None, base, 50)
        self.assertFalse(res["ok"])
        self.assertIn("no muestra el cambio", res["motivo"])

    def test_escenario_nuevo_con_el_aviso_pasa(self):
        from guachiman_agent.capturas import revisar_captura
        base = {"hud": self._img("base.png", 0)}
        bien = self._img("bien.png", 10)
        self.assertTrue(revisar_captura("steer-notice", bien, None, base, 50)["ok"])

    def test_escenario_existente_igual_a_la_base_falla(self):
        from guachiman_agent.capturas import revisar_captura
        base = self._img("base.png", 10)
        igual = self._img("igual.png", 10)
        self.assertFalse(revisar_captura("kill-feed", igual, base, {}, 50)["ok"])
        distinto = self._img("dist.png", 30)
        self.assertTrue(revisar_captura("kill-feed", distinto, base, {}, 50)["ok"])


class TestDecisionListo(unittest.TestCase):
    def test_verde_sin_pendientes_sale_de_borrador(self):
        from guachiman_agent.terminar import decidir_listo
        self.assertTrue(decidir_listo("success", [])[0])

    def test_pendientes_o_ci_no_verde_queda_en_borrador(self):
        from guachiman_agent.terminar import decidir_listo
        ok, motivo = decidir_listo("success", ["cambio visual: la captura no muestra el cambio"])
        self.assertFalse(ok)
        self.assertIn("no muestra el cambio", motivo)
        self.assertFalse(decidir_listo("failure", [])[0])
        self.assertIn("rojo", decidir_listo("failure", [])[1])
        self.assertFalse(decidir_listo("timeout", [])[0])
        self.assertFalse(decidir_listo("pending", [])[0])

    def test_reemplaza_seccion_capturas(self):
        from guachiman_agent.terminar import reemplazar_seccion_capturas
        body = "## Capturas / clip\nPendiente de capturas\n\n## Assets\nSin assets nuevos.\n"
        nuevo = reemplazar_seccion_capturas(body, "![x](url)")
        self.assertIn("![x](url)", nuevo)
        self.assertNotIn("Pendiente de capturas", nuevo)
        self.assertIn("## Assets", nuevo)


class TestRunTimeout(unittest.TestCase):
    """Si un comando se pasa de tiempo, run() lo mata y devuelve 124 en vez de explotar."""

    def test_timeout_mata_el_proceso_y_devuelve_124(self):
        # Bug real (#294): faltaba `import signal` y el agente moria con NameError al cortar el comando.
        res = agent.config.run(["sleep", "5"], timeout=0.5)
        self.assertEqual(res.returncode, 124)
        self.assertIn("timeout", res.stderr)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- r13.2: rondas de decisiones sin cambios

class TestRondaSinCambios(ColaHelpers, Base):
    # Reusa los ayudantes de la cola sin heredar sus tests.
    encolar = TestColaDecisiones.encolar
    pendientes = TestColaDecisiones.pendientes
    correr_polling = TestColaDecisiones.correr_polling
    logs_cola = TestColaDecisiones.logs_cola

    """PR #295: Aider contesto con prosa, sin bloques de edicion, y la ronda se dio por buena."""

    def setUp(self):
        ColaHelpers.setUp(self)
        # El PR ya tiene commits propios: antes eso hacia que "hubo cambios" fuera verdadero.
        self.world.committed = True
        self.world.aider_changes = False
        self.world.aider_fix_changes = False

    def prompts_aider(self):
        textos = []
        for c in self.world.calls:
            if c[0] == "aider":
                with open(c[c.index("--message-file") + 1], encoding="utf-8") as f:
                    textos.append(f.read())
        return textos

    def logs_agente(self):
        partes = []
        for f in sorted(os.listdir(self.cfg.logs_dir)):
            if f.startswith("agente-") and f.endswith(".log"):
                with open(os.path.join(self.cfg.logs_dir, f), encoding="utf-8") as fh:
                    partes.append(fh.read())
        return "\n".join(partes)

    def test_reintenta_una_vez_pidiendo_bloques_de_edicion(self):
        self.encolar(decisiones=["arreglar la ficha", "agregar el deslizamiento"])
        self.correr_polling()
        prompts_vistos = self.prompts_aider()
        self.assertEqual(len(prompts_vistos), 2, "tenia que reintentar UNA vez")
        self.assertNotIn("SEARCH/REPLACE edit blocks", prompts_vistos[0])
        self.assertIn("SEARCH/REPLACE edit blocks", prompts_vistos[1])
        self.assertIn("arreglar la ficha", prompts_vistos[1], "el reintento conserva las decisiones")

    def test_reintento_que_edita_sigue_normal(self):
        self.world.aider_fix_changes = True  # el reintento si edita
        self.encolar()
        self.correr_polling()
        self.assertEqual(self.world.aider_calls, 2)
        self.assertEqual(self.pendientes(), [], "la ronda aplico cambios: la entrada sale de la cola")
        self.assertEqual(self.redis.comando("GET", "g9:rondas:291"), "1")
        self.assertTrue(self.world.git_calls("push"))

    def test_segundo_intento_sin_cambios_deja_la_entrada_y_no_cuenta_la_ronda(self):
        self.encolar()
        self.correr_polling()
        self.assertEqual(len(self.pendientes()), 1, "las decisiones quedan pendientes")
        self.assertIn(self.redis.comando("GET", "g9:rondas:291"), (None, "0"), "la ronda no cuenta")
        self.assertEqual(self.redis.comando("LRANGE", "g9:rondas_hist:291", "0", "-1"), [])
        self.assertEqual(self.world.git_calls("push"), [], "no se pushea")
        self.assertEqual(self.world.gh_calls("pr", "edit"), [], "no se toca el PR")
        agregados = [" ".join(c) for c in self.world.gh_calls("issue", "edit")]
        self.assertFalse(any("--add-label agente:fallo" in e for e in agregados), "la primera vez no pone agente:fallo")
        self.assertEqual(self.world.gh_calls("pr", "ready"), [])
        runs = [f for f in os.listdir(self.cfg.runs_dir) if f.startswith("issue-185-")]
        self.assertEqual(len(runs), 1)
        with open(os.path.join(self.cfg.runs_dir, runs[0]), encoding="utf-8") as f:
            md = f.read()
        self.assertIn("decisiones_sin_cambios", md)
        self.assertIn("sin aplicar", md)
        self.assertEqual(agent.load_checkpoint(self.cfg, 185)["status"], "decisiones_sin_cambios")
        self.assertIn("queda en la cola para reintentar", self.logs_agente())

    def test_dos_corridas_vacias_pausan_la_entrada_y_avisan_una_vez(self):
        self.encolar()
        self.correr_polling()   # corrida vacia 1
        self.correr_polling()   # corrida vacia 2: pausa
        self.assertEqual(len(self.pendientes()), 1)
        pausas = [f for f in os.listdir(self.cfg.runs_dir) if f.startswith("pausa-cola-") and "sin-cambios" in f]
        self.assertEqual(len(pausas), 1)
        llamadas = self.world.aider_calls
        logs = self.logs_cola(self.correr_polling)   # ya pausada: no vuelve a llamar a Aider
        self.assertEqual(self.world.aider_calls, llamadas)
        self.assertEqual(sum("pausado:" in m and "sin que Aider modificara" in m for m in logs), 0,
                         "el aviso de la pausa ya se dio al llegar a la segunda corrida vacia")
        self.logs_cola(self.correr_polling)
        pausas = [f for f in os.listdir(self.cfg.runs_dir) if f.startswith("pausa-cola-") and "sin-cambios" in f]
        self.assertEqual(len(pausas), 1, "no repite el reporte")
        agregados = [" ".join(c) for c in self.world.gh_calls("issue", "edit")]
        self.assertFalse(any("--add-label agente:fallo" in e for e in agregados))
        self.assertIn(self.redis.comando("GET", "g9:rondas:291"), (None, "0"))

    def test_log_usa_el_autor_de_la_entrada(self):
        self.world.aider_changes = True
        self.encolar()  # autor tito
        self.correr_polling()
        logs = self.logs_agente()
        self.assertIn("aplicando 1 decision(es) de tito", logs)
        self.assertNotIn("decision(es) de Samuel", logs)


# ---------------------------------------------------------------- r13.3: /tmp de solo lectura
class TestTemporalesDatos(Base):
    def setUp(self):
        super().setUp()
        from guachiman_agent import temporales
        self.temporales = temporales
        self.base = os.path.abspath(os.path.join(self.cfg.agent_dir, "tmp"))
        os.makedirs(os.path.join(self.cfg.repo_dir, "scripts"), exist_ok=True)

    def preparar_smoke(self):
        self.cfg.smoke_enabled = True
        script = os.path.join(self.cfg.repo_dir, "scripts", "ci-smoke.sh")
        contenido = (
            "set -euo pipefail\n"
            'mkdir -p "$1"\n'
            "RAW=$(mktemp -d)\n"
            '/tmp/gm9\n'
            '/tmp/hudshot -out "$1"\n'
            'test -n "$RAW"\n'
            'rm -rf "$RAW"\n'
        )
        with open(script, "w", encoding="utf-8") as f:
            f.write(contenido)
        return script, contenido

    def mundo_real_archivos(self, error_smoke=None):
        vistos = []
        real_run = self.real_run

        def correr(cmd, cwd=None, timeout=600, extra_env=None):
            vistos.append((list(cmd), tempfile.gettempdir()))
            if cmd[:2] == ["go", "build"] and "-o" in cmd:
                dest = cmd[cmd.index("-o") + 1]
                with open(dest, "w", encoding="utf-8") as f:
                    f.write('#!/bin/bash\necho ok > "$TMPDIR/binario-ejecutado"\n')
                os.chmod(dest, 0o755)
                return cp(cmd)
            if cmd[0] == "cp" or cmd[0] == "bash":
                if cmd[0] == "bash" and error_smoke is not None:
                    with open(os.path.join(cmd[-1] + ".tmp"), "w") as f:
                        f.write("resto")
                    return cp(cmd, 1, "", error_smoke)
                return real_run(cmd, cwd=cwd, timeout=timeout, extra_env=extra_env)
            return self.world(cmd, cwd=cwd, timeout=timeout, extra_env=extra_env)

        return correr, vistos

    real_run = staticmethod(agent.config.run)

    def run_con_archivos(self, error_smoke=None):
        correr, vistos = self.mundo_real_archivos(error_smoke)
        with mock.patch.object(agent.config, "run", side_effect=correr):
            resultado = agent.verificar(self.cfg, agent.Deadline(5))
        return resultado, vistos

    def test_verificacion_y_smoke_usan_datos_y_limpian(self):
        script, contenido = self.preparar_smoke()
        previo = ({k: os.environ.get(k) for k in ("TMPDIR", "TMP", "TEMP", "GOTMPDIR")}, tempfile.tempdir)
        (ok, out), vistos = self.run_con_archivos()
        self.assertTrue(ok, out)
        for cmd, temp in vistos:
            self.assertTrue(temp.startswith(self.base + os.sep), (cmd, temp))
            self.assertFalse(any(a in ("/tmp/guachiman9-agent-bin", "/tmp/gm9", "/tmp/hudshot", "/tmp/agent-smoke") for a in cmd))
        self.assertTrue(any(cmd[0] == "bash" for cmd, _ in vistos))
        with open(script, encoding="utf-8") as f:
            self.assertEqual(f.read(), contenido)
        self.assertEqual(os.listdir(self.base), [])
        self.assertEqual(previo, ({k: os.environ.get(k) for k in previo[0]}, tempfile.tempdir))

    def test_error_de_disco_no_pide_arreglos_al_modelo(self):
        self.world.vet_results = [1]
        self.world.vet_err = "go: creating work dir: mkdir /tmp/go-build2426395474: read-only file system"
        self.world.issues = [issue(121, ["agente"])]
        agent.run_cycle(self.cfg)
        self.assertEqual(self.world.aider_calls, 1)
        logs = ""
        if os.path.isdir(self.cfg.logs_dir):
            for nombre in os.listdir(self.cfg.logs_dir):
                if nombre.endswith(".log"):
                    with open(os.path.join(self.cfg.logs_dir, nombre), encoding="utf-8") as f:
                        logs += f.read()
        self.assertIn("no le pido cambios de codigo a Aider", logs)
        self.assertEqual(os.listdir(self.base), [])

    def test_go_test_sin_espacio_no_reintenta_como_flaky(self):
        original = self.world
        llamadas = []

        def correr(cmd, cwd=None, timeout=600, extra_env=None):
            if cmd[:2] == ["go", "test"]:
                llamadas.append(cmd)
                return cp(cmd, 1, "", "write /data/x: no space left on device")
            return original(cmd, cwd=cwd, timeout=timeout, extra_env=extra_env)

        with mock.patch.object(agent.config, "run", side_effect=correr):
            ok, out = agent.verificar(self.cfg, agent.Deadline(5))
        self.assertFalse(ok)
        self.assertEqual(len(llamadas), 1)
        self.assertIn("no space left on device", out)

    def test_smoke_fallido_compacta_errores_y_limpia(self):
        self.preparar_smoke()
        errores = "\n".join(
            f"rm: cannot remove '/tmp/tmp.x/frame_{i:06d}.png': Read-only file system" for i in range(400)
        )
        self.cfg.log_chars = 30
        (ok, out), _ = self.run_con_archivos(errores + "\n" + "x" * 100)
        self.assertFalse(ok)
        self.assertTrue(self.temporales.es_error_de_disco(out), out)
        self.assertEqual(os.listdir(self.base), [])

        self.cfg.log_chars = 6000
        (ok, out), _ = self.run_con_archivos(errores)
        self.assertFalse(ok)
        self.assertIn("399 error(es) adicional(es)", out)
        self.assertTrue(self.temporales.es_error_de_disco(out))

    def test_corte_restaura_entorno_y_limpia(self):
        previo = tempfile.tempdir
        with self.assertRaises(agent.Interrupted):
            with self.temporales.usar(self.cfg) as externo:
                with self.temporales.usar(self.cfg, prefijo="verificacion-") as interno:
                    self.assertEqual(os.path.dirname(interno), externo)
                    with tempfile.NamedTemporaryFile() as f:
                        self.assertEqual(os.path.dirname(f.name), interno)
                    raise agent.checkpoints.Interrupted(15)
        self.assertEqual(tempfile.tempdir, previo)
        self.assertEqual(os.listdir(self.base), [])

    def test_limpia_restos_de_ciclo_anterior_sin_tocar_otros_archivos(self):
        resto = os.path.join(self.base, "ciclo-anterior")
        otro = os.path.join(self.base, "conservar")
        os.makedirs(resto)
        os.makedirs(otro)
        agent.run_cycle(self.cfg)
        self.assertFalse(os.path.exists(resto))
        self.assertTrue(os.path.isdir(otro))

    def test_si_no_se_puede_crear_temporal_informa_fallo(self):
        import errno
        with mock.patch.object(self.temporales.tempfile, "mkdtemp",
                               side_effect=OSError(errno.EROFS, "Read-only file system")):
            ok, out = agent.verificar(self.cfg, agent.Deadline(5))
        self.assertFalse(ok)
        self.assertTrue(self.temporales.es_error_de_disco(out))


class TestAjustesR134(Base):
    """r13.4: issue de formato, alcance de 'Archivos probables' y puerta antes del push."""

    def _con_body(self, body):
        orig = self.world.gh

        def gh(cmd):
            if cmd[1:3] == ["issue", "view"]:
                n = int(cmd[3])
                it = next(i for i in self.world.issues if i["number"] == n)
                self.world.calls.append(list(cmd))
                return cp(cmd, 0, json.dumps({**it, "body": body, "comments": []}))
            return orig(cmd)
        return mock.patch.object(self.world, "gh", side_effect=gh)

    def logs(self):
        partes = []
        for f in sorted(os.listdir(self.cfg.logs_dir)):
            if f.startswith("agente-") and f.endswith(".log"):
                with open(os.path.join(self.cfg.logs_dir, f), encoding="utf-8") as fh:
                    partes.append(fh.read())
        return "\n".join(partes)

    # ---- 1. Issue de formato
    def test_detecta_issue_de_formato_por_label_y_por_titulo(self):
        from guachiman_agent import ajustes_r134 as a
        self.assertTrue(a.es_issue_de_formato({"title": "algo", "labels": [{"name": "agente:formato"}]}))
        self.assertTrue(a.es_issue_de_formato({"title": "algo", "labels": [{"name": "Formato"}]}))
        self.assertTrue(a.es_issue_de_formato({"title": "chore(style): ordenar imports", "labels": []}))
        self.assertTrue(a.es_issue_de_formato({"title": "Chore: pasar GOFMT en screens", "labels": []}))
        self.assertFalse(a.es_issue_de_formato({"title": "feat(ui): fondo por auto", "labels": [{"name": "agente"}]}))

    def test_issue_de_formato_conserva_cambios_de_solo_espacios(self):
        from guachiman_agent import ajustes_r134 as a
        from guachiman_agent import diff_minimo
        cfg = self.cfg
        a.marcar_issue_de_formato(cfg, {"number": 1, "title": "chore(style): gofmt", "labels": []})
        self.assertTrue(a.conservar_formato(cfg))
        with mock.patch.object(diff_minimo, "archivos_en_rama_raw", side_effect=AssertionError("no debe mirar archivos")):
            self.assertEqual(diff_minimo.limpiar_diff_minimo(cfg), [])
        self.assertEqual(agent.detectar_y_limpiar_ruido_formato(cfg, paths=["doc.txt"]), [])
        # El issue siguiente, que no es de formato, vuelve a limpiar.
        a.marcar_issue_de_formato(cfg, {"number": 2, "title": "feat: otra cosa", "labels": []})
        self.assertFalse(a.conservar_formato(cfg))

    def test_issue_de_formato_por_label_en_corrida(self):
        from guachiman_agent import ajustes_r134 as a
        self.world.issues = [issue(40, ["agente", "agente:formato"], title="chore: formato")]
        agent.run_cycle(self.cfg)
        self.assertTrue(a.conservar_formato(self.cfg))
        self.assertIn("es un issue de formato", self.logs())

    # ---- 2. Clon por issue (#287): ya cubierto por TestCandadoYCarpetaPorIssue.test_cada_issue_usa_su_propia_carpeta

    # ---- 4. Archivos probables
    def test_parsea_archivos_probables(self):
        from guachiman_agent import ajustes_r134 as a
        bt = chr(96)
        spec = ("## Objetivo\nAlgo\n\n## Archivos probables\n- " + bt + "cmd/client/screens/select_bg.go" + bt
                + "\n- cmd/client/screens/select_car.go (sale de aca)\n\n## Criterio\n- otro.go\n")
        self.assertEqual(a.parsear_archivos_probables(spec),
                         ["cmd/client/screens/select_bg.go", "cmd/client/screens/select_car.go"])
        negrita = "**Archivos probábles**\n* " + bt + "pkg/a_b.go" + bt + "\n1. pkg/c.go\n"
        self.assertEqual(a.parsear_archivos_probables(negrita), ["pkg/a_b.go", "pkg/c.go"])
        self.assertIsNone(a.parsear_archivos_probables("## Objetivo\n- x.go"))
        self.assertTrue(a.ruta_permitida("pkg/c_test.go", ["pkg/c.go"]))
        self.assertTrue(a.ruta_permitida("pkg/c.go", ["pkg/c.go"]))
        self.assertFalse(a.ruta_permitida("pkg/d_test.go", ["pkg/c.go"]))
        self.assertFalse(a.ruta_permitida("otro/c.go", ["pkg/c.go"]))

    def test_fuera_de_alcance_se_revierte_y_no_se_pushea(self):
        bt = chr(96)
        self.world.issues = [issue(41, ["agente"])]
        self.world.aider_fix_changes = False
        body = "Hacer algo\n\n## Archivos probables\n- " + bt + "pkg/permitido.go" + bt + "\n"
        with self._con_body(body):
            agent.run_cycle(self.cfg)
        self.assertEqual(self.world.git_calls("push"), [])
        self.assertEqual(self.world.gh_calls("pr", "create"), [])
        logs = self.logs()
        self.assertIn("alcance de archivos", logs)
        self.assertIn("pkg/x.go", logs)
        # Hubo un intento de arreglo que recibio el detalle del alcance.
        prompts = []
        for c in self.world.calls:
            if c[0] == "aider":
                with open(c[c.index("--message-file") + 1], encoding="utf-8") as f:
                    prompts.append(f.read())
        self.assertTrue(any("Archivos probables" in p for p in prompts[1:]))

    def test_dentro_de_alcance_publica(self):
        bt = chr(96)
        self.world.issues = [issue(42, ["agente"])]
        body = "## Archivos probables\n- " + bt + "pkg/x.go" + bt + "\n"
        with self._con_body(body):
            agent.run_cycle(self.cfg)
        self.assertEqual(len(self.world.gh_calls("pr", "create")), 1)
        self.assertTrue(self.world.git_calls("push"))

    def test_sin_seccion_no_controla_alcance(self):
        self.world.issues = [issue(43, ["agente"])]
        agent.run_cycle(self.cfg)
        self.assertIn("no tiene seccion 'Archivos probables'", self.logs())
        self.assertEqual(len(self.world.gh_calls("pr", "create")), 1)

    # ---- 3. Puerta antes del push
    def test_puerta_corre_vet_y_test_de_paquetes_tocados_antes_del_push(self):
        self.world.issues = [issue(44, ["agente"])]
        agent.run_cycle(self.cfg)
        calls = self.world.calls
        push = next(i for i, c in enumerate(calls) if c[:2] == ["git", "push"])
        vets = [i for i, c in enumerate(calls[:push]) if c[:3] == ["go", "vet", "./..."]]
        self.assertTrue(vets, "go vet ./... antes del push")
        self.assertTrue(any(c[:2] == ["go", "test"] for c in calls[:push]))

    def test_puerta_falla_en_publicar_no_pushea(self):
        # La verificacion pasa, pero el vet de la puerta final falla: no se sube nada.
        self.world.issues = [issue(45, ["agente"])]
        self.world.vet_results = [0, 1]
        self.world.aider_fix_changes = False
        agent.run_cycle(self.cfg)
        self.assertEqual(self.world.git_calls("push"), [])
        self.assertEqual(self.world.gh_calls("pr", "create"), [])

    def test_ronda_de_decisiones_con_verificacion_fallida_no_pushea(self):
        self.world.issues = [issue(195, ["agente", "agente:pr-abierto", "audio"],
                                   title="enhancement(audio): feature flags para la música")]
        self.world.open_prs = [{
            "number": 287, "url": "https://github.com/los-lloroncitos/guachiman9/pull/287",
            "headRefName": "agente/195-feature-flags-para-la-musica", "isDraft": True,
        }]
        self.world.remote_branch = True
        self.world.test_results = [1]
        agent.run_cycle(self.cfg, only=195, decisions=["cambiar algo"])
        self.assertEqual(self.world.git_calls("push"), [])

    def test_error_de_disco_en_la_puerta_no_pide_arreglos(self):
        from guachiman_agent import ajustes_r134 as a
        self.cfg.repo_dir = self.tmp.name
        with mock.patch.object(agent.config, "run", side_effect=OSError(30, "Read-only file system")):
            ok, out = a.verificar_antes_de_push(self.cfg, agent.Deadline(5))
        self.assertFalse(ok)
        self.assertIn("Read-only", out)
