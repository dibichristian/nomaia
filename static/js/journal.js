/* Page Journal : erreurs captees, bugs et suggestions ; traiter, ignorer, rouvrir, creer une tache. */

(function () {
  const listEl = document.getElementById("jr-list");
  const kindGroup = document.getElementById("jr-kind");
  const statusEl = document.getElementById("jr-status");
  const taskModal = document.getElementById("jr-task-modal");
  const taskText = document.getElementById("jr-task-text");
  const taskProject = document.getElementById("jr-task-project");

  const KIND_LABELS = { error: "Erreur", bug: "Bug", suggestion: "Suggestion" };
  const KIND_BADGES = { error: "badge-p1", bug: "badge-p2", suggestion: "badge-accent" };
  const SOURCE_LABELS = {
    server: "serveur", background: "tâche de fond", browser: "navigateur", user: "toi", claude: "session Claude",
  };
  const STATUS_LABELS = { open: "ouverte", done: "traitée", ignored: "ignorée" };

  let kind = "";
  let taskEntryId = null;

  function contextLine(entry) {
    const context = entry.context;
    if (!context || typeof context !== "object") return "";
    const parts = [];
    if (context.method && context.path) parts.push(context.method + " " + context.path);
    else if (context.page) parts.push("page " + context.page);
    if (context.source) parts.push(context.source + (context.line ? ":" + context.line : ""));
    if (context.logger) parts.push(context.logger);
    return parts.join(" · ");
  }

  function actions(entry) {
    const buttons = [];
    if (entry.status === "open") {
      if (!entry.task_id) buttons.push('<button type="button" class="btn-ghost" data-action="task">Créer une tâche</button>');
      buttons.push('<button type="button" class="btn-ghost" data-action="done">Traitée</button>');
      buttons.push('<button type="button" class="btn-ghost" data-action="ignored">Ignorer</button>');
    } else {
      buttons.push('<button type="button" class="btn-ghost" data-action="open">Rouvrir</button>');
    }
    return buttons.join("");
  }

  function row(entry) {
    const esc = J.escapeHtml;
    const occurrences = entry.occurrences > 1 ? `<span class="jr-occ" title="Occurrences">×${entry.occurrences}</span>` : "";
    const context = contextLine(entry);
    const task = entry.task_id
      ? `<a class="link" href="/plan?tache=${entry.task_id}">Tâche n° ${entry.task_id}</a>`
      : "";
    const detail = entry.detail
      ? `<details class="jr-detail"><summary>Détail</summary><pre>${esc(entry.detail)}</pre></details>`
      : "";
    return `<article class="card jr-item is-${esc(entry.status)}" data-id="${entry.id}">
      <div class="jr-head">
        <span class="badge ${KIND_BADGES[entry.kind] || ""}">${KIND_LABELS[entry.kind] || esc(entry.kind)}</span>
        <h2 class="jr-title">${esc(entry.title)}</h2>
        ${occurrences}
      </div>
      <p class="jr-meta">
        ${esc(SOURCE_LABELS[entry.source] || entry.source)} · vu le ${esc(J.formatMoment(entry.last_seen))}
        ${entry.status !== "open" ? " · " + STATUS_LABELS[entry.status] : ""}
        ${context ? " · " + esc(context) : ""}
        ${task ? " · " + task : ""}
      </p>
      ${detail}
      <div class="jr-actions">${actions(entry)}</div>
    </article>`;
  }

  function renderCounts(counts) {
    const total = (counts.error || 0) + (counts.bug || 0) + (counts.suggestion || 0);
    document.querySelectorAll("[data-count]").forEach((el) => {
      const value = el.dataset.count === "all" ? total : counts[el.dataset.count] || 0;
      el.textContent = value ? String(value) : "";
    });
  }

  async function load() {
    const params = new URLSearchParams({ status: statusEl.value });
    if (kind) params.set("kind", kind);
    try {
      const data = await J.callApi("/api/feedback?" + params.toString());
      renderCounts(data.counts || {});
      listEl.innerHTML = data.items.length
        ? data.items.map(row).join("")
        : '<div class="card empty">Rien ici : aucune entrée pour ce filtre.</div>';
    } catch (error) {
      listEl.innerHTML = `<div class="card empty">${J.escapeHtml(error.message)}</div>`;
    }
  }

  async function setStatus(id, status) {
    try {
      await J.callApi(`/api/feedback/${id}/status`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status }),
      });
      load();
    } catch (error) {
      J.toast(error.message, true);
    }
  }

  kindGroup.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-kind]");
    if (!chip) return;
    kind = chip.dataset.kind;
    kindGroup.querySelectorAll("[data-kind]").forEach((el) => {
      const on = el === chip;
      el.classList.toggle("is-on", on);
      el.setAttribute("aria-pressed", String(on));
    });
    load();
  });

  statusEl.addEventListener("change", load);

  listEl.addEventListener("click", (event) => {
    const button = event.target.closest("[data-action]");
    if (!button) return;
    const item = button.closest("[data-id]");
    const id = Number(item.dataset.id);
    if (button.dataset.action === "task") {
      taskEntryId = id;
      taskText.textContent = item.querySelector(".jr-title").textContent;
      taskModal.showModal();
      return;
    }
    setStatus(id, button.dataset.action);
  });

  document.getElementById("jr-task-cancel").addEventListener("click", () => taskModal.close());
  document.getElementById("jr-task-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const data = await J.callApi(`/api/feedback/${taskEntryId}/task`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: taskProject.value || null }),
      });
      taskModal.close();
      J.toast("Tâche créée : " + data.task.title);
      load();
    } catch (error) {
      J.toast(error.message, true);
    }
  });

  document.getElementById("jr-report").addEventListener("click", () => window.NomaiaReport && window.NomaiaReport.open());
  document.addEventListener("nomaia:feedback", load);

  load();
})();
