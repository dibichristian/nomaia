"""Tests des fils de mails (reponses, transferts, relances) et des comptes rendus recus.

Scenario de reference : un fil client ou la meme demande revient par une
reponse, un transfert d'appui et une relance. Le second triage doit mettre a
jour la tache du premier, pas la recreer.
"""
import json
from unittest.mock import patch

from models import capture as capture_model
from models import get_db
from models import journal as journal_model
from models import knowledge as knowledge_model
from models import mail_thread
from models import minutes as minutes_model
from models import person as person_model
from models import project as project_model
from models import setting
from models import task as task_model
from services import llm, mail_reader, triage
from tests.base import NomaiaTestCase
from tests.test_mail_reader import FauxCli, MailReaderCase, enveloppe, mail

SUJET = "CADRAGE PNL ODOO BETA"


def sortie(**champs):
    """Sortie de triage minimale, completee des champs donnes."""
    base = {"summary": "ok", "confidence": 0.9, "reply": "", "questions": [], "tasks": [], "waiting": []}
    base.update(champs)
    return base


class CleDeFilTest(NomaiaTestCase):
    """Un meme sujet donne la meme cle, quels que soient les prefixes."""

    def test_prefixes_de_reponse_et_de_transfert_ignores(self):
        cles = {
            mail_thread.subject_key(objet)
            for objet in (SUJET, "RE: " + SUJET, "TR: RE: " + SUJET, "Fwd: " + SUJET.lower(), "RE : " + SUJET)
        }
        self.assertEqual(len(cles), 1)
        self.assertIsNotNone(cles.pop())

    def test_objet_trop_generique_sans_cle(self):
        self.assertIsNone(mail_thread.subject_key("RE: Devis"))
        self.assertIsNone(mail_thread.find_key("RE: Devis"))

    def test_objet_generique_rattache_par_la_conversation(self):
        self.assertEqual(mail_thread.find_key("Devis", "conv-1"), "conv:conv-1")

    def test_conversation_connue_prime_sur_l_objet(self):
        mail_thread.record_received("subj:ancien sujet du fil", "Ancien sujet du fil", "conv-9",
                                    "2026-11-20T10:00", "Lucie")
        self.assertEqual(mail_thread.find_key("Objet change en cours de route", "conv-9"),
                         "subj:ancien sujet du fil")


