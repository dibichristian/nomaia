"""Tests du journal des retours : capture des erreurs, signalements, page et MCP.

Une erreur doit arriver au journal quel que soit son chemin (exception d'une
requete, echec journalise d'une tache de fond, erreur du navigateur), sans
doublon, sans secret, et sans jamais faire tomber l'appelant.
"""
import logging
from datetime import datetime, timedelta
from unittest.mock import patch

from flask import Blueprint

from models import feedback as feedback_model
from models import get_db, setting
from models import project as project_model
from models import task as task_model
from services import feedback as feedback_service
from services import notifications
from tests.base import NomaiaTestCase
from tests.test_agent import charger_serveur_mcp


class CaptureTest(NomaiaTestCase):
    """Erreurs captees automatiquement."""

    def setUp(self):
        super().setUp()
        panne = Blueprint("panne_test", __name__)

        @panne.get("/api/panne-test")
        def en_panne():
            raise RuntimeError("token = sk-ant-abcdefghijklmnopqrstuvwxyz0123456789")

        self.app.register_blueprint(panne)

    def test_exception_de_requete_notee_une_fois_par_cause(self):
        client = self.client()
        for _ in range(3):
            reponse = client.get("/api/panne-test")
            self.assertEqual(reponse.status_code, 500)
            self.assertIn("journal", reponse.get_json()["error"])
        entrees = feedback_model.list_feedback(kind="error")
        self.assertEqual(len(entrees), 1)
        entree = entrees[0]
        self.assertEqual((entree["source"], entree["occurrences"]), ("server", 3))
        self.assertEqual(entree["context"]["path"], "/api/panne-test")
        self.assertIn("RuntimeError", entree["title"])
        # Le secret de l'exception ne doit pas atteindre la base.
        self.assertNotIn("abcdefghijklmnop", entree["title"] + entree["detail"])

    def test_erreur_http_ordinaire_non_notee(self):
        self.assertEqual(self.client().get("/api/n-existe-pas").status_code, 404)
        self.assertEqual(feedback_model.list_feedback(), [])

    def test_erreur_journalisee_par_une_tache_de_fond(self):
        logger = logging.getLogger("nomaia.worker")
        try:
            raise ValueError("reponse illisible")
        except ValueError:
            logger.exception("Triage de la capture %s en echec", 12)
        logger.error("Triage de la capture %s en echec", 13)
        entrees = feedback_model.list_feedback(kind="error")
        self.assertEqual(len(entrees), 2)  # avec et sans exception : deux causes distinctes
        self.assertEqual({e["source"] for e in entrees}, {"background"})
        # Meme gabarit, valeurs differentes : une seule cause.
        logger.error("Triage de la capture %s en echec", 14)
        self.assertEqual(len(feedback_model.list_feedback(kind="error")), 2)

    def test_avertissement_ignore(self):
        logging.getLogger("nomaia.worker").warning("Lent")
        self.assertEqual(feedback_model.list_feedback(), [])

    def test_ecriture_du_journal_ne_leve_jamais(self):
        with patch.object(feedback_model, "_upsert", side_effect=RuntimeError("base hors service")):
            self.assertIsNone(feedback_model.record_error("x"))
            logging.getLogger("nomaia.worker").error("ne doit pas lever")

    def test_regression_apres_traitement_et_ignoree_qui_reste_ignoree(self):
        premiere = feedback_model.record_error("Panne", fingerprint="exc:X:a.py:f")
        feedback_model.set_status(premiere, "done")
        seconde = feedback_model.record_error("Panne", fingerprint="exc:X:a.py:f")
        self.assertNotEqual(premiere, seconde)
        feedback_model.set_status(seconde, "ignored")
        self.assertEqual(feedback_model.record_error("Panne", fingerprint="exc:X:a.py:f"), seconde)
        self.assertEqual(feedback_model.get(seconde)["status"], "ignored")

    def test_erreur_du_navigateur(self):
        client = self.client()
        corps = {"message": "x is undefined", "source": "/static/js/plan.js", "line": 12, "stack": "at plan.js:12"}
        for _ in range(2):
            reponse = client.post("/api/feedback/client-error", json=corps, headers=self.write_headers())
            self.assertEqual(reponse.status_code, 201)
        entree = feedback_model.list_feedback(kind="error")[0]
        self.assertEqual((entree["source"], entree["occurrences"]), ("browser", 2))
        self.assertEqual(client.post("/api/feedback/client-error", json={}, headers=self.write_headers()).status_code, 400)

    def test_cloche_signale_les_erreurs_recentes(self):
        feedback_model.record_error("Panne")
        textes = [item["text"] for item in notifications.current()]
        self.assertIn("1 erreur au journal", textes)

    def test_purge_des_entrees_closes_anciennes(self):
        ancienne = feedback_model.record_error("Vieille", fingerprint="a")
        recente = feedback_model.record_error("Recente", fingerprint="b")
        ouverte = feedback_model.record_error("Ouverte", fingerprint="c")
        feedback_model.set_status(ancienne, "done")
        feedback_model.set_status(recente, "done")
        vieux = (datetime.now() - timedelta(days=120)).strftime(feedback_model.STAMP_FORMAT)
        get_db().execute("UPDATE feedback SET resolved_at = ?, last_seen = ? WHERE id IN (?, ?)",
                         (vieux, vieux, ancienne, ouverte))
        get_db().commit()
        self.assertEqual(feedback_model.purge(), 1)
        self.assertIsNone(feedback_model.get(ancienne))
        self.assertIsNotNone(feedback_model.get(recente))
        self.assertIsNotNone(feedback_model.get(ouverte))


