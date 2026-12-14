"""API JSON du plan du jour et des reglages d'horaires."""
from datetime import date, datetime

from flask import Blueprint, jsonify, request

from models import plan_day as plan_day_model
from models import setting
from models import space as space_model
from models import task as task_model
from models.task import ValidationError
from services import day_close, foresight, notifications, plan_history, plan_kpis, plan_side, planner, scheduler
from services.day_close import DayCloseError

api_plan_bp = Blueprint("api_plan", __name__, url_prefix="/api")

# Reglages modifiables depuis l'interface du plan.
PLAN_SETTINGS = (
    "work_start",
    "work_end",
    "lunch_start",
    "lunch_end",
    "work_breaks",
    "plan_buffer_pct",
    "plan_horizon_days",
)


@api_plan_bp.get("/plan")
def get_plan():
    """Retourne le plan d'une journee (par defaut aujourd'hui) dans l'espace affiche.

    Pro ou Perso : le plan de cet espace. Tout : le plan pro, avec le plan
    perso a part sous la cle 'perso' ; les deux ne sont jamais fusionnes.
    """
    raw_day = request.args.get("date")
    if raw_day:
        try:
            day = datetime.strptime(raw_day, "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"error": "Date attendue au format AAAA-MM-JJ."}), 400
    else:
        day = date.today()

    settings = {key: setting.get(key) for key in PLAN_SETTINGS}
    espace = space_model.scope()

    # Jour ecoule : on ne planifie pas le passe, on montre ce qui a ete fait
    # et ce qu'on a pu oublier de cocher.
    if day < date.today():
        review = planner.day_review(day)
        review["settings"] = settings
        review["space"] = espace
        review.update(_real_load(day, espace))
        return jsonify(_in_scope(review))

    plans = planner.build_plans(day)
    is_today = day == date.today()
    if is_today:
        # Trace du prevu : sans elle, l'historique perdrait la charge du jour.
        plan_history.record_today(plans)
        done = planner.done_today(day)
    for nom, plan in plans.items():
        plan["settings"] = settings
        if is_today:
            # Travail deja fait, affiche sur demande dans le fil.
            plan["done_today"] = [task for task in done if task.get("space") == nom]
            plan["tracked_day_min"] = plan_history.tracked_on(day, nom)

    principal = plans[espace or planner.PRO]
    # Les echeances en danger ne valent que vues d'aujourd'hui : le temps
    # libre se compte a partir de maintenant.
    principal["risks"] = (
        foresight.deadlines_at_risk()
        if is_today and setting.get("foresight_enabled") == "1"
        else []
    )
    if espace is None:
        principal["perso"] = _mask_events(plans[planner.PERSO], planner.PERSO)
    return jsonify(_mask_events(principal, espace))


@api_plan_bp.get("/day/progress")
def get_day_progress():
    """Anneau du logo : temps suivi / capacite d'un jour (?date=, defaut aujourd'hui) dans l'espace affiche."""
    raw_day = request.args.get("date")
    try:
        day = datetime.strptime(raw_day, "%Y-%m-%d").date() if raw_day else None
    except ValueError:
        return jsonify({"error": "Date attendue au format AAAA-MM-JJ."}), 400
    return jsonify(plan_history.ring_progress(day, space_model.scope()))


def _masked_label(value):
    """Libelle d'un rendez-vous de l'autre espace : le temps est pris, le detail cache."""
    return "Occupé · " + space_model.LABELS.get(value, value)


def _mask_events(plan, espace):
    """Cache le detail des rendez-vous de l'autre espace montres dans un plan.

    Un rendez-vous perso pendant les heures de travail reste dans le plan pro
    (il explique une capacite reduite), sans titre ni lieu.
    """
    if espace is None:
        return plan
    plan["events"] = [
        item if item.get("space") == espace else {
            **{cle: item[cle] for cle in ("starts_at", "ends_at", "kind") if cle in item},
            "id": None, "title": _masked_label(item.get("space")), "space": item.get("space"),
            "masked": True, "location": None, "project_name": None,
        }
        for item in plan.get("events", [])
    ]
    return plan


def _in_scope(review):
    """Montre la revue d'un jour passe dans le perimetre choisi.

    Les listes de taches (fait, oublie) ne montrent que l'espace visible ;
    les rendez-vous de l'autre espace perdent leur detail.
    """
    espace = space_model.scope()
    if espace is None:
        return review
    for cle in ("done", "open"):
        if cle in review:
            review[cle] = [tache for tache in review[cle] if space_model.visible(tache.get("space"), espace)]
    # Totaux recalcules sur la liste visible : sinon ils porteraient l'autre espace.
    review["done_min"] = sum(int(tache.get("estimate_min") or 0) for tache in review.get("done", []))
    review["tracked_min"] = sum(int(tache.get("tracked_min") or 0) for tache in review.get("done", []))
    return _mask_events(review, espace)


def _real_load(day, espace):
    """Temps reel d'un jour passe et prevu note ce jour-la, dans l'espace affiche.

    La capacite (heures de travail) vient de la trace du plan si elle existe,
    sinon elle est recalculee avec les horaires et l'agenda actuels. Vue
    « Tout » : le prevu est aussi donne par espace (planned_by_space).
    """
    record = plan_day_model.between(day.isoformat(), day.isoformat()).get(day.isoformat())
    # Vue « Tout » : la barre de charge est celle du pro (capacite = heures de
    # travail) ; le perso se lit a part dans planned_by_space.
    barre = espace or planner.PRO
    planned = None
    if record:
        planned = record.get(f"planned_{barre}_min")
        if planned is None and espace is None:
            planned = record["planned_min"]  # jour note avant le detail par espace
    return {
        "tracked_day_min": plan_history.tracked_on(day, barre),
        "planned_day_min": planned,
        "planned_by_space": {
            nom: record.get(f"planned_{nom}_min") for nom in space_model.SPACES
        } if record else None,
        "tracked_by_space": {nom: plan_history.tracked_on(day, nom) for nom in space_model.SPACES},
        "day_capacity_min": (
            (record["capacity_min"] if record else planner.free_minutes(day))
            if espace != planner.PERSO else (record or {}).get("capacity_perso_min")
        ),
    }


@api_plan_bp.errorhandler(ValidationError)
def handle_validation_error(error):
    """Transforme une erreur de validation en reponse HTTP 400."""
    return jsonify({"error": str(error)}), 400


def _plan_space(value):
    """Espace du plan vise par un reordonnancement : celui envoye, sinon le perimetre.

    Sans espace, tout l'epinglage du jour serait remplace, plan de l'autre
    espace compris.
    """
    return value if value in space_model.SPACES else space_model.scope()


def _plan_day(payload):
    """Jour vise par une requete d'epinglage : celui envoye, sinon aujourd'hui."""
    return str(payload.get("date") or date.today().isoformat())


@api_plan_bp.post("/plan/order")
def set_order():
    """Fixe l'ordre des taches d'un jour (glisser-deposer dans le plan)."""
    payload = request.get_json(silent=True) or {}
    ids = payload.get("task_ids")
    if not isinstance(ids, list):
        return jsonify({"error": "Liste ordonnee attendue (task_ids)."}), 400
    return jsonify({"pinned": task_model.pin_tasks(_plan_day(payload), ids, _plan_space(payload.get("space")))})


@api_plan_bp.delete("/plan/order")
def reset_order():
    """Rend tout le jour au classement automatique."""
    jour = request.args.get("date") or date.today().isoformat()
    return jsonify({"pinned": task_model.pin_tasks(jour, [], _plan_space(request.args.get("space")))})


@api_plan_bp.post("/plan/pin/<int:task_id>")
def pin_task(task_id):
    """Epingle une tache : en tete (« maintenant ») ou a la fin du jour."""
    payload = request.get_json(silent=True) or {}
    first = payload.get("position", "now") != "end"
    task = task_model.pin_task(task_id, _plan_day(payload), first=first)
    if task is None:
        return jsonify({"error": "Tache introuvable."}), 404
    return jsonify(task)


@api_plan_bp.delete("/plan/pin/<int:task_id>")
def unpin_task(task_id):
    """Rend une tache au classement automatique."""
    if not task_model.unpin_task(task_id):
        return jsonify({"error": "Tache introuvable."}), 404
    return jsonify({"ok": True})


@api_plan_bp.get("/plan/why/<int:task_id>")
def explain_task(task_id):
    """Detaille le calcul du score d'une tache."""
    from models import task as task_model

    task = task_model.get_task(task_id)
    if task is None:
        return jsonify({"error": "Tache introuvable."}), 404
    return jsonify({"task_id": task_id, "detail": scheduler.explain(task)})


@api_plan_bp.patch("/plan/settings")
def update_settings():
    """Met a jour les horaires de travail et la marge de planification."""
    payload = request.get_json(silent=True) or {}

    for key, value in payload.items():
        if key not in PLAN_SETTINGS:
            return jsonify({"error": f"Reglage inconnu : {key}"}), 400

        if key == "work_breaks":
            try:
                value = planner.normalize_breaks(value)
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
        elif key.endswith(("_start", "_end")):
            try:
                datetime.strptime(str(value), "%H:%M")
            except ValueError:
                return jsonify({"error": f"{key} attend une heure au format HH:MM."}), 400
        else:
            try:
                number = float(value)
            except (TypeError, ValueError):
                return jsonify({"error": f"{key} attend un nombre."}), 400
            if number < 0 or number > 100:
                return jsonify({"error": f"{key} doit rester entre 0 et 100."}), 400

        setting.set_value(key, value)

    return jsonify({key: setting.get(key) for key in PLAN_SETTINGS})


@api_plan_bp.get("/day/recap")
def day_recap():
    """Recapitulatif d'une journee (?date=) et note « pour demain » si elle existe."""
    try:
        return jsonify(day_close.recap(request.args.get("date")))
    except DayCloseError as error:
        return jsonify({"error": str(error)}), 400


@api_plan_bp.post("/day/close")
def day_close_route():
    """Cloture la journee : enregistre la note « pour demain »."""
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(day_close.close(data.get("date"), data.get("tomorrow")))
    except DayCloseError as error:
        return jsonify({"error": str(error)}), 400


@api_plan_bp.get("/day/morning")
def day_morning():
    """Note du soir precedent, a relire en debut de journee (ou null)."""
    return jsonify({"note": day_close.morning_note(request.args.get("date"))})


@api_plan_bp.get("/plan/side")
def get_plan_side():
    """Indicateurs du jour et colonne laterale du plan (agenda, signaux projets, boite de reception)."""
    raw_day = request.args.get("date")
    try:
        day = datetime.strptime(raw_day, "%Y-%m-%d").date() if raw_day else None
    except ValueError:
        return jsonify({"error": "Date attendue au format AAAA-MM-JJ."}), 400
    return jsonify(plan_side.side(day))


@api_plan_bp.get("/plan/kpi/<kind>")
def get_plan_kpi(kind):
    """Detail d'un indicateur du plan (tracked, late, client) au jour ?date=."""
    if kind not in plan_kpis.KINDS:
        return jsonify({"error": f"Indicateur inconnu : {kind}."}), 404
    raw_day = request.args.get("date")
    try:
        day = datetime.strptime(raw_day, "%Y-%m-%d").date() if raw_day else date.today()
    except ValueError:
        return jsonify({"error": "Date attendue au format AAAA-MM-JJ."}), 400
    return jsonify({"kind": kind, "day": day.isoformat(), **plan_kpis.detail(kind, day, space_model.scope())})


@api_plan_bp.get("/notifications")
def get_notifications():
    """Cloche de l'en-tete : reunions imminentes, echeances du jour, retards, relances, propositions."""
    return jsonify({"items": notifications.current()})