class FilDeMailsTest(MailReaderCase):
    """Reponse, transfert et relance d'un meme fil."""

    def premier_mail(self):
        """Premier mail du fil, trie : une tache est creee."""
        self.lire(FauxCli(enveloppe([mail("m1", subject="RE: " + SUJET,
                                          excerpt="Le modele d'import budget a des doublons d'entetes.")])))
        capture = self.outlook_captures()[0]
        with patch.object(llm, "ask", return_value=sortie(
                tasks=[{"title": "Corriger les entetes du modele d'import budget", "priority": 3}])):
            issue = triage.triage_capture(capture)
        return triage.apply_proposal(issue["proposal"])[0]

    def test_capture_rattachee_au_fil(self):
        self.premier_mail()
        capture = self.outlook_captures()[0]
        self.assertEqual(capture["thread_key"], mail_thread.subject_key(SUJET))
        fil = mail_thread.get(capture["thread_key"])
        self.assertEqual(fil["received_count"], 1)
        self.assertEqual(fil["subject"], SUJET)

    def test_transfert_d_un_inconnu_garde_grace_au_fil(self):
        self.premier_mail()
        resultat = self.lire(FauxCli(enveloppe([mail(
            "m2", from_name="Mohamed Traore", from_email="mohamed@autre.example",
            subject="TR: " + SUJET, excerpt="Besoin de vous pour ce point.",
        )])))
        self.assertEqual(resultat["count"], 1)

    def test_inconnu_hors_fil_toujours_ecarte(self):
        resultat = self.lire(FauxCli(enveloppe([mail(
            "m2", from_name="Inconnu", from_email="x@autre.example",
            subject="TR: Sujet sans rapport aucun", excerpt="Bonjour",
        )])))
        self.assertEqual(resultat["count"], 0)

    def test_le_triage_voit_les_taches_du_fil(self):
        tache = self.premier_mail()
        brut = mail("m2", subject="RE: " + SUJET, excerpt="Ton aide est requise stp.")
        brut["is_followup"] = True
        self.lire(FauxCli(enveloppe([brut])))
        seconde = [c for c in self.outlook_captures() if c["id"] != tache["capture_id"]][0]

        prompt = triage.build_prompt(seconde)
        self.assertIn("FIL « " + SUJET + " »", prompt)
        self.assertIn(f"[{tache['id']}] Corriger les entetes", prompt)
        self.assertIn("1 relance(s)", prompt)
        self.assertIn("Relance : oui", seconde["raw_text"])

    def test_la_relance_met_a_jour_au_lieu_de_recreer(self):
        tache = self.premier_mail()
        self.lire(FauxCli(enveloppe([mail("m2", subject="RE: " + SUJET, excerpt="Toujours en attente.")])))
        seconde = [c for c in self.outlook_captures() if c["id"] != tache["capture_id"]][0]

        with patch.object(llm, "ask", return_value=sortie(
                updates=[{"task_id": tache["id"], "note": "Relance du client.", "priority": 2}])):
            issue = triage.triage_capture(seconde)

        self.assertEqual(issue["outcome"], "review")
        self.assertEqual(issue["proposal"]["payload"]["updates"][0]["task_title"], tache["title"])
        creees = triage.apply_proposal(issue["proposal"])

        self.assertEqual(creees, [])
        self.assertEqual(len(task_model.list_tasks()), 1)
        self.assertEqual(task_model.get_task(tache["id"])["priority"], 2)
        notes = journal_model.list_for_task(tache["id"])
        self.assertTrue(any(n["content"] == "Relance du client." and n["source"] == "mail" for n in notes))

    def test_mise_a_jour_d_une_tache_inexistante_ecartee(self):
        self.premier_mail()
        self.lire(FauxCli(enveloppe([mail("m2", subject="RE: " + SUJET)])))
        seconde = self.outlook_captures()[0]
        with patch.object(llm, "ask", return_value=sortie(updates=[{"task_id": 999, "note": "x"}])):
            issue = triage.triage_capture(seconde)
        self.assertEqual(issue["proposal"]["payload"]["updates"], [])

    def test_attente_du_fil_close_par_la_reponse(self):
        setting.set_value("extract_people", "1")
        self.lire(FauxCli(enveloppe([mail("m1", subject="RE: " + SUJET)])))
        premiere = self.outlook_captures()[0]
        with patch.object(llm, "ask", return_value=sortie(
                waiting=[{"person": "Lucie Bernard", "subject": "Fichier budget corrige"}])):
            triage.apply_proposal(triage.triage_capture(premiere)["proposal"])
        attente = person_model.list_waiting()[0]
        self.assertEqual(attente["capture_id"], premiere["id"])

        self.lire(FauxCli(enveloppe([mail("m2", subject="RE: " + SUJET, excerpt="Voici le fichier.")])))
        seconde = [c for c in self.outlook_captures() if c["id"] != premiere["id"]][0]
        self.assertIn(f"[{attente['id']}] Lucie Bernard", triage.build_prompt(seconde))

        with patch.object(llm, "ask", return_value=sortie(resolve_waiting=[attente["id"]])):
            issue = triage.triage_capture(seconde)
        self.assertEqual(issue["outcome"], "review")
        triage.apply_proposal(issue["proposal"])
        self.assertEqual(person_model.get_waiting(attente["id"])["status"], "received")

    def test_reponse_de_l_utilisateur_datee(self):
        self.premier_mail()
        texte = json.dumps({"mails": [], "sent": [
            {"conversation_id": None, "subject": "RE: " + SUJET, "sent_at": "2026-11-21T09:00"}]})
        self.lire(FauxCli(enveloppe(result=texte)))
        fil = mail_thread.get(mail_thread.subject_key(SUJET))
        self.assertEqual(fil["last_owner_reply_at"], "2026-11-21T09:00")
        self.assertEqual(len(self.outlook_captures()), 1)

    def test_premier_mail_sans_bloc_fil(self):
        self.lire(FauxCli(enveloppe([mail("m1", subject="RE: " + SUJET)])))
        self.assertNotIn("FIL «", triage.build_prompt(self.outlook_captures()[0]))

    def test_les_fils_suivis_sont_cites_au_passage_suivant(self):
        self.premier_mail()
        faux = FauxCli(enveloppe([]))
        self.lire(faux)
        self.assertIn("- " + SUJET, faux.appels[0]["input"])