class InterfaceTest(NomaiaTestCase):
    """Page Journal et bouton Signaler."""

    def test_signaler_lister_traiter(self):
        client = self.client()
        reponse = client.post("/api/feedback", json={
            "kind": "suggestion", "title": "Exporter le plan en PDF", "page": "/plan",
        }, headers=self.write_headers())
        self.assertEqual(reponse.status_code, 201)
        entree = reponse.get_json()
        self.assertEqual((entree["source"], entree["context"]), ("user", {"page": "/plan"}))

        liste = client.get("/api/feedback").get_json()
        self.assertEqual(liste["counts"]["suggestion"], 1)
        self.assertEqual(liste["items"][0]["title"], "Exporter le plan en PDF")

        client.post(f"/api/feedback/{entree['id']}/status", json={"status": "done"}, headers=self.write_headers())
        self.assertEqual(client.get("/api/feedback").get_json()["items"], [])
        self.assertEqual(len(client.get("/api/feedback?status=all").get_json()["items"]), 1)

    def test_saisies_refusees(self):
        client = self.client()
        for corps in ({"kind": "error", "title": "x"}, {"kind": "bug", "title": "  "}, ["liste"]):
            self.assertEqual(client.post("/api/feedback", json=corps, headers=self.write_headers()).status_code, 400)
        entree = feedback_model.create({"kind": "bug", "title": "B"})
        reponse = client.post(f"/api/feedback/{entree['id']}/status", json={"status": "peut-etre"},
                              headers=self.write_headers())
        self.assertEqual(reponse.status_code, 400)

    def test_creer_une_tache_depuis_une_entree(self):
        projet = project_model.create_project("NOMAIA")
        entree = feedback_model.get(feedback_model.record_error("KeyError: 'x'", detail="Trace"))
        client = self.client()
        reponse = client.post(f"/api/feedback/{entree['id']}/task", json={"project_id": projet["id"]},
                              headers=self.write_headers())
        self.assertEqual(reponse.status_code, 201)
        tache = task_model.get_task(reponse.get_json()["task"]["id"])
        self.assertEqual((tache["title"], tache["project_id"]), ("Corriger : KeyError: 'x'", projet["id"]))
        self.assertEqual(feedback_model.get(entree["id"])["task_id"], tache["id"])
        deuxieme = client.post(f"/api/feedback/{entree['id']}/task", json={}, headers=self.write_headers())
        self.assertEqual(deuxieme.status_code, 400)

    def test_page_et_menu(self):
        page = self.client().get("/journal")
        self.assertEqual(page.status_code, 200)
        corps = page.get_data(as_text=True)
        self.assertIn('id="jr-list"', corps)
        self.assertIn('id="report-modal"', corps)
        self.assertIn("js/feedback.js", corps)

    def test_suggestion_de_l_autre_espace_invisible(self):
        entree = feedback_model.create({"kind": "suggestion", "title": "Idée perso"}, space="perso")
        setting.set_value("space_filter", "pro")
        client = self.client()
        self.assertEqual(client.get("/api/feedback").get_json()["items"], [])
        reponse = client.post(f"/api/feedback/{entree['id']}/status", json={"status": "done"},
                              headers=self.write_headers())
        self.assertEqual(reponse.status_code, 404)


