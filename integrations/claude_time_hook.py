"""Hook Claude Code de fin de tour : compte le temps des sessions dans NOMAIA.

A chaque fin de reponse (evenement Stop), le hook mesure le tour a l'horloge
d'apres la transcription et l'envoie a NOMAIA (/api/agent/tasks/<id>/turn)
sur la derniere tache que la session a creee, consultee ou mise a jour :

- le tour : de la demande (ou de la notification qui l'a lance) a maintenant ;
- l'ecart depuis le tour precedent : le temps passe par l'utilisateur entre
  deux messages (test, build). NOMAIA le compte sous le seuil reglable
  claude_gap_max_min, et n'en garde que quelques minutes au-dela (pause).

Le temps d'un tour sans tache active est mis de cote, puis rattache a la
premiere tache que la session ouvre. Les minutes declarees a la main dans le
tour (nomaia_log_work) sont deduites : rien n'est compte deux fois.

Installation, une fois, dans le settings.json du profil Claude Code :

    "hooks": {"Stop": [{"hooks": [{"type": "command",
        "command": "python <chemin>/claude_time_hook.py", "timeout": 20}]}]}

A declarer une seule fois (profil OU projet) : deux hooks sur la meme
session compteraient chaque tour deux fois.

Cle : variable NOMAIA_AGENT_KEY, sinon celle du serveur MCP « nomaia »
enregistre dans la configuration du profil (.claude.json). Adresse :
NOMAIA_URL, sinon http://127.0.0.1:5555. Bibliotheque standard uniquement.
Le hook ne bloque jamais Claude Code : toute erreur part sur stderr.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:5555"
HTTP_TIMEOUT_S = 8

# Outils qui designent la tache active de la session.
TASK_TOOLS = ("nomaia_create_task", "nomaia_update_task", "nomaia_get_task", "nomaia_log_work")

# Un etat plus vieux que ce delai appartient a une autre journee : le temps
# mis de cote sans tache est abandonne plutot que rattache au hasard.
STALE_STATE = timedelta(hours=12)

# Plafond d'un tour : au-dela, l'horodatage est incoherent (horloge, reprise).
MAX_TURN_S = 10 * 3600

# Travail mis de cote sans tache : au plus ce temps est rattache a la premiere
# tache ouverte ensuite (les questions sans livrable ne doivent pas gonfler
# une tache ouverte des heures plus tard).
MAX_PENDING_S = 30 * 60


def log(message):
    """Diagnostic sur stderr : Claude Code n'affiche pas stdout d'un hook Stop."""
    sys.stderr.write(f"[nomaia-temps] {message}\n")


def parse_ts(value):
    """Horodatage ISO d'une transcription (UTC, suffixe Z) en datetime aware, ou None."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _blocks(entry):
    """Blocs de contenu d'un enregistrement (liste vide pour un texte simple)."""
    contenu = (entry.get("message") or {}).get("content")
    return contenu if isinstance(contenu, list) else []


def is_trigger(entry):
    """Enregistrement qui lance un tour : message de l'utilisateur ou notification.

    Les retours d'outils (type user, mais uniquement des tool_result) et les
    messages systeme (isMeta) ne lancent pas de tour.
    """
    if entry.get("type") != "user" or entry.get("isMeta"):
        return False
    contenu = (entry.get("message") or {}).get("content")
    if isinstance(contenu, str):
        return bool(contenu.strip())
    return any(bloc.get("type") == "text" for bloc in _blocks(entry))


def _tool_name(name):
    """Nom court d'un outil MCP (mcp__nomaia__nomaia_get_task -> nomaia_get_task)."""
    return str(name or "").rsplit("__", 1)[-1]


def _result_task_id(entry, tool_use_id):
    """Identifiant de la tache creee, lu dans le retour d'un nomaia_create_task."""
    for bloc in _blocks(entry):
        if bloc.get("type") != "tool_result" or bloc.get("tool_use_id") != tool_use_id:
            continue
        contenu = bloc.get("content")
        texte = contenu if isinstance(contenu, str) else "".join(
            part.get("text", "") for part in (contenu or []) if isinstance(part, dict)
        )
        try:
            created = json.loads(texte).get("created") or {}
        except (ValueError, AttributeError):
            return None
        return created.get("id")
    return None


def _failed_results(entries):
    """Identifiants des appels d'outils dont le retour est en erreur."""
    return {
        bloc.get("tool_use_id")
        for entry in entries if entry.get("type") == "user"
        for bloc in _blocks(entry) if bloc.get("type") == "tool_result" and bloc.get("is_error")
    }


