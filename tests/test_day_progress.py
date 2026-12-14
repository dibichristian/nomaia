"""Avancement du jour : la valeur affichee par l'anneau du logo."""
from datetime import date, timedelta
from unittest.mock import patch

from models import get_db, setting
from models import plan_day as plan_day_model
from models import task as task_model
from services import plan_history, planner
from tests.base import NomaiaTestCase


class AvancementDuJourTest(NomaiaTestCase):
    """day_progress : fait / (fait + encore planifie), marge comprise."""

    def setUp(self):
        super().setUp()
        setting.set_value("plan_buffer_pct", "0")

    def _done(self, title, estimate, day=None, space="pro"):
        """Cree une tache terminee le jour donne (aujourd'hui par defaut)."""
        jour = (day or date.today()).isoformat()
        db = get_db()
        db.execute(
            "INSERT INTO task (title, estimate_min, status, done_at, space) VALUES (?, ?, 'done', ?, ?)",
            (title, estimate, jour + " 10:00:00", space),
        )
        db.commit()

    @staticmethod
    def _fake_plans(pro_min, perso_min=0):
        """Faux build_plan : reste planifie fixe par espace, fait du jour reel.

        Ne depend ni de l'heure ni de l'agenda ; le fait du jour est compte
        comme le vrai plan (marge en pro, estimation seule en perso).
        """
        restant = {"pro": pro_min, "perso": perso_min}

        def fake(day=None, space="pro", now=None):
            fait = planner.minutes_by_space(task_model.list_done_on(date.today().isoformat()))
            return {"planned_min": restant[space], "done_min": fait[space]}

        return fake

    def _progress(self, planned_min):
        """Avancement avec un plan pro restant fixe."""
        with patch.object(planner, "build_plan", side_effect=self._fake_plans(planned_min)):
            return planner.day_progress()

    def test_journee_vide(self):
        resultat = self._progress(0)
        self.assertEqual((resultat["pct"], resultat["done_min"], resultat["planned_min"]), (0, 0, 0))
        self.assertIsNone(resultat["space"])

    def test_moitie_faite(self):
        self._done("Corriger l'export", 60)
        self.assertEqual(self._progress(60)["pct"], 50)

    def test_tout_fait(self):
        self._done("Corriger l'export", 45)
        self.assertEqual(self._progress(0)["pct"], 100)

    def test_taches_d_hier_ignorees(self):
        self._done("Vieille tache", 120, day=date.today() - timedelta(days=1))
        self.assertEqual(self._progress(60)["pct"], 0)

    def test_marge_du_plan_appliquee(self):
        setting.set_value("plan_buffer_pct", "50")
        self._done("Corriger l'export", 40)
        resultat = self._progress(60)
        self.assertEqual(resultat["done_min"], 60)
        self.assertEqual(resultat["pct"], 50)

    def test_route_protegee_et_json(self):
        # Sans horaires, l'anneau retombe sur fait / prevu.
        with patch.object(planner, "build_plan", side_effect=self._fake_plans(30)), \
                patch.object(planner, "capacity", return_value=None):
            reponse = self.client().get("/api/day/progress")
        self.assertEqual(reponse.status_code, 200)
        self.assertEqual(reponse.get_json()["planned_min"], 30)
        self.assertEqual(self.app.test_client().get("/api/day/progress").status_code, 401)


class AvancementParEspaceEtParJourTest(NomaiaTestCase):
    """day_progress selon l'espace affiche et pour un jour passe."""

    def setUp(self):
        super().setUp()
        setting.set_value("plan_buffer_pct", "0")
        self.yesterday = date.today() - timedelta(days=1)

    _done = AvancementDuJourTest._done

    def test_aujourd_hui_par_espace(self):
        self._done("Pro faite", 60, space="pro")
        self._done("Perso faite", 30, space="perso")
        with patch.object(planner, "build_plan", side_effect=AvancementDuJourTest._fake_plans(60, 0)):
            self.assertEqual(planner.day_progress(space="pro")["pct"], 50)
            self.assertEqual(planner.day_progress(space="perso")["pct"], 100)
            self.assertEqual(planner.day_progress()["pct"], 60)

    def test_jour_passe_sans_trace(self):
        self._done("Faite hier", 60, day=self.yesterday)
        resultat = planner.day_progress(self.yesterday)
        self.assertIsNone(resultat["pct"])
        self.assertEqual(resultat["done_min"], 60)

    def test_jour_passe_par_espace(self):
        self._done("Pro faite", 60, day=self.yesterday, space="pro")
        plan_day_model.record(self.yesterday.isoformat(), 300, 480, {"pro": 240, "perso": 60})
        with patch.object(planner, "build_plan", side_effect=AssertionError("pas de plan pour le passe")):
            pro = planner.day_progress(self.yesterday, "pro")
            perso = planner.day_progress(self.yesterday, "perso")
            tout = planner.day_progress(self.yesterday)
        self.assertEqual((pro["pct"], pro["planned_min"], pro["by_space"]), (25, 180, True))
        self.assertEqual(perso["pct"], 0)
        self.assertEqual(tout["pct"], 20)

    def test_jour_passe_sans_detail_retombe_sur_le_total(self):
        self._done("Pro faite", 60, day=self.yesterday)
        plan_day_model.record(self.yesterday.isoformat(), 120, 480)
        resultat = planner.day_progress(self.yesterday, "perso")
        self.assertFalse(resultat["by_space"])
        self.assertEqual(resultat["pct"], 50)

    def test_fait_hors_plan_plafonne_a_100(self):
        self._done("Imprevue", 90, day=self.yesterday)
        plan_day_model.record(self.yesterday.isoformat(), 60, 480, {"pro": 60, "perso": 0})
        resultat = planner.day_progress(self.yesterday, "pro")
        self.assertEqual((resultat["pct"], resultat["planned_min"]), (100, 0))

    def test_route_jour_et_espace(self):
        setting.set_value("space_filter", "pro")
        plan_day_model.record(self.yesterday.isoformat(), 100, 480, {"pro": 100, "perso": 0})
        AnneauTempsSuiviTest._session(240, day=self.yesterday)
        reponse = self.client().get("/api/day/progress?date=" + self.yesterday.isoformat())
        self.assertEqual(reponse.status_code, 200)
        data = reponse.get_json()
        self.assertEqual((data["space"], data["pct"], data["date"]), ("pro", 50, self.yesterday.isoformat()))
        self.assertEqual(self.client().get("/api/day/progress?date=hier").status_code, 400)


