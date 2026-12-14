"""Tests du plan du jour : capacite, marge, ordre des etapes."""
import unittest
from datetime import date, datetime, timedelta

from models import capture as capture_model
from models import setting
from models import task as task_model
from services import planner
from tests.base import NomaiaTestCase

TODAY = date(2026, 9, 16)


class PlanTest(NomaiaTestCase):
    """Le plan doit remplir la journee sans jamais la depasser."""

    def setUp(self):
        super().setUp()
        setting.set_value("work_start", "08:00")
        setting.set_value("work_end", "18:00")
        setting.set_value("lunch_start", "12:00")
        setting.set_value("lunch_end", "13:00")
        setting.set_value("plan_buffer_pct", "0")
        setting.set_value("plan_horizon_days", "3")

    def test_capacite_exclut_la_pause_dejeuner(self):
        plan = planner.build_plan(TODAY)
        self.assertEqual(plan["capacity_min"], 9 * 60)

    def test_la_marge_allonge_les_creneaux(self):
        task_model.create_task({"title": "Tache", "estimate_min": 60})
        sans_marge = planner.build_plan(TODAY)["slots"][0]["duration_min"]

        setting.set_value("plan_buffer_pct", "20")
        avec_marge = planner.build_plan(TODAY)["slots"][0]["duration_min"]

        self.assertEqual(sans_marge, 60)
        self.assertEqual(avec_marge, 72)

    def test_ce_qui_ne_rentre_pas_tombe_en_debordement(self):
        for index in range(4):
            task_model.create_task({"title": f"Bloc {index}", "estimate_min": 240})

        plan = planner.build_plan(TODAY)
        self.assertLessEqual(plan["planned_min"], plan["capacity_min"])
        self.assertTrue(plan["overflow"])

    def test_une_tache_hors_horizon_n_est_pas_planifiee(self):
        lointaine = (TODAY + timedelta(days=30)).isoformat()
        task_model.create_task({"title": "Plus tard", "deadline": lointaine})

        plan = planner.build_plan(TODAY)
        self.assertEqual(plan["slots"], [])
        self.assertEqual(plan["overflow"], [])

    def test_les_etapes_d_une_capture_gardent_leur_ordre(self):
        # L'IA emet les etapes dans l'ordre logique : corriger ne doit jamais
        # passer avant reproduire, meme si son score est plus eleve.
        capture = capture_model.create_capture(raw_text="bug a corriger")
        premiere = task_model.create_task(
            {"title": "Reproduire", "estimate_min": 120, "priority": 4,
             "capture_id": capture["id"]}
        )
        seconde = task_model.create_task(
            {"title": "Corriger", "estimate_min": 60, "priority": 1,
             "capture_id": capture["id"]}
        )

        ordre = [creneau["task"]["id"] for creneau in planner.build_plan(TODAY)["slots"]]
        self.assertEqual(ordre.index(premiere["id"]) < ordre.index(seconde["id"]), True)

    def test_une_tache_terminee_disparait_du_plan(self):
        tache = task_model.create_task({"title": "Deja faite", "estimate_min": 60})
        task_model.toggle_task(tache["id"])

        self.assertEqual(planner.build_plan(TODAY)["slots"], [])

    def test_charge_exprimee_en_pourcentage(self):
        task_model.create_task({"title": "Demi-journee", "estimate_min": 270})

        plan = planner.build_plan(TODAY)
        self.assertEqual(plan["load_pct"], 50)


