"""Tests des operations ajoutees au serveur MCP : plan, agenda, projets, comptes rendus.

Chaque operation doit marcher par l'API /api/agent/, etre relayee par le
serveur MCP, et ne jamais toucher un element de l'autre espace que celui de
la cle presentee.
"""
from datetime import date, timedelta
from unittest.mock import patch

from models import day_off as day_off_model
from models import event as event_model
from models import journal, setting
from models import minutes as minutes_model
from models import person as person_model
from models import project as project_model
from models import task as task_model
from tests.base import NomaiaTestCase
from tests.test_agent import charger_serveur_mcp


class _AgentCase(NomaiaTestCase):
    """Deux projets, un par espace, et une cle par espace."""

    def setUp(self):
        super().setUp()
        self.cle_pro = setting.regenerate_agent_key("pro")
        self.cle_perso = setting.regenerate_agent_key("perso")
        self.pro = project_model.create_project("SUNDEEP EUROPA")
        self.perso = project_model.create_project("NOMAIA", space="perso")
        self.tache_pro = task_model.create_task({"title": "Paramétrer les accises", "project_id": self.pro["id"]})
        self.tache_perso = task_model.create_task({"title": "Corriger le logo", "project_id": self.perso["id"]})
        self.http = self.app.test_client()

    def _appel(self, methode, chemin, corps=None, cle=None, query=None):
        return self.http.open(
            "/api/agent" + chemin, method=methode, json=corps, query_string=query,
            headers={"Authorization": "Bearer " + (cle or self.cle_pro)},
        )


class ProjetTest(_AgentCase):
    """Un point d'avancement recu se reporte sur le projet."""

    def test_mise_a_jour_du_cadrage(self):
        person_model.create_person({"name": "Joseph Keita", "role": "Chef de projet"})
        reponse = self._appel("POST", "/projects/update", {
            "project": "SUNDEEP EUROPA", "weather": "cloudy",
            "weather_note": "Calendrier serré avant la bascule.", "go_live": "2027-01-04",
            "manager": "Joseph", "client": "Sundeep Europa", "note": "Tests pratiques des 8, 9 et 10/12 terminés.",
        })
        self.assertEqual(reponse.status_code, 200, reponse.get_json())
        fiche = reponse.get_json()
        self.assertEqual(
            (fiche["weather"], fiche["go_live"], fiche["manager"], fiche["client"]),
            ("cloudy", "2027-01-04", "Joseph Keita", "Sundeep Europa"),
        )
        self.assertIn("Tests pratiques", journal.list_for_project(self.pro["id"])[0]["content"])

        lue = self._appel("GET", "/projects/detail", query={"project": "SUNDEEP EUROPA"}).get_json()
        self.assertEqual(lue["weather_note"], "Calendrier serré avant la bascule.")

    def test_chaine_vide_efface_et_champ_omis_inchange(self):
        self._appel("POST", "/projects/update", {"project": "SUNDEEP EUROPA", "weather": "rainy", "go_live": "2027-01-04"})
        fiche = self._appel("POST", "/projects/update", {"project": "SUNDEEP EUROPA", "weather": ""}).get_json()
        self.assertEqual((fiche["weather"], fiche["go_live"]), (None, "2027-01-04"))

    def test_saisies_invalides_refusees(self):
        for corps in (
            {"project": "SUNDEEP EUROPA", "weather": "brouillard"},
            {"project": "SUNDEEP EUROPA", "go_live": "janvier 2027"},
            {"project": "SUNDEEP EUROPA", "manager": "Inconnu Total"},
            {"project": "SUNDEEP EUROPA"},
        ):
            self.assertEqual(self._appel("POST", "/projects/update", corps).status_code, 400, corps)

    def test_note_refusee_ne_modifie_rien(self):
        reponse = self._appel("POST", "/projects/update", {
            "project": "SUNDEEP EUROPA", "weather": "stormy", "note": "password: Azerty2026",
        })
        self.assertEqual(reponse.status_code, 400)
        self.assertIsNone(project_model.get_project(self.pro["id"])["weather"])

    def test_types_invalides_en_400(self):
        for corps in (
            {"project": "SUNDEEP EUROPA", "manager": 5},
            {"project": "SUNDEEP EUROPA", "note": ["x"]},
            {"project": "SUNDEEP EUROPA", "go_live": 20270104},
        ):
            self.assertEqual(self._appel("POST", "/projects/update", corps).status_code, 400, corps)
        self.assertEqual(self._appel("POST", "/events/1/cancel", ["liste"]).status_code, 400)

    def test_projet_de_l_autre_espace_invisible(self):
        reponse = self._appel("POST", "/projects/update", {"project": "SUNDEEP EUROPA", "weather": "sunny"},
                              cle=self.cle_perso)
        self.assertEqual(reponse.status_code, 400)
        self.assertIsNone(project_model.get_project(self.pro["id"])["weather"])


