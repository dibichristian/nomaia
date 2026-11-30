"""Fils de discussion Outlook : reponses, transferts et relances d'un meme sujet.

Un fil est reconnu a sa conversation Outlook, sinon a son objet debarrasse des
prefixes de reponse et de transfert (RE:, TR:, FW:...). Ses captures portent sa
cle (capture.thread_key) : le triage retrouve les taches et attentes deja nees
du fil, et les met a jour au lieu d'en creer de nouvelles.
"""
import re
import unicodedata
from datetime import datetime

from models import get_db

# Prefixes de reponse et de transfert (francais, anglais, allemand, espagnol), eventuellement numerotes (« RE[2]: ») ou repetes.
_PREFIX = re.compile(
    r"^\s*(?:(?:re|tr|fw|fwd|aw|wg|rv|sv|ref)\s*(?:\[\d+\])?\s*:\s*)+",
    re.I,
)

# Objet normalise plus court : trop generique (« Point », « Devis ») pour
# rapprocher deux mails sur ce seul critere.
MIN_SUBJECT_KEY_CHARS = 10

MAX_SUBJECT_CHARS = 300
MAX_CONVERSATION_CHARS = 500

# Taches et attentes du fil montrees au triage : au-dela, le fil est un projet.
MAX_THREAD_ITEMS = 15


def _normalize(text):
    """Minuscules, sans accents ni espaces superflus."""
    decompose = unicodedata.normalize("NFKD", str(text or ""))
    sans_accents = "".join(c for c in decompose if not unicodedata.combining(c))
    return " ".join(sans_accents.casefold().split())


def strip_prefixes(subject):
    """Objet sans ses prefixes de reponse ou de transfert."""
    return _PREFIX.sub("", str(subject or "")).strip()


def is_reply_or_forward(subject):
    """Indique si l'objet porte un prefixe de reponse ou de transfert."""
    return bool(_PREFIX.match(str(subject or "")))


def subject_key(subject):
    """Cle de fil tiree de l'objet, ou None si l'objet est trop generique."""
    texte = _normalize(strip_prefixes(subject))
    texte = re.sub(r"[^a-z0-9 ]+", " ", texte)
    texte = " ".join(texte.split())
    if len(texte) < MIN_SUBJECT_KEY_CHARS:
        return None
    return "subj:" + texte


def find_key(subject, conversation_id=None):
    """Cle du fil d'un mail : fil existant de la conversation, sinon cle d'objet.

    :param subject: objet du mail
    :param conversation_id: identifiant de conversation Outlook, s'il est connu
    :return: cle de fil, ou None si le mail ne peut appartenir a aucun fil
    """
    conversation = str(conversation_id or "").strip()[:MAX_CONVERSATION_CHARS]
    if conversation:
        row = get_db().execute(
            "SELECT thread_key FROM mail_thread WHERE conversation_id = ? LIMIT 1", (conversation,)
        ).fetchone()
        if row:
            return row["thread_key"]
    cle = subject_key(subject)
    if cle:
        existant = get(cle)
        # Meme objet, autre conversation Outlook connue : deux discussions
        # distinctes (« Point hebdomadaire » chez deux clients).
        if not (conversation and existant and existant["conversation_id"]
                and existant["conversation_id"] != conversation):
            return cle
    return "conv:" + conversation if conversation else None


def get(thread_key):
    """Retourne un fil, ou None."""
    if not thread_key:
        return None
    row = get_db().execute("SELECT * FROM mail_thread WHERE thread_key = ?", (thread_key,)).fetchone()
    return dict(row) if row else None


def exists(thread_key):
    """Indique si un fil est deja connu."""
    return get(thread_key) is not None