class CompteRenduRecuTest(MailReaderCase):
    """Un compte rendu recu par mail devient un compte rendu, apres validation."""

    def compte_rendu(self):
        brut = mail("m1", subject="Compte rendu atelier ALPHA",
                    excerpt="Participants : Lucie, Christian.\n" + "Decision : go paie. " * 400)
        brut["kind"] = "minutes"
        self.lire(FauxCli(enveloppe([brut])))
        return self.outlook_captures()[0]

    def test_compte_rendu_garde_en_entier(self):
        capture = self.compte_rendu()
        self.assertEqual(capture["mail_kind"], "minutes")
        self.assertIn("Nature : compte rendu", capture["raw_text"])
        self.assertGreater(len(capture["raw_text"]), mail_reader.MAX_EXCERPT_CHARS)
        self.assertIn("CONSIGNE COMPTE RENDU", triage.build_prompt(capture))

    def test_nature_inconnue_vaut_demande(self):
        brut = mail("m1")
        brut["kind"] = "bizarre"
        self.assertEqual(mail_reader.clean_mail(brut)["kind"], "request")

    def test_compte_rendu_cree_avec_ses_elements(self):
        capture = self.compte_rendu()
        proposition = sortie(minutes={
            "title": "Atelier ALPHA", "held_on": "2026-11-25", "attendees": "Lucie, Christian",
            "discussed": "Paie", "project_hint": "ALPHA",
            "items": [
                {"type": "decision", "text": "Go paie en janvier"},
                {"type": "action", "text": "Envoyer la matrice", "owner": "Christian", "due": "2026-12-05"},
                {"type": "inconnu", "text": "ignore"},
            ],
        })
        with patch.object(llm, "ask", return_value=proposition):
            issue = triage.triage_capture(capture)
        self.assertEqual(issue["outcome"], "review")
        self.assertEqual(task_model.list_tasks(), [])

        triage.apply_proposal(issue["proposal"])
        comptes_rendus = minutes_model.list_minutes()
        self.assertEqual(len(comptes_rendus), 1)
        self.assertEqual(comptes_rendus[0]["title"], "Atelier ALPHA")
        alpha = [p for p in project_model.list_projects(status=None) if p["name"] == "ALPHA"][0]
        self.assertEqual(comptes_rendus[0]["project_id"], alpha["id"])
        elements = minutes_model.list_items(comptes_rendus[0]["id"])
        self.assertEqual([e["type"] for e in elements], ["decision", "action"])
        self.assertEqual(elements[1]["due"], "2026-12-05")


