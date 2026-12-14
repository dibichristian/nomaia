"""Journal des retours : erreurs captees, bugs et suggestions.

Trois natures (kind) :

- **error**      : erreur technique captee automatiquement (exception serveur,
  echec d'une tache de fond, erreur JavaScript du navigateur) ;
- **bug**        : dysfonctionnement signale par l'utilisateur ou une session Claude ;
- **suggestion** : idee d'amelioration.

Une erreur porte une empreinte (type d'exception et lieu, ou message type) :
la meme erreur repetee incremente `occurrences` au lieu d'ajouter une ligne.
Une erreur marquee traitee qui revient ouvre une nouvelle ligne (regression) ;
une erreur ignoree reste ignoree.

Les textes passent par services/secrets_guard.mask_secrets avant ecriture :
une trace d'exception ou un message saisi ne doit transporter aucun secret.
"""
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta

import config
from models import get_db
from models import space as space_model
from services import secrets_guard

VALID_KIND = ("error", "bug", "suggestion")
REPORT_KINDS = ("bug", "suggestion")
VALID_STATUS = ("open", "done", "ignored")
VALID_SOURCE = ("server", "background", "browser", "user", "claude")

TITLE_MAX = 200
DETAIL_MAX = 8000
CONTEXT_MAX = 2000

# Entrees closes (traitees ou ignorees) effacees apres ce delai.
RETENTION_DAYS = 90

# Plafond d'entrees ouvertes signalees (bugs, suggestions, erreurs du
# navigateur) : au-dela, un envoi en boucle est refuse au lieu de remplir la base.
MAX_OPEN_REPORTS = 500

# Une erreur ne doit jamais bloquer l'appelant : base verrouillee, on abandonne vite.
RECORD_TIMEOUT_S = 1.0

STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"

LIST_LIMIT = 300


class FeedbackError(ValueError):
    """Retour refuse (saisie invalide)."""


def _now():
    return datetime.now().strftime(STAMP_FORMAT)


def _mask(text, size):
    """Texte tronque, secrets masques ; None si vide."""
    if text in (None, ""):
        return None
    masque, _ = secrets_guard.mask_secrets(str(text))
    return masque[:size]


def _context_json(context):
    """Contexte serialise et borne (route, methode, page...), secrets masques."""
    if not context:
        return None
    texte = json.dumps(context, ensure_ascii=False, default=str)
    return _mask(texte, CONTEXT_MAX)


def _to_dict(row):
    """Ligne du journal en dictionnaire serialisable, contexte decode."""
    data = dict(row)
    try:
        data["context"] = json.loads(data["context"]) if data.get("context") else None
    except ValueError:
        pass  # contexte tronque : garde tel quel, lisible a l'oeil
    return data


def _hash(fingerprint):
    """Empreinte stockee sous forme de condensat : le message type d'origine
    peut contenir une valeur sensible, il ne doit pas etre relu tel quel."""
    if not fingerprint:
        return None
    return hashlib.sha256(str(fingerprint).encode("utf-8")).hexdigest()[:32]


def _bump(db, fingerprint, detail, context):
    """Incremente l'entree vivante de cette empreinte ; retourne son id, ou None."""
    existante = db.execute(
        "SELECT id FROM feedback WHERE fingerprint = ? AND status IN ('open', 'ignored')",
        (fingerprint,),
    ).fetchone()
    if existante is None:
        return None
    db.execute(
        "UPDATE feedback SET occurrences = occurrences + 1, last_seen = ?,"
        " detail = COALESCE(?, detail), context = COALESCE(?, context) WHERE id = ?",
        (_now(), detail, context, existante["id"]),
    )
    return existante["id"]