def active_task(entries):
    """Derniere tache designee par la session, et position de sa cloture eventuelle.

    :return: (task_id ou None, index de l'appel qui l'a close ou None)
    """
    task_id, closed_at = None, None
    creations = {}
    for index, entry in enumerate(entries):
        if entry.get("type") == "user":
            for tool_use_id, _ in list(creations.items()):
                found = _result_task_id(entry, tool_use_id)
                if found:
                    task_id, closed_at = int(found), None
                    creations.pop(tool_use_id)
            continue
        for bloc in _blocks(entry):
            if bloc.get("type") != "tool_use":
                continue
            name = _tool_name(bloc.get("name"))
            if name not in TASK_TOOLS:
                continue
            entree = bloc.get("input") or {}
            if name == "nomaia_create_task":
                creations[bloc.get("id")] = True
            elif entree.get("task_id"):
                task_id = int(entree["task_id"])
                closed_at = index if str(entree.get("status", "")).lower() == "done" else None
    return task_id, closed_at


def logged_minutes(entries, start, task_id):
    """Minutes declarees a la main (nomaia_log_work) sur task_id depuis la position start.

    Un appel refuse (retour en erreur) ou visant une autre tache n'est pas deduit.
    """
    echecs = _failed_results(entries[start:])
    total = 0
    for entry in entries[start:]:
        for bloc in _blocks(entry):
            if bloc.get("type") != "tool_use" or _tool_name(bloc.get("name")) != "nomaia_log_work":
                continue
            entree = bloc.get("input") or {}
            if bloc.get("id") in echecs or str(entree.get("task_id")) != str(task_id):
                continue
            try:
                total += int(entree.get("minutes") or 0)
            except (TypeError, ValueError):
                continue
    return total


def compute_turn(entries, last_stop, now):
    """Mesure le tour qui vient de finir.

    :param entries: enregistrements de la transcription, dans l'ordre
    :param last_stop: fin du tour precedent (datetime aware) ou None
    :param now: fin de ce tour (datetime aware)
    :return: {task_id, closed, work_s, gap_s} ou None si aucun tour n'est
        reperable ; closed : la tache designee a ete close avant ce tour
    """
    start = None
    for index, entry in enumerate(entries):
        moment = parse_ts(entry.get("timestamp"))
        if not moment or not is_trigger(entry):
            continue
        if last_stop is None:
            start = index  # premier passage : le dernier message fait foi
        elif moment > last_stop:
            start = index
            break
    if start is None:
        return None

    debut = parse_ts(entries[start].get("timestamp"))
    task_id, closed_at = active_task(entries)
    closed = closed_at is not None and closed_at < start
    if closed:
        task_id = None  # tache close lors d'un tour precedent : plus de tache active
    deja = logged_minutes(entries, start, task_id) * 60 if task_id else 0
    work_s = (now - debut).total_seconds() - deja
    gap_s = (debut - last_stop).total_seconds() if last_stop else 0
    return {
        "task_id": task_id,
        "closed": closed,
        "work_s": int(min(max(work_s, 0), MAX_TURN_S)),
        "gap_s": int(max(gap_s, 0)),
    }


