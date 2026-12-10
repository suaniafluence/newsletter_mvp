(() => {
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";

  // Confirmation des actions destructrices
  document.querySelectorAll("form[data-confirm]").forEach((form) => {
    form.addEventListener("submit", (e) => {
      if (!confirm(form.dataset.confirm)) e.preventDefault();
    });
  });

  // Copier dans le presse-papiers
  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const input = document.getElementById(btn.dataset.copy);
      try { await navigator.clipboard.writeText(input.value); btn.textContent = "Copié"; }
      catch (_) { input.select(); }
    });
  });

  // Suivi de la génération en cours
  const poll = document.querySelector("[data-poll]");
  if (poll) {
    const tick = async () => {
      try {
        const r = await fetch(poll.dataset.poll, { credentials: "same-origin" });
        const data = await r.json();
        if (data.status !== "generating") return location.reload();
      } catch (_) { /* réessaie */ }
      setTimeout(tick, 4000);
    };
    setTimeout(tick, 4000);
  }

  // Sélection rapide des destinataires
  document.querySelectorAll("[data-check]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.dataset.check;
      document.querySelectorAll('input[name="contact_ids"]').forEach((cb) => {
        cb.checked = mode === "all" || (mode === "hubspot" && cb.dataset.source === "hubspot");
      });
    });
  });

  // Liaison ChatGPT par code d'appareil
  const start = document.getElementById("codex-start");
  if (start) {
    const pending = document.getElementById("codex-pending");
    const error = document.getElementById("codex-error");
    const show = (state) => {
      if (state.state === "pending") {
        pending.hidden = false;
        start.hidden = true;
        document.getElementById("codex-code").textContent = state.code || "…";
        if (state.url) {
          const a = document.getElementById("codex-url");
          a.href = state.url;
          a.textContent = state.url.replace(/^https:\/\//, "");
        }
      } else if (state.state === "linked") {
        location.href = "/settings?tab=ai";
      } else if (state.state === "failed") {
        pending.hidden = true;
        start.hidden = false;
        error.hidden = false;
        error.textContent = "La liaison a échoué. " + (state.detail || "");
      }
      return state.state;
    };
    const watch = async () => {
      const r = await fetch("/settings/codex/status", { credentials: "same-origin" });
      if (show(await r.json()) === "pending") setTimeout(watch, 3000);
    };
    start.addEventListener("click", async () => {
      start.disabled = true;
      error.hidden = true;
      const r = await fetch("/settings/codex/start", {
        method: "POST", credentials: "same-origin", headers: { "X-CSRF-Token": csrf },
      });
      start.disabled = false;
      if (show(await r.json()) === "pending") setTimeout(watch, 3000);
    });
  }
})();