def _upsert(db, kind, source, title, detail, context, fingerprint, space):
    """Ajoute une entree, ou incremente celle de meme empreinte encore ouverte ou ignoree.

    :param fingerprint: empreinte en clair ; seul son condensat est stocke
    :return: identifiant de l'entree
    """
    empreinte = _hash(fingerprint)
    if empreinte:
        identifiant = _bump(db, empreinte, detail, context)
        if identifiant:
            return identifiant
    maintenant = _now()
    try:
        cursor = db.execute(
            "INSERT INTO feedback (kind, source, title, detail, context, fingerprint, space, first_seen, last_seen)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, source, title, detail, context, empreinte, space, maintenant, maintenant),
        )
    except sqlite3.IntegrityError:
        # Un autre ecrivain vient de creer l'entree vivante (index unique) : on l'incremente.
        return _bump(db, empreinte, detail, context)
    return cursor.lastrowid


def record_error(title, detail=None, context=None, fingerprint=None, source="server"):
    """Consigne une erreur technique, sur une connexion a part ; ne leve jamais.

    Appelee depuis le gestionnaire d'erreurs et le handler de journalisation,
    parfois hors requete (thread du worker) : elle ouvre sa propre connexion
    et avale tout echec, pour ne jamais masquer l'erreur d'origine.

    :return: identifiant de l'entree, ou None si l'ecriture a echoue
    """
    try:
        # Base absente (outil lance hors application, test sans base) : ne pas
        # en creer une vide en voulant y noter l'erreur.
        if not config.DB_PATH.exists():
            return None
        conn = sqlite3.connect(config.DB_PATH, timeout=RECORD_TIMEOUT_S)
        conn.row_factory = sqlite3.Row
        try:
            identifiant = _upsert(
                conn, "error", source if source in VALID_SOURCE else "server",
                _mask(title, TITLE_MAX) or "Erreur", _mask(detail, DETAIL_MAX),
                _context_json(context), fingerprint, None,
            )
            conn.commit()
            return identifiant
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - le journal ne doit jamais faire tomber l'appelant
        return None


def create(data, source="user", space=None):
    """Enregistre un bug ou une suggestion signale par l'utilisateur ou une session Claude.

    :param data: kind ('bug' ou 'suggestion'), title (obligatoire), detail, context (dict)
    :param source: 'user', 'claude' ou 'browser' (erreur JavaScript, kind 'error' admis)
    :param space: espace de l'entree ; defaut celui du perimetre
    :return: entree creee (ou incrementee pour une erreur deja connue)
    :raises FeedbackError: nature, titre ou source invalides
    """
    if source not in VALID_SOURCE:
        raise FeedbackError("Source inconnue.")
    kind = str(data.get("kind") or "").strip().lower()
    admis = VALID_KIND if source == "browser" else REPORT_KINDS
    if kind not in admis:
        raise FeedbackError("Nature attendue : " + ", ".join(admis) + ".")
    title = _mask(" ".join(str(data.get("title") or "").split()), TITLE_MAX)
    if not title:
        raise FeedbackError("Le titre est obligatoire.")
    context = data.get("context")
    if context is not None and not isinstance(context, dict):
        raise FeedbackError("Le contexte doit etre un objet.")
    # Une erreur du navigateur est technique : visible des deux espaces, comme celles du serveur.
    espace = None if kind == "error" else space_model.for_new(space)
    db = get_db()
    ouvertes = db.execute(
        "SELECT COUNT(*) FROM feedback WHERE status = 'open' AND source IN ('user', 'claude', 'browser')"
    ).fetchone()[0]
    if ouvertes >= MAX_OPEN_REPORTS:
        raise FeedbackError("Journal plein : traite ou ignore des entrées ouvertes avant d'en signaler d'autres.")
    identifiant = _upsert(
        db, kind, source, title, _mask(data.get("detail"), DETAIL_MAX), _context_json(context),
        data.get("fingerprint") if kind == "error" else None, espace,
    )
    db.commit()
    return get(identifiant)


def get(feedback_id):
    """Entree du journal, ou None."""
    row = get_db().execute("SELECT * FROM feedback WHERE id = ?", (feedback_id,)).fetchone()
    return _to_dict(row) if row else None