def config_dir():
    """Dossier de configuration du profil Claude Code (CLAUDE_CONFIG_DIR ou ~/.claude)."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def mcp_env():
    """Variables du serveur MCP « nomaia » declarees dans la configuration du profil."""
    candidats = [config_dir() / ".claude.json", Path.home() / ".claude.json"]
    for chemin in candidats:
        try:
            data = json.loads(chemin.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        # Serveur declare pour l'utilisateur, sinon dans l'un des projets.
        portees = [data] + list((data.get("projects") or {}).values())
        for portee in portees:
            serveur = ((portee or {}).get("mcpServers") or {}).get("nomaia") or {}
            if (serveur.get("env") or {}).get("NOMAIA_AGENT_KEY"):
                return serveur["env"]
    return {}


def connection():
    """(adresse de NOMAIA, cle des sessions) ; cle vide si introuvable."""
    env = None
    cle = os.environ.get("NOMAIA_AGENT_KEY", "").strip()
    url = os.environ.get("NOMAIA_URL", "").strip()
    if not cle or not url:
        env = mcp_env()
    cle = cle or str(env.get("NOMAIA_AGENT_KEY", "")).strip()
    url = url or str((env or {}).get("NOMAIA_URL", "")).strip() or DEFAULT_URL
    return url.rstrip("/"), cle


def post_turn(task_id, work_s, gap_s, carry_s):
    """Envoie un tour a NOMAIA. :return: reponse JSON. :raises OSError: echec."""
    url, cle = connection()
    if not cle:
        raise OSError("cle NOMAIA_AGENT_KEY introuvable")
    corps = json.dumps({"work_s": work_s, "gap_s": gap_s, "carry_s": carry_s}).encode("utf-8")
    requete = urllib.request.Request(f"{url}/api/agent/tasks/{int(task_id)}/turn", data=corps, method="POST")
    requete.add_header("Authorization", "Bearer " + cle)
    requete.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(requete, timeout=HTTP_TIMEOUT_S) as reponse:
            return json.loads(reponse.read().decode("utf-8"))
    except urllib.error.HTTPError as erreur:
        raise OSError(f"NOMAIA a repondu HTTP {erreur.code}")
    except (urllib.error.URLError, ValueError) as erreur:
        raise OSError(f"NOMAIA injoignable ({erreur})")


def state_path(session_id):
    """Fichier d'etat d'une session (fin du dernier tour, reliquats)."""
    nom = "".join(c for c in str(session_id) if c.isalnum() or c in "-_") or "inconnue"
    return config_dir() / "nomaia-time" / f"{nom}.json"


def load_state(chemin, now):
    """Etat d'une session ; repart a zero s'il est absent, illisible ou trop vieux."""
    try:
        etat = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    last_stop = parse_ts(etat.get("last_stop"))
    if not last_stop or now - last_stop > STALE_STATE:
        return {"last_stop": etat.get("last_stop")} if last_stop else {}
    return etat


def save_state(chemin, etat):
    """Ecrit l'etat d'une session (erreurs ignorees : au pire un tour perdu)."""
    try:
        chemin.parent.mkdir(parents=True, exist_ok=True)
        chemin.write_text(json.dumps(etat), encoding="utf-8")
    except OSError as erreur:
        log(f"etat non enregistre : {erreur}")


def read_entries(transcript_path, max_bytes=4_000_000):
    """Fin de la transcription (une session longue depasse 10 Mo)."""
    chemin = Path(transcript_path)
    taille = chemin.stat().st_size
    with open(chemin, "rb") as fichier:
        if taille > max_bytes:
            fichier.seek(taille - max_bytes - 1)
            if fichier.read(1) != b"\n":
                fichier.readline()  # ligne coupee par la fenetre de lecture
        lignes = fichier.read().decode("utf-8", errors="replace").splitlines()
    entries = []
    for ligne in lignes:
        try:
            entries.append(json.loads(ligne))
        except ValueError:
            continue
    return entries


def handle(event, now=None, send=post_turn):
    """Traite un evenement Stop : mesure le tour, l'envoie, met l'etat a jour.

    :param event: JSON recu de Claude Code (session_id, transcript_path)
    :param send: fonction d'envoi (remplacee dans les tests)
    :return: etat enregistre, ou None si rien n'a ete fait
    """
    now = now or datetime.now(timezone.utc)
    if not event.get("session_id") or not event.get("transcript_path"):
        return None
    chemin = state_path(event["session_id"])
    etat = load_state(chemin, now)
    tour = compute_turn(read_entries(event["transcript_path"]), parse_ts(etat.get("last_stop")), now)
    if tour is None:
        # Transcription pas encore a jour ou tour introuvable : last_stop reste
        # en place, le tour sera mesure au prochain passage.
        return None
    etat["last_stop"] = now.isoformat()

    task_id = tour["task_id"]
    if task_id is None and not tour["closed"]:
        # Designation sortie de la fenetre de lecture (session longue) : la
        # tache retenue au tour precedent reste active.
        task_id = etat.get("task_id")
    etat["task_id"] = task_id
    if task_id is None:
        # Pas de tache : le travail attend la premiere tache ouverte (plafonne).
        etat["pending_work_s"] = min(int(etat.get("pending_work_s", 0)) + tour["work_s"], MAX_PENDING_S)
        save_state(chemin, etat)
        return etat

    work_s = tour["work_s"] + int(etat.get("pending_work_s", 0))
    gap_s = tour["gap_s"] + int(etat.get("pending_gap_s", 0))
    try:
        reponse = send(task_id, work_s, gap_s, int(etat.get("carry_s", 0)))
        etat.update(carry_s=int(reponse.get("carry_s", 0)), pending_work_s=0, pending_gap_s=0)
    except OSError as erreur:
        # NOMAIA arrete : le temps est garde pour le prochain tour.
        log(str(erreur))
        etat.update(pending_work_s=work_s, pending_gap_s=gap_s)
    save_state(chemin, etat)
    return etat


def main():
    """Point d'entree du hook : lit l'evenement sur stdin, ne bloque jamais."""
    try:
        brut = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        handle(json.loads(brut) if brut.strip() else {})
    except Exception as erreur:  # un hook ne doit jamais interrompre Claude Code
        log(f"tour non compte : {erreur}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
