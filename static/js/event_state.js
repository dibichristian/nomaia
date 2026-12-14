/* NOMAIA — etat d'une occurrence de rendez-vous : faite, passee, reportee.
 *
 * Partage par le plan du jour et l'agenda. Une occurrence marquee ne
 * declenche plus de rappel ; passee ou reportee, elle rend son temps a la
 * journee. Reporter cree un rendez-vous a la nouvelle date (cote serveur). */

window.EventState = (function () {
  const { callApi, escapeHtml } = window.J;

  const LABELS = { done: "Fait", skipped: "Passé", postponed: "Reporté" };

  let dialog = null;
  let resolver = null;

  /* Fenetre de report, creee a la premiere utilisation (aucune boite native). */
  function ensureDialog() {
    if (dialog) return dialog;
    dialog = document.createElement("dialog");
    dialog.className = "modal";
    dialog.id = "event-postpone";
    dialog.innerHTML =
      '<form method="dialog">' +
        '<h2>Reporter le rendez-vous</h2>' +
        '<p class="plan-hint" id="evp-title"></p>' +
        '<label for="evp-when">Nouvelle date et heure</label>' +
        '<input type="datetime-local" id="evp-when" required step="900">' +
        '<div class="modal-actions">' +
          '<button type="submit" value="cancel" class="btn-ghost" formnovalidate>Annuler</button>' +
          '<button type="submit" value="ok" class="btn-primary">Reporter</button>' +
        "</div>" +
      "</form>";
    document.body.appendChild(dialog);
    dialog.addEventListener("close", () => {
      const value = dialog.returnValue === "ok" ? dialog.querySelector("#evp-when").value : null;
      if (resolver) resolver(value ? value.replace("T", " ").slice(0, 16) : null);
      resolver = null;
    });
    return dialog;
  }

  /* Demande la nouvelle date ; resout 'AAAA-MM-JJ HH:MM' ou null si annule. */
  function askNewDate(event) {
    const box = ensureDialog();
    box.querySelector("#evp-title").textContent = event.title || "";
    // Proposition par defaut : meme heure, le lendemain.
    const start = new Date(String(event.starts_at).replace(" ", "T"));
    start.setDate(start.getDate() + 1);
    const pad = (value) => String(value).padStart(2, "0");
    box.querySelector("#evp-when").value =
      start.getFullYear() + "-" + pad(start.getMonth() + 1) + "-" + pad(start.getDate()) +
      "T" + pad(start.getHours()) + ":" + pad(start.getMinutes());
    box.returnValue = "";
    return new Promise((resolve) => {
      resolver = resolve;
      box.showModal();
    });
  }

  /* Applique un etat ; pour un report, demande d'abord la date. Resout false si abandonne. */
  async function apply(event, day, status) {
    const payload = { day: day, status: status };
    if (status === "postponed") {
      const movedTo = await askNewDate(event);
      if (!movedTo) return false;
      payload.moved_to = movedTo;
    }
    await callApi("/api/events/" + event.id + "/state", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    return true;
  }

  /* Remet l'occurrence a l'etat prevu (un report annule supprime le rendez-vous cree). */
  function clear(event, day) {
    return callApi("/api/events/" + event.id + "/state?day=" + encodeURIComponent(day), { method: "DELETE" });
  }

  /* Boutons d'etat d'une occurrence, avec data-event-state="<etat>|clear". */
  function buttons(event) {
    if (event.state) {
      return '<span class="badge badge-outline ev-state-badge">' + escapeHtml(LABELS[event.state] || event.state) + "</span>" +
        '<button type="button" class="btn-ghost ev-state-btn" data-event-state="clear" title="Revenir à l\'état prévu">Annuler</button>';
    }
    return (
      '<button type="button" class="btn-ghost ev-state-btn" data-event-state="done" title="J\'y ai participé : plus de rappel">Fait</button>' +
      '<button type="button" class="btn-ghost ev-state-btn" data-event-state="skipped" title="Pas tenu : plus de rappel, le temps est rendu">Passé</button>' +
      '<button type="button" class="btn-ghost ev-state-btn" data-event-state="postponed" title="Déplacer à une autre date">Reporter</button>'
    );
  }

  return { LABELS, apply, clear, buttons };
})();