class AnneauTempsSuiviTest(NomaiaTestCase):
    """ring_progress : temps suivi rapporte aux heures de travail de l'espace."""

    def setUp(self):
        super().setUp()
        setting.set_value("plan_buffer_pct", "0")

    _done = AvancementDuJourTest._done

    @staticmethod
    def _session(minutes, day=None, space="pro"):
        """Cree une tache et une session terminee de la duree donnee, le jour donne."""
        jour = (day or date.today()).isoformat()
        db = get_db()
        task_id = db.execute(
            "INSERT INTO task (title, status, space) VALUES ('Suivie', 'todo', ?)", (space,)
        ).lastrowid
        db.execute(
            "INSERT INTO session (task_id, started_at, ended_at, duration_min) VALUES (?, ?, ?, ?)",
            (task_id, jour + " 09:00:00", jour + " 18:00:00", minutes),
        )
        db.commit()

    @staticmethod
    def _capacity(pro=480, perso=None):
        """Faux planner.capacity : capacite fixe par espace."""
        return patch.object(planner, "capacity", side_effect=lambda day, space: {"pro": pro, "perso": perso}[space])

    def test_temps_suivi_sur_capacite(self):
        self._session(120)
        with self._capacity():
            resultat = plan_history.ring_progress(space="pro")
        self.assertEqual((resultat["mode"], resultat["pct"]), ("time", 25))
        self.assertEqual((resultat["tracked_min"], resultat["capacity_min"]), (120, 480))

    def test_taches_closes_sans_temps_ne_remplissent_pas(self):
        self._done("Rangee", 600)
        with self._capacity():
            self.assertEqual(plan_history.ring_progress(space="pro")["pct"], 0)

    def test_plafonne_a_100(self):
        self._session(600)
        with self._capacity():
            self.assertEqual(plan_history.ring_progress(space="pro")["pct"], 100)

    def test_tout_ignore_l_espace_sans_horaires(self):
        self._session(240, space="pro")
        self._session(300, space="perso")
        with self._capacity(perso=None):
            resultat = plan_history.ring_progress()
        self.assertEqual((resultat["pct"], resultat["tracked_min"]), (50, 240))

    def test_perso_sans_horaires_repli_sur_le_plan(self):
        self._done("Perso faite", 30, space="perso")
        with self._capacity(perso=None), \
                patch.object(planner, "build_plan", side_effect=AvancementDuJourTest._fake_plans(0, 30)):
            resultat = plan_history.ring_progress(space="perso")
        self.assertEqual((resultat["mode"], resultat["pct"]), ("plan", 50))

    def test_jour_passe_capacite_notee(self):
        hier = date.today() - timedelta(days=1)
        plan_day_model.record(hier.isoformat(), 300, 400, {"pro": 300, "perso": 0})
        self._session(100, day=hier)
        with patch.object(planner, "capacity", side_effect=AssertionError("capacite notee attendue")):
            self.assertEqual(plan_history.ring_progress(hier, "pro")["pct"], 25)

    def test_jour_passe_perso_sans_horaires_note(self):
        hier = date.today() - timedelta(days=1)
        plan_day_model.record(hier.isoformat(), 300, 400, {"pro": 300, "perso": 0}, capacity_perso_min=None)
        self._session(100, day=hier)
        self._session(200, day=hier, space="perso")
        with patch.object(planner, "capacity", side_effect=AssertionError("capacite notee attendue")):
            resultat = plan_history.ring_progress(hier)
        self.assertEqual((resultat["pct"], resultat["tracked_min"]), (25, 100))
