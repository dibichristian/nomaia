"""Journal des retours : /api/feedback (page Journal, bouton Signaler, erreurs du navigateur)."""
from flask import Blueprint, jsonify, request

from models import feedback as feedback_model
from models import project as project_model
from models import space as space_model
from models.feedback import FeedbackError
from models.task import ValidationError
from services import feedback as feedback_service

api_feedback_bp = Blueprint("api_feedback", __name__, url_prefix="/api/feedback")

# Champs d'une erreur JavaScript recopies dans le contexte (jamais le contenu de la page).
CLIENT_ERROR_FIELDS = ("page", "source", "line", "column")


@api_feedback_bp.errorhandler(FeedbackError)
@api_feedback_bp.errorhandler(ValidationError)
def handle_feedback_error(error):
    """Saisie refusee : message renvoye tel quel."""
    return jsonify({"error": str(error)}), 400


def _payload():
    """Corps JSON s'il forme un objet, sinon dictionnaire vide."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _entry_or_404(feedback_id):
    """Entree visible du perimetre, ou None."""
    entree = feedback_model.get(feedback_id)
    return entree if feedback_model.visible(entree) else None


@api_feedback_bp.get("")
def list_feedback():
    """Entrees filtrees par nature et statut ('all' pour tous), compteurs des ouvertes."""
    status = request.args.get("status") or "open"
    return jsonify({
        "items": feedback_model.list_feedback(
            kind=request.args.get("kind") or None, status=None if status == "all" else status,
        ),
        "counts": feedback_model.counts(),
    })


@api_feedback_bp.post("")
def report():
    """Bug ou suggestion signale depuis l'interface (bouton Signaler)."""
    data = _payload()
    page = str(data.get("page") or "")[:300]
    entree = feedback_model.create(
        {"kind": data.get("kind"), "title": data.get("title"), "detail": data.get("detail"),
         "context": {"page": page} if page else None},
        source="user",
    )
    return jsonify(entree), 201


@api_feedback_bp.post("/client-error")
def client_error():
    """Erreur JavaScript remontee par le navigateur (static/js/feedback.js)."""
    data = _payload()
    message = " ".join(str(data.get("message") or "").split())[:300]
    if not message:
        raise FeedbackError("Message d'erreur manquant.")
    contexte = {key: data.get(key) for key in CLIENT_ERROR_FIELDS if data.get(key) not in (None, "")}
    lieu = f"{str(data.get('source') or '').rsplit('/', 1)[-1]}:{data.get('line') or ''}"
    entree = feedback_model.create(
        {"kind": "error", "title": message, "detail": data.get("stack"), "context": contexte,
         "fingerprint": f"js:{message[:150]}:{lieu}"},
        source="browser",
    )
    return jsonify({"id": entree["id"]}), 201


@api_feedback_bp.post("/<int:feedback_id>/status")
def set_status(feedback_id):
    """Marque une entree traitee (done), ignoree (ignored) ou la rouvre (open)."""
    if _entry_or_404(feedback_id) is None:
        return jsonify({"error": "Entrée introuvable."}), 404
    return jsonify(feedback_model.set_status(feedback_id, _payload().get("status")))


@api_feedback_bp.post("/<int:feedback_id>/task")
def to_task(feedback_id):
    """Ouvre une tache pour traiter l'entree, dans le projet choisi (facultatif)."""
    entree = _entry_or_404(feedback_id)
    if entree is None:
        return jsonify({"error": "Entrée introuvable."}), 404
    project_id = _payload().get("project_id") or None
    if project_id is not None:
        try:
            project_id = int(project_id)
        except (TypeError, ValueError):
            raise FeedbackError("Projet invalide.")
        projet = project_model.get_project(project_id)
        if projet is None or not space_model.visible(projet.get("space")):
            raise FeedbackError("Projet introuvable.")
    task = feedback_service.to_task(entree, project_id)
    return jsonify({"task": task, "entry": feedback_model.get(feedback_id)}), 201