def visible(entry, space=None):
    """Indique si une entree est visible du perimetre (erreurs techniques : partout)."""
    return entry is not None and (entry.get("space") is None or space_model.visible(entry["space"], space))


def list_feedback(kind=None, status="open", space=None, limit=LIST_LIMIT):
    """Entrees du journal, la plus recente d'abord.

    :param kind: filtre de nature, None pour toutes
    :param status: 'open', 'done', 'ignored' ou None pour tous
    :param space: convention de models/space.py ; les erreurs techniques sont toujours visibles
    """
    clauses, params = [], []
    if kind:
        if kind not in VALID_KIND:
            raise FeedbackError("Nature inconnue.")
        clauses.append("kind = ?")
        params.append(kind)
    if status:
        if status not in VALID_STATUS:
            raise FeedbackError("Statut inconnu.")
        clauses.append("status = ?")
        params.append(status)
    espace = space_model.resolve(space)
    if espace:
        clauses.append("(space IS NULL OR space = ?)")
        params.append(espace)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = get_db().execute(
        f"SELECT * FROM feedback {where} ORDER BY last_seen DESC, id DESC LIMIT ?",
        (*params, int(limit)),
    ).fetchall()
    return [_to_dict(row) for row in rows]


def counts(space=None):
    """Entrees ouvertes par nature : {'error': n, 'bug': n, 'suggestion': n}."""
    resultat = {kind: 0 for kind in VALID_KIND}
    espace = space_model.resolve(space)
    filtre = " AND (space IS NULL OR space = ?)" if espace else ""
    rows = get_db().execute(
        f"SELECT kind, COUNT(*) AS n FROM feedback WHERE status = 'open'{filtre} GROUP BY kind",
        (espace,) if espace else (),
    ).fetchall()
    for row in rows:
        resultat[row["kind"]] = row["n"]
    return resultat


def recent_errors(days=7):
    """Nombre d'erreurs ouvertes vues dans les derniers jours (cloche de l'en-tete)."""
    depuis = (datetime.now() - timedelta(days=days)).strftime(STAMP_FORMAT)
    return get_db().execute(
        "SELECT COUNT(*) FROM feedback WHERE kind = 'error' AND status = 'open' AND last_seen >= ?",
        (depuis,),
    ).fetchone()[0]


def set_status(feedback_id, status):
    """Change le statut d'une entree ; retourne l'entree ou None si absente."""
    if status not in VALID_STATUS:
        raise FeedbackError("Statut attendu : " + ", ".join(VALID_STATUS) + ".")
    db = get_db()
    resolu = None if status == "open" else _now()
    try:
        cursor = db.execute(
            "UPDATE feedback SET status = ?, resolved_at = ? WHERE id = ?", (status, resolu, feedback_id)
        )
    except sqlite3.IntegrityError:
        db.rollback()
        raise FeedbackError("Cette erreur a déjà une entrée ouverte ou ignorée : traite plutôt celle-là.")
    db.commit()
    return get(feedback_id) if cursor.rowcount else None


def link_task(feedback_id, task_id):
    """Memorise la tache ouverte pour traiter une entree."""
    db = get_db()
    db.execute("UPDATE feedback SET task_id = ? WHERE id = ?", (task_id, feedback_id))
    db.commit()


def purge(now=None):
    """Efface les entrees closes depuis plus de RETENTION_DAYS jours.

    :return: nombre d'entrees effacees
    """
    limite = ((now or datetime.now()) - timedelta(days=RETENTION_DAYS)).strftime(STAMP_FORMAT)
    db = get_db()
    cursor = db.execute(
        "DELETE FROM feedback WHERE status IN ('done', 'ignored') AND COALESCE(resolved_at, last_seen) < ?",
        (limite,),
    )
    db.commit()
    return cursor.rowcount
