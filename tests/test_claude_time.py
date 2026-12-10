"""Temps des sessions Claude compte par le hook de fin de tour."""
import importlib.util
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import config
from models import get_db, setting
from services import agent
from tests.base import NomaiaTestCase
from tests.test_agent import charger_serveur_mcp


def charger_hook():
    """Importe integrations/claude_time_hook.py comme module, sans le lancer."""
    chemin = Path(config.RESOURCE_DIR) / "integrations" / "claude_time_hook.py"
    spec = importlib.util.spec_from_file_location("claude_time_hook", chemin)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


T0 = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)


def _ts(minutes):
    """Horodatage de transcription, minutes apres T0."""
    return (T0 + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def prompt(minutes, text="fais ceci"):
    return {"type": "user", "timestamp": _ts(minutes), "message": {"role": "user", "content": text}}


def tool_use(minutes, name, payload, use_id="u1"):
    return {"type": "assistant", "timestamp": _ts(minutes), "message": {"content": [
        {"type": "tool_use", "id": use_id, "name": "mcp__nomaia__" + name, "input": payload}]}}


def tool_result(minutes, use_id, data):
    return {"type": "user", "timestamp": _ts(minutes), "message": {"content": [
        {"type": "tool_result", "tool_use_id": use_id, "content": [{"type": "text", "text": json.dumps(data)}]}]}}


def answer(minutes):
    return {"type": "assistant", "timestamp": _ts(minutes), "message": {"content": [{"type": "text", "text": "fait"}]}}


class LogTurnTest(NomaiaTestCase):
    """services.agent.log_turn : tour, ecart sous le seuil, pause, reliquat."""

    def setUp(self):
        super().setUp()
        self.task_id = get_db().execute("INSERT INTO task (title) VALUES ('Coder')").lastrowid
        get_db().commit()

    def _tracked(self):
        return get_db().execute(
            "SELECT COALESCE(SUM(duration_min), 0) FROM session WHERE task_id = ?", (self.task_id,)
        ).fetchone()[0]

    def test_tour_et_ecart_sous_le_seuil(self):
        resultat = agent.log_turn(self.task_id, work_s=600, gap_s=1200)
        self.assertEqual((resultat["minutes"], resultat["carry_s"]), (30, 0))
        self.assertEqual(self._tracked(), 30)

    def test_ecart_au_dela_du_seuil_est_une_pause(self):
        setting.set_value("claude_gap_max_min", "30")
        resultat = agent.log_turn(self.task_id, work_s=600, gap_s=3 * 3600)
        self.assertEqual(resultat["minutes"], 15)  # 10 min de tour + 5 min de pause

    def test_reliquat_rendu_puis_reutilise(self):
        premier = agent.log_turn(self.task_id, work_s=40)
        self.assertEqual((premier["minutes"], premier["carry_s"]), (0, 40))
        second = agent.log_turn(self.task_id, work_s=30, carry_s=premier["carry_s"])
        self.assertEqual((second["minutes"], second["carry_s"]), (1, 10))
        self.assertEqual(self._tracked(), 1)

    def test_valeurs_invalides_refusees(self):
        with self.assertRaises(agent.AgentError):
            agent.log_turn(self.task_id, work_s="beaucoup")

    def test_mode_auto_apres_un_tour(self):
        self.assertFalse(agent.time_mode()["auto"])
        agent.log_turn(self.task_id, work_s=60)
        self.assertTrue(agent.time_mode()["auto"])
        dans_un_mois = datetime.now() + timedelta(days=30)
        self.assertFalse(agent.time_mode(now=dans_un_mois)["auto"])

    def test_mode_auto_propre_a_l_espace_de_la_cle(self):
        cle_pro = setting.regenerate_agent_key("pro")
        cle_perso = setting.regenerate_agent_key("perso")
        client = self.app.test_client()
        client.post(f"/api/agent/tasks/{self.task_id}/turn", json={"work_s": 60},
                    headers={"Authorization": "Bearer " + cle_pro})
        mode = lambda cle: client.get("/api/agent/time-mode", headers={"Authorization": "Bearer " + cle}).get_json()
        self.assertTrue(mode(cle_pro)["auto"])
        self.assertFalse(mode(cle_perso)["auto"])

    def test_valeur_infinie_refusee(self):
        with self.assertRaises(agent.AgentError):
            agent.log_turn(self.task_id, work_s="inf")

    def test_routes_protegees(self):
        cle = setting.regenerate_agent_key()
        client = self.app.test_client()
        entete = {"Authorization": "Bearer " + cle}
        reponse = client.post(f"/api/agent/tasks/{self.task_id}/turn", json={"work_s": 120}, headers=entete)
        self.assertEqual(reponse.status_code, 200)
        self.assertEqual(reponse.get_json()["minutes"], 2)
        self.assertTrue(client.get("/api/agent/time-mode", headers=entete).get_json()["auto"])
        self.assertEqual(client.post(f"/api/agent/tasks/{self.task_id}/turn", json={"work_s": 1}).status_code, 401)

    def test_seuil_reglable_et_borne(self):
        client = self.client()
        self.assertEqual(client.patch("/api/settings", json={"claude_gap_max_min": "45"}).status_code, 200)
        self.assertEqual(setting.get("claude_gap_max_min"), "45")
        self.assertEqual(client.patch("/api/settings", json={"claude_gap_max_min": "0"}).status_code, 400)


class HookTest(NomaiaTestCase):
    """integrations/claude_time_hook.py : mesure du tour d'apres la transcription."""

    def setUp(self):
        super().setUp()
        self.hook = charger_hook()

    def test_premier_tour_sans_etat(self):
        entries = [prompt(0), tool_use(1, "nomaia_get_task", {"task_id": 7}), answer(4)]
        tour = self.hook.compute_turn(entries, None, T0 + timedelta(minutes=4))
        self.assertEqual(tour, {"task_id": 7, "closed": False, "work_s": 240, "gap_s": 0})

    def test_ecart_depuis_le_tour_precedent(self):
        entries = [prompt(0), tool_use(1, "nomaia_get_task", {"task_id": 7}), answer(4), prompt(20), answer(25)]
        tour = self.hook.compute_turn(entries, T0 + timedelta(minutes=4), T0 + timedelta(minutes=25))
        self.assertEqual(tour, {"task_id": 7, "closed": False, "work_s": 300, "gap_s": 960})

    def test_tache_creee_lue_dans_le_retour(self):
        entries = [prompt(0), tool_use(1, "nomaia_create_task", {"title": "X"}, "c1"),
                   tool_result(1, "c1", {"created": {"id": 42}}), answer(3)]
        self.assertEqual(self.hook.compute_turn(entries, None, T0 + timedelta(minutes=3))["task_id"], 42)

    def test_retour_d_outil_ne_lance_pas_de_tour(self):
        entries = [prompt(0), tool_use(1, "nomaia_create_task", {"title": "X"}, "c1"),
                   tool_result(2, "c1", {"created": {"id": 42}}), answer(3)]
        # Etat pose a la minute 1 : le retour d'outil de la minute 2 n'est pas un nouveau tour.
        self.assertIsNone(self.hook.compute_turn(entries, T0 + timedelta(minutes=1), T0 + timedelta(minutes=3)))

    def test_minutes_declarees_a_la_main_deduites(self):
        entries = [prompt(0), tool_use(5, "nomaia_log_work", {"task_id": 7, "minutes": 4, "summary": "x"}), answer(10)]
        tour = self.hook.compute_turn(entries, None, T0 + timedelta(minutes=10))
        self.assertEqual(tour["work_s"], 360)

    def test_declaration_refusee_ou_autre_tache_non_deduite(self):
        entries = [prompt(0), tool_use(1, "nomaia_get_task", {"task_id": 7}),
                   tool_use(2, "nomaia_log_work", {"task_id": 7, "minutes": 3, "summary": "x"}, "l1"),
                   {"type": "user", "timestamp": _ts(2), "message": {"content": [
                       {"type": "tool_result", "tool_use_id": "l1", "is_error": True, "content": "refus"}]}},
                   tool_use(3, "nomaia_log_work", {"task_id": 8, "minutes": 2, "summary": "x"}, "l2"),
                   tool_use(4, "nomaia_get_task", {"task_id": 7}, "g2"), answer(10)]
        self.assertEqual(self.hook.compute_turn(entries, None, T0 + timedelta(minutes=10))["work_s"], 600)

    def test_tache_close_avant_le_tour_n_est_plus_active(self):
        entries = [prompt(0), tool_use(1, "nomaia_update_task", {"task_id": 7, "status": "done"}), answer(2),
                   prompt(10), answer(12)]
        tour = self.hook.compute_turn(entries, T0 + timedelta(minutes=2), T0 + timedelta(minutes=12))
        self.assertIsNone(tour["task_id"])
        # Le tour qui la clot, lui, compte sur elle.
        self.assertEqual(self.hook.compute_turn(entries[:3], None, T0 + timedelta(minutes=2))["task_id"], 7)

    def test_handle_met_de_cote_sans_tache_puis_rattache(self):
        dossier = Path(tempfile.mkdtemp(prefix="nomaia-hook-"))
        transcript = dossier / "session.jsonl"
        envois = []

        def envoi(task_id, work_s, gap_s, carry_s):
            envois.append((task_id, work_s, gap_s, carry_s))
            return {"minutes": (work_s + gap_s) // 60, "carry_s": 15}

        def ecrire(entries):
            transcript.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")

        evenement = {"session_id": "s-1", "transcript_path": str(transcript)}
        with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(dossier)}):
            ecrire([prompt(0), answer(3)])
            etat = self.hook.handle(evenement, now=T0 + timedelta(minutes=3), send=envoi)
            self.assertEqual((etat["pending_work_s"], envois), (180, []))

            ecrire([prompt(0), answer(3), prompt(10), tool_use(11, "nomaia_get_task", {"task_id": 9}), answer(15)])
            etat = self.hook.handle(evenement, now=T0 + timedelta(minutes=15), send=envoi)
        self.assertEqual(envois, [(9, 300 + 180, 420, 0)])
        self.assertEqual((etat["pending_work_s"], etat["carry_s"]), (0, 15))

    def test_handle_garde_le_travail_si_nomaia_arrete(self):
        dossier = Path(tempfile.mkdtemp(prefix="nomaia-hook-"))
        transcript = dossier / "session.jsonl"
        transcript.write_text("\n".join(json.dumps(e) for e in [
            prompt(0), tool_use(1, "nomaia_get_task", {"task_id": 9}), answer(2)]), encoding="utf-8")

        def en_panne(*args):
            raise OSError("NOMAIA injoignable")

        with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(dossier)}):
            etat = self.hook.handle({"session_id": "s-2", "transcript_path": str(transcript)},
                                    now=T0 + timedelta(minutes=2), send=en_panne)
        self.assertEqual(etat["pending_work_s"], 120)

    def test_tour_introuvable_ne_deplace_pas_la_fin_du_tour(self):
        dossier = Path(tempfile.mkdtemp(prefix="nomaia-hook-"))
        transcript = dossier / "session.jsonl"
        transcript.write_text(json.dumps(answer(1)), encoding="utf-8")
        with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(dossier)}):
            self.assertIsNone(self.hook.handle({"session_id": "s-3", "transcript_path": str(transcript)},
                                               now=T0 + timedelta(minutes=2), send=None))
            self.assertFalse(self.hook.state_path("s-3").exists())

    def test_tache_retenue_quand_sa_designation_sort_de_la_fenetre(self):
        dossier = Path(tempfile.mkdtemp(prefix="nomaia-hook-"))
        transcript = dossier / "session.jsonl"
        envois = []

        def envoi(task_id, work_s, gap_s, carry_s):
            envois.append(task_id)
            return {"carry_s": 0}

        evenement = {"session_id": "s-4", "transcript_path": str(transcript)}
        with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(dossier)}):
            transcript.write_text("\n".join(json.dumps(e) for e in [
                prompt(0), tool_use(1, "nomaia_get_task", {"task_id": 9}), answer(2)]), encoding="utf-8")
            self.hook.handle(evenement, now=T0 + timedelta(minutes=2), send=envoi)
            # Transcription relue sans la designation (fenetre de lecture depassee).
            transcript.write_text("\n".join(json.dumps(e) for e in [prompt(5), answer(8)]), encoding="utf-8")
            self.hook.handle(evenement, now=T0 + timedelta(minutes=8), send=envoi)
        self.assertEqual(envois, [9, 9])


class ConsigneMcpTest(NomaiaTestCase):
    """Le serveur MCP adapte la regle du temps au mode annonce par NOMAIA."""

    def setUp(self):
        super().setUp()
        self.mcp = charger_serveur_mcp()

    def test_mode_auto(self):
        with patch.object(self.mcp, "call_nomaia", return_value={"auto": True}):
            consigne = self.mcp.build_instructions()
        self.assertIn("compte automatiquement", consigne)
        self.assertNotIn("{time_rule}", consigne)

    def test_nomaia_injoignable_repasse_en_manuel(self):
        with patch.object(self.mcp, "call_nomaia", side_effect=self.mcp.NomaiaUnavailable("arrete")):
            consigne = self.mcp.build_instructions()
        self.assertIn("declare le temps passe (nomaia_log_work", consigne)