class PrevisionnelTest(NomaiaTestCase):
    """Capacite fixe, prevu = fait + reste, recalage sur maintenant, pauses."""

    def setUp(self):
        super().setUp()
        for cle, valeur in (("work_start", "08:00"), ("work_end", "18:00"), ("lunch_start", "12:00"),
                            ("lunch_end", "13:00"), ("plan_buffer_pct", "0"), ("plan_horizon_days", "3")):
            setting.set_value(cle, valeur)

    def _at(self, hour, minute=0):
        return datetime(TODAY.year, TODAY.month, TODAY.day, hour, minute)

    def test_les_pauses_reduisent_la_capacite(self):
        setting.set_value("work_breaks", "10:00-10:15, 16:00-16:15")
        plan = planner.build_plan(TODAY)
        self.assertEqual(plan["capacity_min"], 9 * 60 - 30)
        self.assertEqual(planner.free_slots(TODAY, 0)[0]["end"], "10:00")

    def test_cocher_ne_fait_pas_baisser_le_prevu(self):
        faite = task_model.create_task({"title": "A", "estimate_min": 60})
        task_model.create_task({"title": "B", "estimate_min": 60})
        avant = planner.build_plan(TODAY, now=self._at(9))
        self.assertEqual((avant["forecast_min"], avant["done_min"]), (120, 0))

        self.complete_task(faite["id"], 50, done_at=f"{TODAY.isoformat()} 09:30:00")
        apres = planner.build_plan(TODAY, now=self._at(10))
        self.assertEqual((apres["forecast_min"], apres["done_min"], apres["planned_min"]), (120, 60, 60))
        self.assertEqual(apres["capacity_min"], avant["capacity_min"])

    def test_le_fait_du_jour_consomme_la_capacite(self):
        # Journee pleine de taches : cocher l'une ne doit pas en faire entrer une autre.
        for index in range(12):
            task_model.create_task({"title": f"Bloc {index}", "estimate_min": 60})
        avant = planner.build_plan(TODAY, now=self._at(7))
        premiere = avant["slots"][0]["task"]
        self.complete_task(premiere["id"], 60, done_at=f"{TODAY.isoformat()} 09:00:00")
        apres = planner.build_plan(TODAY, now=self._at(9))
        self.assertEqual(apres["forecast_min"], avant["forecast_min"])
        self.assertLessEqual(apres["forecast_min"], apres["capacity_min"])

    def test_le_reste_se_recale_sur_maintenant(self):
        task_model.create_task({"title": "Longue", "estimate_min": 120})
        plan = planner.build_plan(TODAY, now=self._at(14, 30))
        self.assertEqual(plan["slots"][0]["start"], "14:30")
        self.assertEqual(plan["free_left_min"], 210)
        self.assertEqual(plan["behind_min"], 0)

    def test_ce_qui_ne_tient_plus_est_signale_sans_quitter_le_prevu(self):
        task_model.create_task({"title": "Longue", "estimate_min": 120})
        plan = planner.build_plan(TODAY, now=self._at(17))
        slot = plan["slots"][0]
        self.assertTrue(slot["behind"])
        self.assertIsNone(slot["start"])
        self.assertEqual((plan["forecast_min"], plan["behind_min"]), (120, 120))

    def test_une_longue_tache_ne_pousse_pas_les_suivantes_hors_delai(self):
        # 16:30 : 90 min libres jusqu'a 18 h. Longue (100) ne tient pas, Courte (30) si.
        task_model.create_task({"title": "Longue", "estimate_min": 100, "priority": 1})
        task_model.create_task({"title": "Courte", "estimate_min": 30, "priority": 4})
        plan = planner.build_plan(TODAY, now=self._at(16, 30))
        par_titre = {slot["task"]["title"]: slot for slot in plan["slots"]}
        self.assertTrue(par_titre["Longue"]["behind"])
        self.assertEqual(par_titre["Courte"]["start"], "16:30")
        self.assertEqual(plan["behind_min"], 100)

    def test_marge_isolee_dans_le_prevu(self):
        setting.set_value("plan_buffer_pct", "20")
        task_model.create_task({"title": "Tache", "estimate_min": 100})
        plan = planner.build_plan(TODAY)
        self.assertEqual((plan["forecast_min"], plan["buffer_min"]), (120, 20))

    def test_format_des_pauses(self):
        self.assertEqual(planner.normalize_breaks("16:00-16:15,10:00-10:15"), "10:00-10:15, 16:00-16:15")
        self.assertEqual(planner.normalize_breaks(""), "")
        with self.assertRaises(ValueError):
            planner.normalize_breaks("10h-10h15")
        with self.assertRaises(ValueError):
            planner.normalize_breaks("11:00-10:00")

    def test_reglage_des_pauses_par_l_api(self):
        client = self.client()
        ok = client.patch("/api/plan/settings", json={"work_breaks": "16:00-16:15, 10:00-10:15"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["work_breaks"], "10:00-10:15, 16:00-16:15")
        self.assertEqual(client.patch("/api/plan/settings", json={"work_breaks": "pause"}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