def _ensure(db, thread_key, subject, conversation_id):
    """Cree le fil s'il n'existe pas et complete sa conversation Outlook."""
    db.execute(
        "INSERT OR IGNORE INTO mail_thread (thread_key, subject) VALUES (?, ?)",
        (thread_key, strip_prefixes(subject)[:MAX_SUBJECT_CHARS]),
    )
    conversation = str(conversation_id or "").strip()[:MAX_CONVERSATION_CHARS]
    if conversation:
        db.execute(
            "UPDATE mail_thread SET conversation_id = ? WHERE thread_key = ? AND conversation_id IS NULL",
            (conversation, thread_key),
        )


def _moment(value):
    """Horodatage AAAA-MM-JJTHH:MM valide, ou None (une date illisible n'est pas ecrite)."""
    texte = str(value or "").strip()[:16]
    try:
        datetime.strptime(texte, "%Y-%m-%dT%H:%M")
    except ValueError:
        return None
    return texte


def record_received(thread_key, subject, conversation_id, received_at, sender, followup=False):
    """Note un mail recu dans le fil (appele une seule fois par mail, apres dedoublonnage).

    :param followup: le mail relance une demande restee sans suite
    :return: le fil a jour
    """
    db = get_db()
    _ensure(db, thread_key, subject, conversation_id)
    received_at = _moment(received_at)
    if received_at is None:
        db.execute(
            "UPDATE mail_thread SET received_count = received_count + 1,"
            " followup_count = followup_count + ? WHERE thread_key = ?",
            (1 if followup else 0, thread_key),
        )
        db.commit()
        return get(thread_key)
    db.execute(
        "UPDATE mail_thread SET received_count = received_count + 1,"
        " followup_count = followup_count + ?,"
        " last_received_at = CASE WHEN last_received_at IS NULL OR last_received_at < ?"
        "  THEN ? ELSE last_received_at END,"
        " last_from = CASE WHEN last_received_at IS NULL OR last_received_at <= ?"
        "  THEN ? ELSE last_from END"
        " WHERE thread_key = ?",
        (1 if followup else 0, received_at, received_at, received_at, sender, thread_key),
    )
    db.commit()
    return get(thread_key)


def record_owner_reply(thread_key, subject, conversation_id, sent_at):
    """Note une reponse envoyee par l'utilisateur dans le fil (idempotent)."""
    sent_at = _moment(sent_at)
    if not sent_at:
        return get(thread_key)
    db = get_db()
    _ensure(db, thread_key, subject, conversation_id)
    db.execute(
        "UPDATE mail_thread SET last_owner_reply_at = ? WHERE thread_key = ?"
        " AND (last_owner_reply_at IS NULL OR last_owner_reply_at < ?)",
        (sent_at, thread_key, sent_at),
    )
    db.commit()
    return get(thread_key)


def thread_tasks(thread_key, exclude_capture_id=None):
    """Taches nees des captures du fil, les plus recentes d'abord."""
    return [
        dict(row)
        for row in get_db().execute(
            "SELECT t.id, t.title, t.status, t.priority, t.deadline FROM task t"
            " JOIN capture c ON c.id = t.capture_id"
            " WHERE c.thread_key = ? AND c.id IS NOT ?"
            " ORDER BY t.id DESC LIMIT ?",
            (thread_key, exclude_capture_id, MAX_THREAD_ITEMS),
        ).fetchall()
    ]


def thread_waiting(thread_key):
    """Attentes ouvertes nees des captures du fil."""
    return [
        dict(row)
        for row in get_db().execute(
            "SELECT w.id, w.subject, w.since, p.name AS person_name FROM waiting w"
            " JOIN person p ON p.id = w.person_id"
            " JOIN capture c ON c.id = w.capture_id"
            " WHERE c.thread_key = ? AND w.status = 'open'"
            " ORDER BY w.id DESC LIMIT ?",
            (thread_key, MAX_THREAD_ITEMS),
        ).fetchall()
    ]


def thread_task_ids(thread_key):
    """Identifiants de toutes les taches du fil (controle des mises a jour)."""
    return {
        row[0]
        for row in get_db().execute(
            "SELECT t.id FROM task t JOIN capture c ON c.id = t.capture_id WHERE c.thread_key = ?",
            (thread_key,),
        ).fetchall()
    }