class NoteRecueTest(NomaiaTestCase):
    """Une information de reference devient une note, jamais automatiquement."""

    def test_note_creee_apres_validation_meme_hors_mail(self):
        setting.set_value("auto_apply_confidence", "0.5")
        capture = capture_model.create_capture(raw_text="Acces serveur de recette : voir coffre.")
        with patch.object(llm, "ask", return_value=sortie(
                confidence=0.99, note={"title": "Acces recette", "content": "Voir le coffre."})):
            issue = triage.triage_capture(capture)
        self.assertEqual(issue["outcome"], "review")
        self.assertEqual(knowledge_model.list_notes(), [])

        triage.apply_proposal(issue["proposal"])
        notes = knowledge_model.list_notes()
        self.assertEqual([n["title"] for n in notes], ["Acces recette"])

    def test_proposition_vide_sans_compte_rendu_ni_note(self):
        payload = triage.normalize_payload(sortie(minutes={"title": ""}, note={"title": "x"}))
        self.assertIsNone(payload["minutes"])
        self.assertIsNone(payload["note"])
        self.assertFalse(triage.has_content(payload))

    def test_lignes_telegram(self):
        payload = triage.normalize_payload(sortie(
            note={"title": "Acces recette", "content": "x"},
            minutes={"title": "Atelier", "discussed": "Paie", "items": []},
        ))
        lignes = triage.proposal_lines(payload)
        self.assertIn("Note : Acces recette", lignes)
        self.assertIn("Compte rendu : Atelier (0 element(s))", lignes)


class SchemaTest(NomaiaTestCase):
    """Les colonnes ajoutees existent sur une base neuve."""

    def test_colonnes(self):
        db = get_db()
        capture = {row[1] for row in db.execute("PRAGMA table_info(capture)")}
        waiting = {row[1] for row in db.execute("PRAGMA table_info(waiting)")}
        self.assertTrue({"thread_key", "mail_kind"} <= capture)
        self.assertIn("capture_id", waiting)


class DurcissementTest(MailReaderCase):
    """Corrections de relecture : entrees malformees, cibles hors fil, double validation."""

    def test_types_inattendus_sans_plantage(self):
        payload = triage.normalize_payload(sortie(updates=3, resolve_waiting=True,
                                                  minutes={"title": "x", "items": 7, "discussed": "y"}))
        self.assertEqual(payload["updates"], [])
        self.assertEqual(payload["resolve_waiting"], [])
        self.assertEqual(payload["minutes"]["items"], [])

    def test_date_impossible_ecartee(self):
        payload = triage.normalize_payload(sortie(updates=[{"task_id": 1, "note": "x", "deadline": "2026-02-30"}]))
        self.assertIsNone(payload["updates"][0]["deadline"])

    def test_tache_hors_fil_jamais_visee_par_un_mail(self):
        autre = task_model.create_task({"title": "Tache d'un autre client"})
        self.lire(FauxCli(enveloppe([mail("m1", subject="RE: " + SUJET)])))
        capture = self.outlook_captures()[0]
        with patch.object(llm, "ask", return_value=sortie(
                updates=[{"task_id": autre["id"], "note": "x"}], resolve_waiting=[1])):
            issue = triage.triage_capture(capture)
        self.assertEqual(issue["proposal"]["payload"]["updates"], [])
        self.assertEqual(issue["proposal"]["payload"]["resolve_waiting"], [])

    def test_double_validation_ne_duplique_rien(self):
        capture = capture_model.create_capture(raw_text="note")
        proposal = capture_model.create_proposal(capture["id"], triage.normalize_payload(
            sortie(tasks=[{"title": "Une tache"}], note={"title": "N", "content": "C"})))
        triage.apply_proposal(proposal)
        self.assertEqual(triage.apply_proposal(proposal), [])
        self.assertEqual(len(task_model.list_tasks()), 1)
        self.assertEqual(len(knowledge_model.list_notes()), 1)

    def test_meme_objet_autre_conversation_autre_fil(self):
        mail_thread.record_received(mail_thread.subject_key(SUJET), SUJET, "conv-a", "2026-11-20T10:00", "A")
        self.assertEqual(mail_thread.find_key(SUJET, "conv-b"), "conv:conv-b")
        self.assertEqual(mail_thread.find_key(SUJET, "conv-a"), mail_thread.subject_key(SUJET))

    def test_date_de_reception_illisible_non_ecrite(self):
        fil = mail_thread.record_received("subj:un sujet assez long", "Un sujet assez long", None, "", "A")
        self.assertIsNone(fil["last_received_at"])
        self.assertEqual(fil["received_count"], 1)