class McpTest(NomaiaTestCase):
    """Une session Claude signale et relit le journal."""

    def test_signaler_puis_relire(self):
        client = self.app.test_client()
        h = {"Authorization": "Bearer " + setting.regenerate_agent_key("perso")}
        reponse = client.post("/api/agent/feedback", json={
            "kind": "bug", "title": "nomaia_list_events ignore days", "detail": "days=7 renvoie un jour",
        }, headers=h)
        self.assertEqual(reponse.status_code, 201)
        entree = feedback_model.get(reponse.get_json()["entry"]["id"])
        self.assertEqual((entree["source"], entree["space"]), ("claude", "perso"))

        feedback_model.record_error("Panne serveur")
        titres = {e["title"] for e in client.get("/api/agent/feedback", headers=h).get_json()["entries"]}
        self.assertEqual(titres, {"nomaia_list_events ignore days", "Panne serveur"})

        cle_pro = {"Authorization": "Bearer " + setting.regenerate_agent_key("pro")}
        titres_pro = {e["title"] for e in client.get("/api/agent/feedback", headers=cle_pro).get_json()["entries"]}
        self.assertEqual(titres_pro, {"Panne serveur"})
        self.assertEqual(
            client.post("/api/agent/feedback", json={"kind": "error", "title": "x"}, headers=h).status_code, 400
        )

    def test_outils_relayes(self):
        mcp = charger_serveur_mcp()
        cas = [
            ("nomaia_report_feedback", {"kind": "bug", "title": "T"}, ("POST", "/feedback"),
             {"payload": {"kind": "bug", "title": "T"}}),
            ("nomaia_list_feedback", {"kind": "error"}, ("GET", "/feedback"),
             {"query": {"kind": "error", "status": None}}),
        ]
        for nom, arguments, attendu, kwargs in cas:
            with patch.object(mcp, "call_nomaia", return_value={}) as appel:
                mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": nom, "arguments": arguments}})
            appel.assert_called_once_with(*attendu, **kwargs)
        self.assertIn("nomaia_report_feedback", mcp.INSTRUCTIONS)


class EmpreinteTest(NomaiaTestCase):
    def test_empreinte_sans_numero_de_ligne(self):
        try:
            raise KeyError("a")
        except KeyError:
            import sys
            record = logging.LogRecord("nomaia.x", logging.ERROR, __file__, 1, "m", (), sys.exc_info())
        self.assertEqual(feedback_service.fingerprint(record), "exc:KeyError:test_feedback.py:test_empreinte_sans_numero_de_ligne")


class DurcissementTest(NomaiaTestCase):
    """Points releves en relecture : empreinte opaque, unicite, plafond, projet de l'autre espace."""

    def test_empreinte_stockee_en_condensat(self):
        logging.getLogger("nomaia.worker").error("cle " + "sk-ant-abcdefghijklmnopqrstuvwxyz0123456789")
        brut = get_db().execute("SELECT fingerprint, title FROM feedback").fetchone()
        self.assertNotIn("abcdefghijklmnop", brut["fingerprint"] + brut["title"])
        self.assertEqual(len(brut["fingerprint"]), 32)

    def test_rouvrir_quand_une_entree_vivante_existe_refuse(self):
        ancienne = feedback_model.record_error("Panne", fingerprint="f")
        feedback_model.set_status(ancienne, "done")
        feedback_model.record_error("Panne", fingerprint="f")
        with self.assertRaises(feedback_model.FeedbackError):
            feedback_model.set_status(ancienne, "open")

    def test_plafond_des_signalements(self):
        with patch.object(feedback_model, "MAX_OPEN_REPORTS", 2):
            feedback_model.create({"kind": "bug", "title": "Un"})
            feedback_model.create({"kind": "bug", "title": "Deux"})
            with self.assertRaises(feedback_model.FeedbackError):
                feedback_model.create({"kind": "bug", "title": "Trois"})

    def test_tache_dans_un_projet_de_l_autre_espace_refusee(self):
        projet_perso = project_model.create_project("Maison", space="perso")
        entree = feedback_model.create({"kind": "bug", "title": "B"}, space="pro")
        setting.set_value("space_filter", "pro")
        reponse = self.client().post(f"/api/feedback/{entree['id']}/task", json={"project_id": projet_perso["id"]},
                                     headers=self.write_headers())
        self.assertEqual(reponse.status_code, 400)
