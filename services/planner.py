"""Plan du jour : un plan par espace, pro et perso, jamais fusionnes.

Le plan n'est pas stocke : il est recalcule a chaque affichage a partir des
taches ouvertes.

- Pro : les taches remplissent les heures de travail (debut, fin, pause
  dejeuner et pauses courtes retirees, agenda deduit). La capacite du jour
  est fixe ; le prevu = fait du jour + reste planifie, il ne baisse donc pas
  quand une tache est cochee. Aujourd'hui, le reste est recale a partir de
  maintenant : ce qui ne tient plus d'ici la fin de journee est signale.
- Perso : pas de capacite horaire. Le prevu est la somme des durees estimees
  des taches retenues (epinglees au jour, ou dues dans l'horizon), sans marge.
  Avec les horaires perso actives, elles sont posees dans la fenetre perso.
"""
from datetime import date, datetime, timedelta

from models import event as event_model
from models import plan_day as plan_day_model
from models import session as session_model
from models import setting
from models import space as space_model
from models import task as task_model
from services import scheduler, workdays

# Duree minimale d'un creneau exploitable : en dessous, on ne commence rien.
MIN_SLOT_MIN = 15

PRO = "pro"
PERSO = "perso"

# Etiquette de la fenetre perso (soir des jours ouvres, journee des jours non
# ouvres), active seulement si le reglage perso_hours_enabled vaut '1'.
PERSO_WINDOW = "perso"

# Duree retenue pour une tache sans estimation.
DEFAULT_ESTIMATE_MIN = 30


def _parse_time(value, fallback):
    """Convertit 'HH:MM' en objet time, avec repli sur une valeur sure."""
    try:
        return datetime.strptime(value, "%H:%M").time()
    except (TypeError, ValueError):
        return datetime.strptime(fallback, "%H:%M").time()


def parse_breaks(value):
    """Lit le reglage des pauses courtes : '10:30-10:45, 16:00-16:15'.

    Les morceaux illisibles ou de duree nulle sont ignores : une faute de
    frappe ne doit pas casser le plan.

    :param value: texte du reglage work_breaks
    :return: liste de tuples (debut, fin) en objets time, triee
    """
    pauses = []
    for morceau in str(value or "").split(","):
        bornes = morceau.strip().split("-")
        if len(bornes) != 2:
            continue
        try:
            debut = datetime.strptime(bornes[0].strip(), "%H:%M").time()
            fin = datetime.strptime(bornes[1].strip(), "%H:%M").time()
        except ValueError:
            continue
        if fin > debut:
            pauses.append((debut, fin))
    return sorted(pauses)


def normalize_breaks(value):
    """Valide et remet en forme le reglage des pauses courtes.

    :param value: texte saisi ('10:30-10:45, 16:00-16:15', vide autorise)
    :return: texte normalise, plages triees
    :raises ValueError: un morceau n'est pas une plage HH:MM-HH:MM valide
    """
    morceaux = [part for part in str(value or "").split(",") if part.strip()]
    pauses = parse_breaks(value)
    if len(pauses) != len(morceaux):
        raise ValueError("Pauses attendues au format HH:MM-HH:MM, separees par des virgules.")
    return ", ".join(f"{debut:%H:%M}-{fin:%H:%M}" for debut, fin in pauses)


def _windows(day, space=PRO):
    """Retourne les fenetres de la journee pour un espace.

    Pro : matin et apres-midi, pauses courtes retirees ; aucune un jour non
    ouvre. Perso : la fenetre perso si les horaires perso sont actives.

    :return: liste de tuples (debut, fin, etiquette)
    """
    if space == PERSO:
        return _perso_windows(day, working=workdays.is_working_day(day))
    if not workdays.is_working_day(day):
        return []

    start = _parse_time(setting.get("work_start"), "08:30")
    end = _parse_time(setting.get("work_end"), "18:00")
    lunch_start = _parse_time(setting.get("lunch_start"), "12:30")
    lunch_end = _parse_time(setting.get("lunch_end"), "13:30")

    morning = (datetime.combine(day, start), datetime.combine(day, lunch_start), "morning")
    afternoon = (datetime.combine(day, lunch_end), datetime.combine(day, end), "afternoon")
    fenetres = [window for window in (morning, afternoon) if window[1] > window[0]]

    pauses = [
        (datetime.combine(day, debut), datetime.combine(day, fin))
        for debut, fin in parse_breaks(setting.get("work_breaks"))
    ]
    return event_model.subtract(fenetres, event_model.merge_intervals(pauses)) if pauses else fenetres