class TachesTest(_AgentCase):
    def test_reporter_epingler_fusionner_supprimer(self):
        report = self._appel("POST", f"/tasks/{self.tache_pro['id']}/postpone", {"deadline": "2026-12-15"})
        self.assertEqual(report.get_json()["task"]["deadline"], "2026-12-15")

        epingle = self._appel("POST", f"/tasks/{self.tache_pro['id']}/pin", {"position": "now"})
        self.assertEqual(epingle.status_code, 200)

        doublon = task_model.create_task({"title": "Paramétrer les accises", "project_id": self.pro["id"]})
        groupes = self._appel("GET", "/tasks/duplicates").get_json()
        self.assertEqual(groupes["count"], 1)
        fusion = self._appel("POST", f"/tasks/{self.tache_pro['id']}/merge", {"merge_ids": [doublon["id"]]})
        self.assertEqual(fusion.get_json()["absorbed_ids"], [doublon["id"]])
        self.assertIsNone(task_model.get_task(doublon["id"]))

        self.assertEqual(self._appel("DELETE", f"/tasks/{self.tache_pro['id']}").status_code, 200)
        self.assertIsNone(task_model.get_task(self.tache_pro["id"]))

    def test_tache_de_l_autre_espace_intouchable(self):
        tid = self.tache_perso["id"]
        self.assertEqual(self._appel("DELETE", f"/tasks/{tid}").status_code, 400)
        self.assertEqual(self._appel("POST", f"/tasks/{tid}/postpone", {"days": 2}).status_code, 400)
        self.assertEqual(
            self._appel("POST", f"/tasks/{self.tache_pro['id']}/merge", {"merge_ids": [tid]}).status_code, 400
        )
        self.assertIsNotNone(task_model.get_task(tid))


class AgendaTest(_AgentCase):
    def test_lecture_du_jour(self):
        for chemin in ("/plan", "/events", "/free-slots", "/days-off", "/risks"):
            self.assertEqual(self._appel("GET", chemin).status_code, 200, chemin)

    def test_creneaux_libres_selon_l_espace_de_la_cle(self):
        setting.set_value("perso_hours_enabled", "1")
        setting.set_value("perso_start", "19:00")
        setting.set_value("perso_end", "22:00")
        jour = (date.today() + timedelta(days=1)).isoformat()
        perso = self._appel("GET", "/free-slots", query={"date": jour}, cle=self.cle_perso).get_json()
        self.assertEqual([(c["start"], c["end"]) for c in perso["slots"]], [("19:00", "22:00")])
        pro = self._appel("GET", "/free-slots", query={"date": jour}).get_json()
        self.assertNotIn("19:00", [c["start"] for c in pro["slots"]])

    def test_creer_puis_annuler_un_evenement(self):
        jour = (date.today() + timedelta(days=1)).isoformat()
        cree = self._appel("POST", "/events", {
            "title": "Formation pratique Sundeep", "starts_at": f"{jour} 09:00", "duration_min": 120,
            "project": "SUNDEEP EUROPA",
        })
        self.assertEqual(cree.status_code, 201, cree.get_json())
        eid = cree.get_json()["event"]["id"]
        self.assertEqual(event_model.get_event(eid)["space"], "pro")
        self.assertIn(eid, [e["id"] for e in self._appel("GET", "/events", query={"date": jour}).get_json()["events"]])

        self.assertEqual(self._appel("POST", f"/events/{eid}/cancel", {}, cle=self.cle_perso).status_code, 400)
        self.assertEqual(self._appel("POST", f"/events/{eid}/cancel", {}).get_json()["deleted"], True)

    def test_conges(self):
        cree = self._appel("POST", "/days-off", {"title": "Congés", "start_day": "2026-12-24", "end_day": "2026-12-26"})
        self.assertEqual(cree.status_code, 201)
        did = cree.get_json()["day_off"]["id"]
        self.assertEqual(self._appel("DELETE", f"/days-off/{did}").status_code, 200)
        self.assertIsNone(day_off_model.get_day_off(did))


