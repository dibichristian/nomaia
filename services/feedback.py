"""Capture des erreurs dans le journal des retours (models/feedback.py).

Deux portes d'entree, pour ne toucher aucun des `except` existants :

- un handler de journalisation pose sur le logger « nomaia » : toute erreur
  journalisee (logger.error, logger.exception) par le worker, le battement,
  les synchronisations, Telegram... arrive dans le journal ;
- un gestionnaire Flask des exceptions non gerees : la requete repond 500
  proprement et l'exception est journalisee, donc captee par le meme handler.

Le contexte HTTP (methode, route) accompagne l'erreur, jamais le corps de la
requete : il peut contenir des donnees personnelles ou des secrets.
"""
import logging
import os
import threading
import traceback

from flask import g, has_request_context, jsonify, request
from werkzeug.exceptions import HTTPException

from models import feedback as feedback_model
from models import task as task_model

ROOT_LOGGER = "nomaia"
HTTP_LOGGER = "nomaia.http"

# Prefixes de titre de la tache ouverte depuis une entree du journal.
TASK_PREFIX = {"error": "Corriger : ", "bug": "Corriger : ", "suggestion": "Étudier : "}

_local = threading.local()


def _frame_of(exc_info):
    """Derniere frame du traceback situee dans le code de NOMAIA, sinon la derniere tout court."""
    frames = traceback.extract_tb(exc_info[2]) if exc_info and exc_info[2] else []
    racine = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    propres = [frame for frame in frames if os.path.abspath(frame.filename).startswith(racine)]
    return (propres or frames or [None])[-1]


def fingerprint(record):
    """Empreinte stable d'une erreur journalisee : meme cause, meme empreinte.

    Exception : type et lieu (fichier, fonction) ; la ligne est omise pour
    qu'une modification du fichier ne cree pas un doublon. Sans exception :
    logger et gabarit du message (avant interpolation des valeurs).
    """
    if record.exc_info and record.exc_info[0] is not None:
        frame = _frame_of(record.exc_info)
        lieu = f"{os.path.basename(frame.filename)}:{frame.name}" if frame else "?"
        return f"exc:{record.exc_info[0].__name__}:{lieu}"
    return f"log:{record.name}:{record.msg}"


def _title(record):
    """Titre court : type de l'exception et message, sinon le message."""
    message = record.getMessage().strip().splitlines()[0] if record.getMessage().strip() else ""
    if record.exc_info and record.exc_info[0] is not None:
        exception = record.exc_info[1]
        texte = f"{record.exc_info[0].__name__}: {exception}" if str(exception) else record.exc_info[0].__name__
        return f"{message} — {texte}" if message else texte
    return message or record.name


class FeedbackHandler(logging.Handler):
    """Recopie les erreurs journalisees dans le journal des retours."""

    def __init__(self):
        super().__init__(level=logging.ERROR)

    def emit(self, record):
        # Garde contre la recursion : une erreur levee en ecrivant le journal
        # serait elle-meme journalisee, puis recopiee, et ainsi de suite.
        if getattr(_local, "busy", False):
            return
        _local.busy = True
        try:
            detail = record.getMessage()
            if record.exc_info and record.exc_info[0] is not None:
                detail = (detail + "\n\n" if detail else "") + "".join(traceback.format_exception(*record.exc_info))
            context = getattr(record, "feedback_context", None) or {"logger": record.name}
            source = "server" if record.name == HTTP_LOGGER else "background"
            feedback_model.record_error(_title(record), detail, context, fingerprint(record), source)
        except Exception:  # noqa: BLE001 - un handler de journalisation ne leve jamais
            pass
        finally:
            _local.busy = False


def install_handler():
    """Pose le handler sur le logger racine de NOMAIA, une seule fois par processus."""
    logger = logging.getLogger(ROOT_LOGGER)
    if not any(isinstance(handler, FeedbackHandler) for handler in logger.handlers):
        logger.addHandler(FeedbackHandler())


def handle_exception(error):
    """Gestionnaire Flask des exceptions non gerees : journalise et repond 500.

    Les erreurs HTTP (404, 405...) passent telles quelles : ce ne sont pas des
    pannes, et les blueprints gardent leurs propres gestionnaires.
    """
    if isinstance(error, HTTPException):
        return error
    # La requete a echoue : ses ecritures non validees sont abandonnees, ce qui
    # libere aussi le verrou d'ecriture avant que le journal n'ouvre sa connexion.
    db = g.get("db")
    if db is not None:
        try:
            db.rollback()
        except Exception:  # noqa: BLE001 - connexion deja inutilisable : rien a liberer
            pass
    context = None
    if has_request_context():
        context = {"method": request.method, "path": request.path, "endpoint": request.endpoint}
    logging.getLogger(HTTP_LOGGER).error(
        "Erreur non geree sur %s", context["path"] if context else "?",
        exc_info=(type(error), error, error.__traceback__), extra={"feedback_context": context},
    )
    message = "Erreur interne : elle est notée au journal (page Journal)."
    if has_request_context() and request.path.startswith("/api/"):
        return jsonify({"error": message}), 500
    return message, 500


def to_task(entry, project_id=None):
    """Ouvre une tache pour traiter une entree du journal et la relie a l'entree.

    :param entry: entree du journal (models.feedback.get)
    :param project_id: projet de la tache, facultatif
    :return: tache creee
    :raises feedback_model.FeedbackError: l'entree a deja sa tache
    """
    if entry.get("task_id") and task_model.get_task(entry["task_id"]):
        raise feedback_model.FeedbackError("Cette entrée a déjà sa tâche.")
    description = f"Depuis le journal des retours (entrée {entry['id']}, {entry['occurrences']} occurrence(s))."
    if entry.get("detail"):
        description += "\n\n" + entry["detail"][:3000]
    data = {
        "title": (TASK_PREFIX.get(entry["kind"], "") + entry["title"])[:200],
        "description": description,
        "project_id": project_id,
    }
    if entry.get("space") and not project_id:
        data["space"] = entry["space"]
    task = task_model.create_task(data, source="journal")
    feedback_model.link_task(entry["id"], task["id"])
    return task
