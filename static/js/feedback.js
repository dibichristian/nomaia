/* Journal des retours, cote navigateur :
 * - capture des erreurs JavaScript (window.onerror, promesses rejetees),
 *   envoyees a /api/feedback/client-error ;
 * - bouton « Signaler » de l'en-tete (bug ou suggestion).
 * Aucun contenu de page n'est envoye : message, fichier, ligne et pile seulement. */

(function () {
  /* ---------- Capture des erreurs ---------- */

  // Au plus quelques envois par page : une erreur dans une boucle ne doit pas
  // inonder le serveur (il dedoublonne, mais chaque envoi reste une requete).
  const MAX_REPORTS = 5;
  const sent = new Set();
  let reports = 0;

  function sendError(message, source, line, column, stack) {
    const text = String(message || "").trim();
    // « Script error. » : erreur d'un script d'une autre origine (extension),
    // sans detail exploitable ni rapport avec NOMAIA.
    if (!text || /^Script error\.?$/i.test(text)) return;
    if (source && !String(source).startsWith(location.origin)) return;
    const key = text + "|" + source + "|" + line;
    if (sent.has(key) || reports >= MAX_REPORTS) return;
    sent.add(key);
    reports += 1;
    fetch("/api/feedback/client-error", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message: text.slice(0, 300),
        source: source ? String(source).replace(location.origin, "") : "",
        line: line || null,
        column: column || null,
        stack: stack ? String(stack).slice(0, 4000) : "",
        page: location.pathname,
      }),
      keepalive: true,
    }).catch(() => {}); // serveur injoignable : rien a faire de plus
  }

  window.addEventListener("error", (event) => {
    // Une ressource qui ne charge pas (image, script) n'a pas de message : ignoree.
    if (!event.message) return;
    sendError(event.message, event.filename, event.lineno, event.colno, event.error && event.error.stack);
  });

  window.addEventListener("unhandledrejection", (event) => {
    const reason = event.reason;
    const message = reason && reason.message ? reason.message : String(reason);
    // Echec d'un appel d'API deja affiche a l'utilisateur et deja note cote serveur.
    if (reason && reason.name === "AbortError") return;
    sendError("Promesse rejetée : " + message, location.origin + location.pathname, null, null,
      reason && reason.stack);
  });

  /* ---------- Bouton « Signaler » ---------- */

  const modal = document.getElementById("report-modal");
  if (!modal) return;
  const form = document.getElementById("report-form");
  const errorBox = document.getElementById("report-error");
  const kind = document.getElementById("report-kind");
  const title = document.getElementById("report-text-title");
  const detail = document.getElementById("report-detail");
  const save = document.getElementById("report-save");

  function openReport(preset) {
    form.reset();
    errorBox.hidden = true;
    if (preset) kind.value = preset;
    modal.showModal();
    title.focus();
  }

  // Ouvert aussi depuis la page Journal (bouton du telephone notamment).
  window.NomaiaReport = { open: openReport };

  document.getElementById("report-open")?.addEventListener("click", () => openReport());
  document.getElementById("report-cancel").addEventListener("click", () => modal.close());

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    save.disabled = true;
    errorBox.hidden = true;
    try {
      await J.callApi("/api/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          kind: kind.value, title: title.value, detail: detail.value, page: location.pathname,
        }),
      });
      modal.close();
      J.toast("Noté au journal, merci.");
      document.dispatchEvent(new CustomEvent("nomaia:feedback"));
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
    } finally {
      save.disabled = false;
    }
  });
})();