class ContactsEtComptesRendusTest(_AgentCase):
    def test_fiche_et_attente(self):
        person_model.create_person({"name": "Joseph Keita", "project_id": self.pro["id"]})
        attente = self._appel("POST", "/waiting", {"person": "Joseph", "subject": "Liste des immobilisations"})
        wid = attente.get_json()["waiting"]["id"]
        corrigee = self._appel("PATCH", f"/waiting/{wid}", {"due": "2026-12-16"})
        self.assertEqual(corrigee.get_json()["waiting"]["due"], "2026-12-16")
        fiche = self._appel("GET", "/people/detail", query={"name": "Joseph"}).get_json()
        self.assertEqual([a["id"] for a in fiche["they_owe"]], [wid])
        # L'attente est de l'espace pro : la cle perso ne la voit ni ne la clot.
        self.assertEqual(self._appel("POST", f"/waiting/{wid}/resolve", {}, cle=self.cle_perso).status_code, 400)

    def test_elements_de_compte_rendu(self):
        cr = minutes_model.create({"title": "Tests achats", "held_on": "2026-12-08", "project_id": self.pro["id"]})
        action = minutes_model.add_item(cr["id"], {"type": "action", "text": "Remise en montant fixe"})
        decision = minutes_model.add_item(cr["id"], {"type": "decision", "text": "Marche en double du 21 au 31/12"})

        modifie = self._appel("PATCH", f"/minutes/items/{action['id']}", {"due": "2026-12-15"})
        self.assertEqual(modifie.get_json()["minutes"]["items"][0]["due"], "2026-12-15")

        tache = self._appel("POST", f"/minutes/items/{action['id']}/convert").get_json()["task"]
        self.assertEqual((tache["project"], tache["deadline"]), ("SUNDEEP EUROPA", "2026-12-15"))
        self.assertEqual(self._appel("POST", f"/minutes/items/{action['id']}/convert").status_code, 400)

        registre = self._appel("POST", f"/minutes/items/{decision['id']}/convert").get_json()["register"]
        self.assertEqual(registre["kind"], "decision")

        self.assertEqual(
            self._appel("PATCH", f"/minutes/items/{decision['id']}", {"delete": True}, cle=self.cle_perso).status_code,
            400,
        )
        self._appel("PATCH", f"/minutes/items/{decision['id']}", {"delete": "false", "text": "Marche en double"})
        self.assertIsNotNone(minutes_model.get_item(decision["id"]))
        self._appel("PATCH", f"/minutes/items/{decision['id']}", {"delete": True})
        self.assertIsNone(minutes_model.get_item(decision["id"]))


class RelaisMcpTest(NomaiaTestCase):
    """Chaque nouvel outil MCP appelle la bonne route."""

    def test_outils_relayes(self):
        mcp = charger_serveur_mcp()
        cas = [
            ("nomaia_get_project", {"project": "X"}, ("GET", "/projects/detail"), {"query": {"project": "X"}}),
            ("nomaia_update_project", {"project": "X", "weather": "cloudy"}, ("POST", "/projects/update"),
             {"payload": {"project": "X", "weather": "cloudy"}}),
            ("nomaia_get_person", {"name": "Jo"}, ("GET", "/people/detail"), {"query": {"name": "Jo"}}),
            ("nomaia_update_waiting", {"waiting_id": 4, "due": ""}, ("PATCH", "/waiting/4"), {"payload": {"due": ""}}),
            ("nomaia_get_plan", {}, ("GET", "/plan"), {"query": {"date": None}}),
            ("nomaia_list_events", {"days": 7}, ("GET", "/events"), {"query": {"date": None, "days": 7}}),
            ("nomaia_find_free_slots", {}, ("GET", "/free-slots"), {"query": {"date": None, "min_minutes": None}}),
            ("nomaia_get_risks", {}, ("GET", "/risks"), {}),
            ("nomaia_create_event", {"title": "T", "starts_at": "2026-12-15 09:00"}, ("POST", "/events"),
             {"payload": {"title": "T", "starts_at": "2026-12-15 09:00"}}),
            ("nomaia_cancel_event", {"event_id": 2, "day": "all"}, ("POST", "/events/2/cancel"), {"payload": {"day": "all"}}),
            ("nomaia_list_days_off", {}, ("GET", "/days-off"), {"query": {"date": None, "days": None}}),
            ("nomaia_create_day_off", {"title": "C", "start_day": "2026-12-24"}, ("POST", "/days-off"),
             {"payload": {"title": "C", "start_day": "2026-12-24"}}),
            ("nomaia_delete_day_off", {"day_off_id": 5}, ("DELETE", "/days-off/5"), {}),
            ("nomaia_postpone_task", {"task_id": 1, "days": 2}, ("POST", "/tasks/1/postpone"), {"payload": {"days": 2}}),
            ("nomaia_pin_task", {"task_id": 1}, ("POST", "/tasks/1/pin"), {"payload": {}}),
            ("nomaia_find_duplicates", {}, ("GET", "/tasks/duplicates"), {"query": {"project": None, "threshold": None}}),
            ("nomaia_merge_tasks", {"keep_id": 1, "merge_ids": [2]}, ("POST", "/tasks/1/merge"), {"payload": {"merge_ids": [2]}}),
            ("nomaia_delete_task", {"task_id": 3}, ("DELETE", "/tasks/3"), {}),
            ("nomaia_update_minutes_item", {"item_id": 6, "delete": True}, ("PATCH", "/minutes/items/6"),
             {"payload": {"delete": True}}),
            ("nomaia_convert_minutes_item", {"item_id": 6}, ("POST", "/minutes/items/6/convert"), {"payload": {}}),
        ]
        for nom, arguments, attendu, kwargs in cas:
            with patch.object(mcp, "call_nomaia", return_value={}) as appel:
                reponse = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": nom, "arguments": arguments}})
            self.assertNotIn("error", reponse, nom)
            appel.assert_called_once_with(*attendu, **kwargs)
        self.assertIn("nomaia_update_project", mcp.INSTRUCTIONS)
        noms = [outil["name"] for outil in mcp.TOOLS]
        self.assertEqual(len(noms), len(set(noms)))
