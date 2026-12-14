"""Historique du plan du jour : heures planifiees et heures suivies, jour par jour.

Le planifie vient de la trace laissee chaque jour par le plan (models.plan_day) ;
le suivi vient des sessions chronometrees ou declarees. Un jour sans trace de
plan reste sans planifie : on ne reconstitue pas un chiffre qu'on n'a pas vu.
"""
from datetime import date, timedelta

from models import get_db
from models import plan_day as plan_day_model
from models import session as session_model
from models import space as space_model
from services import planner, workdays

# Au-dela, une periode libre est ramenee a ses derniers jours (un an).
MAX_DAYS = 366


def tracked_by_day(start_day, end_day, space=None):
    """Minutes suivies par jour sur une periode, en une seule requete.

    Une session est rattachee au jour de son debut. La session en cours
    compte pour aujourd'hui si aujourd'hui est dans la periode.

    :param start_day: date de debut (incluse)
    :param end_day: date de fin (incluse)
    :param space: 'pro', 'perso' (espace de la tache), ou None pour tout
    :return: {jour ISO: minutes}
    """
    filtre = " AND t.space = ?" if space else ""
    params = (start_day.isoformat(), end_day.isoformat()) + ((space,) if space else ())
    rows = get_db().execute(
        "SELECT date(s.started_at) AS day, COALESCE(SUM(s.duration_min), 0) AS minutes"
        " FROM session s JOIN task t ON t.id = s.task_id"
        f" WHERE s.ended_at IS NOT NULL AND date(s.started_at) BETWEEN ? AND ?{filtre}"
        " GROUP BY date(s.started_at)",
        params,
    ).fetchall()
    result = {row["day"]: int(row["minutes"]) for row in rows}

    today = date.today()
    running = session_model.running()
    if (
        running
        and start_day <= today <= end_day
        and running["started_at"][:10] == today.isoformat()
        and (not space or running["task_space"] == space)
    ):
        key = today.isoformat()
        result[key] = result.get(key, 0) + int(running["elapsed_min"])
    return result


def tracked_on(day, space=None):
    """Minutes suivies un jour donne, session en cours comprise si c'est aujourd'hui."""
    return tracked_by_day(day, day, space).get(day.isoformat(), 0)


def ring_progress(day=None, space=None):
    """Avancement d'un jour pour l'anneau du logo : temps suivi / capacite.

    Seuls comptent les espaces a horaires (pro, perso si ses horaires sont
    actives) : le temps suivi sur leurs taches, rapporte a leurs heures de
    travail agenda deduit. Cloturer des taches sans y passer de temps ne
    remplit donc pas l'anneau. Sans capacite (perso sans horaires, jour de
    repos), repli sur planner.day_progress (fait / prevu).

    :param day: date examinee (defaut : aujourd'hui)
    :param space: 'pro', 'perso', ou None pour les deux espaces
    :return: {date, space, by_space, mode ('time'), pct (0-100), tracked_min,
        capacity_min}, ou le retour de planner.day_progress avec mode 'plan'
    """
    today = date.today()
    day = day or today
    key = day.isoformat()
    record = plan_day_model.between(key, key).get(key) if day < today else None
    tracked_min = capacity_min = 0
    for espace in ([space] if space else space_model.SPACES):
        capacite = _capacity_on(day, espace, record)
        if capacite:
            capacity_min += capacite
            tracked_min += tracked_on(day, espace)
    if not capacity_min:
        result = planner.day_progress(day, space)
        result["mode"] = "plan"
        return result
    return {
        "date": key,
        "space": space,
        "by_space": True,
        "mode": "time",
        "pct": min(100, round(tracked_min / capacity_min * 100)),
        "tracked_min": tracked_min,
        "capacity_min": capacity_min,
    }


def _capacity_on(day, space, record):
    """Capacite d'un espace un jour donne : celle notee ce jour-la, sinon recalculee.

    Un jour note fait foi, vide compris (perso sans horaires ce jour-la) : les
    reglages actuels ne le refont pas.
    """
    if record is not None:
        return record.get("capacity_min" if space == planner.PRO else "capacity_perso_min")
    return planner.capacity(day, space)


def record_today(plans):
    """Note le prevu du jour a partir des plans calcules, espace par espace.

    Le prevu = fait du jour + reste planifie (forecast_min de chaque plan) :
    cocher une tache la fait sortir du plan sans faire baisser le prevu.
    Un jour de repos sans travail fait n'est pas note.

    :param plans: retour de planner.build_plans(aujourd'hui)
    """
    if plans["pro"].get("day_off") and not any(plan["done_min"] for plan in plans.values()):
        return
    by_space = {space: plan["forecast_min"] for space, plan in plans.items()}
    plan_day_model.record(
        plans["pro"]["date"],
        sum(by_space.values()),
        plans["pro"]["capacity_min"] or 0,
        by_space,
        capacity_perso_min=plans["perso"]["capacity_min"],
    )


def history(start, end, today=None):
    """Heures planifiees et suivies d'une periode, jour par jour, dans l'ordre.

    Les jours a venir sont ecartes (rien de fait, rien de note). Une periode
    plus longue que MAX_DAYS est ramenee a ses MAX_DAYS derniers jours.
    Les jours non ouvres n'apparaissent que s'ils portent du planifie ou du suivi.

    :param start: premier jour de la periode (date)
    :param end: dernier jour de la periode (date)
    :param today: date de reference (defaut : aujourd'hui)
    :return: {start, end, truncated, days: [{date, planned_min, tracked_min,
        capacity_min, working}], totals: {planned_min, tracked_min,
        tracked_on_planned_min, planned_days, days}}
    """
    today = today or date.today()
    end = min(end, today)
    truncated = (end - start).days + 1 > MAX_DAYS
    if truncated:
        start = end - timedelta(days=MAX_DAYS - 1)

    planned = plan_day_model.between(start.isoformat(), end.isoformat())
    tracked = tracked_by_day(start, end) if start <= end else {}

    rows = []
    for offset in range(max((end - start).days + 1, 0)):
        day = start + timedelta(days=offset)
        key = day.isoformat()
        working = workdays.is_working_day(day)
        record = planned.get(key)
        tracked_min = tracked.get(key, 0)
        if not working and record is None and not tracked_min:
            continue
        rows.append({
            "date": key,
            "planned_min": record["planned_min"] if record else None,
            # Sans trace, la capacite se recalcule (horaires et agenda actuels).
            "capacity_min": record["capacity_min"] if record else planner.free_minutes(day),
            "tracked_min": tracked_min,
            "working": working,
        })

    with_plan = [row for row in rows if row["planned_min"] is not None]
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "truncated": truncated,
        "days": rows,
        "totals": {
            "planned_min": sum(row["planned_min"] for row in with_plan),
            "tracked_min": sum(row["tracked_min"] for row in rows),
            # Suivi des seuls jours planifies : base honnete du ratio suivi / planifie.
            "tracked_on_planned_min": sum(row["tracked_min"] for row in with_plan),
            "planned_days": len(with_plan),
            "days": len(rows),
        },
    }