def perso_hours_enabled():
    """Indique si l'espace perso a ses propres horaires (soir et jours non ouvres)."""
    return setting.get("perso_hours_enabled") == "1"


def capacity(day, space=PRO):
    """Minutes de travail d'un jour dans un espace, agenda deduit.

    :param day: date examinee
    :param space: 'pro' ou 'perso'
    :return: minutes (0 un jour sans fenetre pro), ou None en perso sans horaires
    """
    if space == PERSO and not perso_hours_enabled():
        return None
    free_windows, _busy = _free_windows(day, space)
    if space == PERSO and not free_windows:
        return None
    return _total(free_windows)


def _perso_windows(day, working):
    """Fenetre reservee aux taches perso, ou aucune si l'option est coupee."""
    if not perso_hours_enabled():
        return []
    if working:
        debut = _parse_time(setting.get("perso_start"), "19:00")
        fin = _parse_time(setting.get("perso_end"), "22:00")
    else:
        debut = _parse_time(setting.get("perso_offday_start"), "09:00")
        fin = _parse_time(setting.get("perso_offday_end"), "18:00")
    fenetre = (datetime.combine(day, debut), datetime.combine(day, fin), PERSO_WINDOW)
    return [fenetre] if fenetre[1] > fenetre[0] else []


def _minutes(debut, fin):
    """Minutes entieres entre deux instants (0 si fin avant debut)."""
    return max(0, int((fin - debut).total_seconds() // 60))


def _total(fenetres):
    """Somme des minutes de fenetres (debut, fin, etiquette)."""
    return sum(_minutes(debut, fin) for debut, fin, _ in fenetres)


def _free_windows(day, space=PRO):
    """Retourne les fenetres restantes une fois l'agenda retire.

    Une reunion de 14 h a 16 h coupe l'apres-midi en deux fragments, qui
    gardent l'etiquette de leur fenetre mere. Les fragments trop courts pour
    commencer quoi que ce soit sont ecartes : ils sont bel et bien
    indisponibles, les garder gonflerait la capacite.

    :return: (fenetres libres, minutes retirees par l'agenda)
    """
    fenetres = _windows(day, space)
    occupe = event_model.busy_intervals(day)
    restantes = event_model.subtract(fenetres, occupe) if occupe else fenetres
    libres = [fenetre for fenetre in restantes if _minutes(fenetre[0], fenetre[1]) >= MIN_SLOT_MIN]
    return libres, max(0, _total(fenetres) - _total(libres))


def _raw_duration(task):
    """Duree estimee d'une tache, sans marge."""
    return int(task.get("estimate_min") or DEFAULT_ESTIMATE_MIN)


def _padded_duration(task, buffer_pct):
    """Ajoute la marge de securite a la duree estimee d'une tache."""
    return max(MIN_SLOT_MIN, round(_raw_duration(task) * (1 + buffer_pct / 100)))


def _eligible(tasks, day, horizon_days):
    """Retient les taches a planifier : en retard, du jour, ou proches.

    Les taches sans echeance entrent aussi : ce sont elles qui remplissent
    les creneaux restants une fois les urgences placees.
    """
    limit = (day + timedelta(days=horizon_days)).isoformat()
    retained = []

    parents = _parent_ids(tasks)
    for task in tasks:
        if task["status"] != "todo" or task["id"] in parents:
            continue
        if task["deadline"] and task["deadline"] > limit:
            continue
        retained.append(task)

    return retained


def _parent_ids(tasks):
    """Taches detaillees en etapes ouvertes : elles sont planifiees par leurs etapes.

    Les placer aussi compterait deux fois le meme travail.
    """
    return {task.get("parent_id") for task in tasks if task["status"] == "todo"}


def _blocked_by_sibling(task, pending, placed_ids):
    """Indique qu'une etape anterieure de la meme capture n'est pas encore placee.

    L'IA emet les taches d'une capture dans l'ordre logique (reproduire, puis
    corriger, puis tester) : leur ordre de creation fait donc foi. Sans cette
    regle, le score seul pourrait faire tester un correctif avant de l'ecrire.
    """
    capture_id = task.get("capture_id")
    if not capture_id:
        return False

    return any(
        other["id"] < task["id"]
        and other["id"] not in placed_ids
        and other.get("capture_id") == capture_id
        for other in pending
    )


def _minutes_after(fenetres, after):
    """Minutes des fenetres encore a venir apres un instant (toutes si after vaut None)."""
    total = 0
    for debut, fin, _etiquette in fenetres:
        if after is not None:
            debut = max(debut, after)
        total += _minutes(debut, fin)
    return total


def free_minutes(day, after=None, space=PRO):
    """Retourne le temps libre d'une journee, agenda deduit.

    :param day: journee examinee
    :param after: instant a partir duquel compter ; le temps deja ecoule de
        la journee en cours n'est plus disponible
    :param space: espace dont on lit les fenetres (pro par defaut)
    :return: minutes libres, fragments trop courts exclus
    """
    fenetres, _ = _free_windows(day, space)
    return _minutes_after(fenetres, after)


def padded_duration(task):
    """Duree a reserver pour une tache : estimation, marge comprise."""
    return _padded_duration(task, setting.get_float("plan_buffer_pct"))


def reserved_duration(task):
    """Duree comptee au prevu : marge comprise en pro, estimation seule en perso."""
    if task.get("space") == PERSO:
        return _raw_duration(task)
    return padded_duration(task)


def free_slots(day=None, min_minutes=30, space=PRO):
    """Retourne les trous exploitables d'une journee de travail, agenda deduit.

    Repond a la question « quand suis-je libre ? » sans rien planifier : ce
    sont les fenetres de travail restantes, pas les creneaux du plan.

    :param day: journee a examiner (defaut : aujourd'hui)
    :param min_minutes: duree en dessous de laquelle un trou est ignore
    :param space: espace dont on lit les fenetres (pro par defaut)
    :return: liste de {'start', 'end', 'duration_min', 'window'}
    """
    day = day or date.today()
    fenetres, _ = _free_windows(day, space)

    creneaux = []
    for debut, fin, etiquette in fenetres:
        duree = _minutes(debut, fin)
        if duree < min_minutes:
            continue
        creneaux.append(
            {
                "start": debut.strftime("%H:%M"),
                "end": fin.strftime("%H:%M"),
                "duration_min": duree,
                "window": etiquette,
            }
        )

    return creneaux


def _slot_order(slot):
    """Cle de tri d'un creneau : a son heure, ceux qui ne tiennent plus a la fin."""
    return (slot.get("start") is None, slot.get("start") or "")


def timeline(plan):
    """Fusionne creneaux de travail et evenements en un seul fil horaire.

    L'interface et le point du matin doivent montrer la journee telle qu'elle
    se deroule : une reunion entre deux taches, pas deux listes separees.
    Les creneaux sans heure (perso sans horaires, ou qui ne tiennent plus
    aujourd'hui) passent en fin de fil.

    :param plan: retour de build_plan
    :return: liste d'entrees {'kind': 'task'|'event', 'start', 'end', ...} triees
    """
    entrees = []

    for creneau in plan.get("slots", []):
        entrees.append({**creneau, "kind": "task"})

    for evenement in plan.get("events", []):
        entrees.append(
            {
                "kind": "event",
                "start": evenement["starts_at"][11:16],
                "end": evenement["ends_at"][11:16],
                "event": evenement,
            }
        )

    return sorted(entrees, key=_slot_order)


def _done_in_space(day, space):
    """Taches de l'espace terminees ce jour-la."""
    return [task for task in task_model.list_done_on(day.isoformat()) if task.get("space") == space]


def _consume(fenetres, cursors, minutes):
    """Avance les curseurs des fenetres du temps deja consomme dans la journee.

    Le travail fait aujourd'hui a occupe une part de la capacite : sans cette
    reservation, chaque tache cochee ferait entrer une autre tache dans le
    plan et le prevu gonflerait au-dela de la journee.
    """
    for index, (_debut, fin, _etiquette) in enumerate(fenetres):
        if minutes <= 0:
            break
        pris = min(_minutes(cursors[index], fin), minutes)
        cursors[index] += timedelta(minutes=pris)
        minutes -= pris


def _retime(slots, fenetres, start_at=None):
    """Recale des creneaux, dans leur ordre, sur des fenetres a partir d'un instant.

    Un creneau qui ne tient plus d'ici la fin des fenetres reste dans le plan
    (il fait partie du prevu) mais perd son heure et porte behind=True.

    :param slots: creneaux du plan, dans l'ordre voulu (modifies sur place)
    :param fenetres: fenetres libres (debut, fin, etiquette)
    :param start_at: instant avant lequel rien n'est place (None : debut des fenetres)
    :return: les creneaux recales
    """
    cursors = [max(debut, start_at) if start_at else debut for debut, _fin, _etiquette in fenetres]
    for slot in slots:
        duree = slot["duration_min"]
        # Premiere fenetre ou le creneau tient encore : une longue tache qui ne
        # rentre nulle part ne doit pas pousser hors delai les suivantes.
        index = next(
            (i for i, (_debut, fin, _etiquette) in enumerate(fenetres) if _minutes(cursors[i], fin) >= duree),
            None,
        )
        if index is None:
            slot.update(start=None, end=None, behind=True)
            continue
        debut = cursors[index]
        cursors[index] = debut + timedelta(minutes=duree)
        slot.update(
            start=debut.strftime("%H:%M"),
            end=cursors[index].strftime("%H:%M"),
            window=fenetres[index][2],
            behind=False,
        )
    slots.sort(key=_slot_order)
    return slots


def _plan_events(day, space, fenetres):
    """Evenements a montrer dans le plan d'un espace.

    Ceux de l'espace, plus ceux de l'autre espace qui mordent sur ses
    fenetres : ils expliquent une capacite reduite.
    """
    result = []
    for evenement in event_model.list_for_day(day, space_model.ALL):
        if evenement.get("space") == space:
            result.append(evenement)
            continue
        debut = datetime.strptime(evenement["starts_at"], event_model.STAMP_FORMAT)
        fin = datetime.strptime(evenement["ends_at"], event_model.STAMP_FORMAT)
        if any(debut < f_fin and fin > f_debut for f_debut, f_fin, _ in fenetres):
            result.append(evenement)
    return result


def build_plan(day=None, space=PRO, now=None):
    """Construit le plan d'une journee pour un espace.

    :param day: date a planifier (defaut : aujourd'hui)
    :param space: 'pro' ou 'perso'
    :param now: instant present (defaut : maintenant), pour recaler aujourd'hui
    :return: dictionnaire {date, space, timed, slots, overflow, capacity_min,
        planned_min (reste planifie), done_min (fait du jour), forecast_min
        (prevu = fait + reste), buffer_min (part de marge du prevu),
        free_left_min (temps dispo restant aujourd'hui, sinon None),
        behind_min (reste qui ne tient plus aujourd'hui), load_pct, ...}
    """
    day = day or date.today()
    now = now or datetime.now()
    if space == PERSO:
        return _build_perso(day, now)
    return _build_pro(day, now)


def _build_pro(day, now):
    """Plan pro : les taches pro remplissent les heures de travail."""
    buffer_pct = setting.get_float("plan_buffer_pct")
    horizon = setting.get_int("plan_horizon_days")
    is_today = day == now.date()

    open_tasks = task_model.list_tasks(status="todo", space=PRO)
    pending = _eligible(open_tasks, day, horizon)
    placed_ids = set()
    slots = []

    # La capacite du jour est ce qui reste apres l'agenda et les pauses.
    free_windows, busy_min = _free_windows(day, PRO)
    capacity_min = _total(free_windows)

    done = _done_in_space(day, PRO) if is_today else []
    done_min = sum(_padded_duration(task, buffer_pct) for task in done)
    cursors = [window_start for window_start, _end, _label in free_windows]
    _consume(free_windows, cursors, done_min)

    # Les taches epinglees passent d'abord, dans l'ordre choisi : c'est le
    # choix de l'utilisateur, il prime sur le score, l'horizon et l'ordre des
    # etapes d'une capture.
    pinned = _pinned(open_tasks, day)
    for task in pinned:
        duration = _padded_duration(task, buffer_pct)
        for index, (_start, window_end, label) in enumerate(free_windows):
            if _minutes(cursors[index], window_end) < duration:
                continue
            slots.append(_slot(task, cursors[index], duration, label, day, pinned=True))
            placed_ids.add(task["id"])
            cursors[index] += timedelta(minutes=duration)
            break

    pending = pending + [
        task for task in pinned if task["id"] not in {item["id"] for item in pending}
    ]

    for index, (_window_start, window_end, label) in enumerate(free_windows):
        # Une tache est placee a la fois : liberer une etape peut debloquer la
        # suivante de la meme capture, donc le classement est refait a chaque tour.
        while True:
            remaining = _minutes(cursors[index], window_end)
            if remaining < MIN_SLOT_MIN:
                break

            available = [
                task
                for task in pending
                if task["id"] not in placed_ids
                and not _blocked_by_sibling(task, pending, placed_ids)
            ]

            chosen = None
            for task in scheduler.rank(available, label, day):
                if _padded_duration(task, buffer_pct) <= remaining:
                    chosen = task
                    break

            if chosen is None:
                break

            duration = _padded_duration(chosen, buffer_pct)
            slots.append(_slot(chosen, cursors[index], duration, label, day))
            placed_ids.add(chosen["id"])
            cursors[index] += timedelta(minutes=duration)

    slots.sort(key=_slot_order)
    free_left_min = None
    if is_today:
        # Le reste se fait a partir de maintenant, pas au debut de la journee.
        _retime(slots, free_windows, now)
        free_left_min = _minutes_after(free_windows, now)

    overflow = scheduler.rank(
        [task for task in pending if task["id"] not in placed_ids], None, day
    )
    planned_min = sum(slot["duration_min"] for slot in slots)
    raw_min = sum(_raw_duration(slot["task"]) for slot in slots) + sum(_raw_duration(task) for task in done)

    return _summary(
        day, PRO, slots, overflow, capacity_min, planned_min, done_min,
        buffer_min=max(0, planned_min + done_min - raw_min),
        free_left_min=free_left_min,
        extra={
            "timed": True,
            "buffer_pct": buffer_pct,
            "events": _plan_events(day, PRO, _windows(day, PRO)),
            "busy_min": busy_min,
            "day_off": workdays.day_off_reason(day),
            "pinned_count": len(pinned),
        },
    )


def _build_perso(day, now):
    """Plan perso : taches retenues pour le jour, comptees a leur duree estimee."""
    horizon = setting.get_int("plan_horizon_days")
    is_today = day == now.date()
    limit = (day + timedelta(days=horizon)).isoformat()

    open_tasks = task_model.list_tasks(status="todo", space=PERSO)
    parents = _parent_ids(open_tasks)
    pinned = _pinned(open_tasks, day)
    pinned_ids = {task["id"] for task in pinned}
    due = [
        task
        for task in open_tasks
        if task["status"] == "todo"
        and task["id"] not in parents
        and task["id"] not in pinned_ids
        and task["deadline"]
        and task["deadline"] <= limit
    ]
    chosen = pinned + scheduler.rank(due, None, day)
    chosen_ids = {task["id"] for task in chosen}
    # Le reste n'est pas du : il attend d'etre choisi (« Aujourd'hui »).
    overflow = scheduler.rank(
        [
            task
            for task in open_tasks
            if task["status"] == "todo" and task["id"] not in parents and task["id"] not in chosen_ids
        ],
        None,
        day,
    )

    slots = [
        _slot(task, None, _raw_duration(task), PERSO_WINDOW, day, pinned=task["id"] in pinned_ids)
        for task in chosen
    ]
    free_windows, busy_min = _free_windows(day, PERSO) if perso_hours_enabled() else ([], 0)
    timed = bool(free_windows)
    free_left_min = None
    if timed:
        _retime(slots, free_windows, now if is_today else None)
        free_left_min = _minutes_after(free_windows, now) if is_today else None

    done = _done_in_space(day, PERSO) if is_today else []
    planned_min = sum(slot["duration_min"] for slot in slots)

    return _summary(
        day, PERSO, slots, overflow,
        capacity_min=_total(free_windows) if timed else None,
        planned_min=planned_min,
        done_min=sum(_raw_duration(task) for task in done),
        buffer_min=0,
        free_left_min=free_left_min,
        extra={
            "timed": timed,
            "buffer_pct": 0,
            "events": _plan_events(day, PERSO, _windows(day, PERSO)),
            "busy_min": busy_min,
            "day_off": None,
            "pinned_count": len(pinned),
        },
    )


def _summary(day, space, slots, overflow, capacity_min, planned_min, done_min, buffer_min, free_left_min, extra):
    """Assemble le retour de build_plan et ses chiffres derives."""
    forecast_min = done_min + planned_min
    return {
        "date": day.isoformat(),
        "space": space,
        "slots": slots,
        "overflow": overflow,
        "capacity_min": capacity_min,
        "planned_min": planned_min,
        "done_min": done_min,
        "forecast_min": forecast_min,
        "buffer_min": buffer_min,
        "free_left_min": free_left_min,
        # Somme des creneaux sans place : la fragmentation des fenetres compte.
        "behind_min": sum(slot["duration_min"] for slot in slots if slot.get("behind")),
        "load_pct": round(forecast_min / capacity_min * 100) if capacity_min else 0,
        **extra,
    }


def build_plans(day=None, now=None):
    """Plans pro et perso d'une journee, indexes par espace."""
    return {space: build_plan(day, space, now) for space in space_model.SPACES}


def _pinned(open_tasks, day):
    """Taches ouvertes epinglees sur ce jour, dans l'ordre choisi.

    Une tache decoupee en etapes ouvertes cede sa place a ses etapes, dans
    leur ordre : la placer en bloc compterait deux fois le meme travail.
    """
    jour = day.isoformat()
    etapes = {}
    for task in open_tasks:
        if task.get("parent_id"):
            etapes.setdefault(task["parent_id"], []).append(task)

    epinglees = sorted(
        (task for task in open_tasks if task.get("pinned_day") == jour),
        key=lambda task: (task.get("pinned_order") or 0, task["id"]),
    )
    ordre, vus = [], set()
    for task in epinglees:
        remplacement = sorted(
            etapes.get(task["id"], []), key=lambda etape: (etape.get("position") or 0, etape["id"])
        ) or [task]
        for item in remplacement:
            if item["id"] not in vus:
                vus.add(item["id"])
                ordre.append(item)
    return ordre


def _slot(task, start, duration, label, day, pinned=False):
    """Construit un creneau du plan pour une tache placee a partir de start.

    start vaut None pour un creneau sans heure (perso sans horaires).
    """
    return {
        "start": start.strftime("%H:%M") if start else None,
        "end": (start + timedelta(minutes=duration)).strftime("%H:%M") if start else None,
        "duration_min": duration,
        "window": label,
        "task": task,
        "score": scheduler.score(task, day),
        "energy_bonus": 0 if pinned or label == PERSO_WINDOW else scheduler.ENERGY_BONUS.get(label, {}).get(
            task.get("energy") or "med", 0
        ),
        "pinned": pinned,
        "behind": False,
    }


def day_review(day):
    """Vue d'un jour passe : ce qui a ete boucle, et ce qu'on a pu oublier de cocher.

    Planifier un jour ecoule n'a pas de sens : le plan recalcule y placerait
    les taches ouvertes d'aujourd'hui.

    :return: {date, past, done, open, events, done_min}
    """
    jour = day.isoformat()
    done = task_model.list_done_on(jour)
    return {
        "date": jour,
        "past": True,
        "done": done,
        "open": task_model.list_open_on(jour),
        "events": event_model.list_for_day(day, space_model.ALL),
        "done_min": sum(int(task.get("estimate_min") or 0) for task in done),
        "tracked_min": sum(int(task.get("tracked_min") or 0) for task in done),
        "day_off": workdays.day_off_reason(day),
    }


def _window_of(moment, windows):
    """Periode (matin, apres-midi) a laquelle rattacher un instant de la journee.

    Regle : la premiere fenetre qui n'est pas encore finie a cet instant.
    Avant le debut de journee, c'est donc le matin ; pendant la pause
    dejeuner, l'apres-midi (le travail coche a la reprise s'y lit) ; apres la
    fin de journee, la derniere fenetre. Jour non ouvre : aucune periode.

    :param moment: datetime de l'instant a ranger
    :param windows: retour de _windows(day)
    :return: 'morning', 'afternoon' ou None
    """
    if not windows:
        return None
    for _start, end, label in windows:
        if moment < end:
            return label
    return windows[-1][2]


def done_today(day):
    """Taches terminees ce jour-la, avec l'heure et le temps passe ce jour-la.

    Sert a afficher, sur demande, le travail deja fait dans le fil du plan.
    Le temps suivi de list_done_on couvre toute la vie de la tache : ici on
    ne compte que les sessions terminees du jour, lues en une seule requete.

    :param day: date examinee (le plan ne l'appelle que pour aujourd'hui)
    :return: liste de taches enrichies de 'at' (HH:MM : debut de la premiere
        session du jour, sinon heure de cloture), 'tracked_today_min' et
        'window', triee par heure
    """
    jour = day.isoformat()
    first_start, tracked = {}, {}
    # Sessions deja triees par debut croissant : la premiere vue est la plus tot.
    for item in session_model.list_sessions(jour, jour):
        first_start.setdefault(item["task_id"], item["started_at"])
        tracked[item["task_id"]] = tracked.get(item["task_id"], 0) + int(item["duration_min"] or 0)

    windows = _windows(day, PRO)
    result = []
    for task in task_model.list_done_on(jour):
        moment = datetime.fromisoformat(first_start.get(task["id"]) or task["done_at"])
        result.append(
            {
                **task,
                "at": moment.strftime("%H:%M"),
                "tracked_today_min": tracked.get(task["id"], 0),
                "window": PERSO_WINDOW if task.get("space") == PERSO else _window_of(moment, windows),
            }
        )
    return sorted(result, key=lambda task: task["at"])


def minutes_by_space(tasks):
    """Duree comptee au prevu de taches, repartie par espace (voir reserved_duration).

    :param tasks: taches (dictionnaires portant 'space')
    :return: {'pro': minutes, 'perso': minutes}
    """
    result = dict.fromkeys(space_model.SPACES, 0)
    for task in tasks:
        if task.get("space") in result:
            result[task["space"]] += reserved_duration(task)
    return result


def day_progress(day=None, space=None):
    """Avancement d'un jour, affiche par l'anneau du logo.

    Minutes des taches terminees ce jour-la, rapportees a ces minutes plus
    celles encore planifiees, comptees comme le prevu du plan de chaque
    espace (marge comprise en pro, estimation seule en perso). Un jour passe n'est pas
    replanifie : on le rapporte a la charge notee ce jour-la (models.plan_day).

    :param day: date examinee (defaut : aujourd'hui)
    :param space: 'pro', 'perso', ou None pour les deux espaces
    :return: {date, space, pct (0-100, None si aucun plan n'a ete note ce
        jour passe), done_min, planned_min (minutes encore planifiees),
        by_space (False si le jour passe n'a que son total note : le
        chiffre porte alors sur les deux espaces)}
    """
    today = date.today()
    day = day or today
    result = {"date": day.isoformat(), "space": space, "by_space": True}
    if day < today:
        result.update(_past_progress(day, space, task_model.list_done_on(day.isoformat())))
        return result

    done_min = planned_min = 0
    for espace in ([space] if space else space_model.SPACES):
        plan = build_plan(day, espace)
        done_min += plan["done_min"]
        planned_min += plan["planned_min"]
    total = done_min + planned_min
    result.update(pct=round(done_min / total * 100) if total else 0, done_min=done_min, planned_min=planned_min)
    return result


def _past_progress(day, space, done):
    """Avancement d'un jour passe : fait / charge notee ce jour-la.

    La charge notee comprend deja les taches bouclees au moment de la trace ;
    celles bouclees ensuite (ou hors plan) l'augmentent d'autant, pour ne
    jamais depasser 100 %.

    :return: {pct, done_min, planned_min, by_space}
    """
    key = day.isoformat()
    record = plan_day_model.between(key, key).get(key)
    detail = record.get(f"planned_{space}_min") if record and space else None
    by_space = space is not None and detail is not None
    if by_space:
        done_min, planned = minutes_by_space(done)[space], detail
    else:
        done_min = sum(minutes_by_space(done).values())
        planned = record["planned_min"] if record else None
    if planned is None:
        return {"pct": None, "done_min": done_min, "planned_min": None, "by_space": by_space or space is None}
    total = max(planned, done_min)
    return {
        "pct": round(done_min / total * 100) if total else 0,
        "done_min": done_min,
        "planned_min": total - done_min,
        "by_space": by_space or space is None,
    }
