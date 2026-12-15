/** Present server-bound card checks without starting a supplier capture. */
const cardStatusView = (() => {
  const labels = Object.freeze({
    observation_present: "По этой операции найдено сохранённое наблюдение.",
    proven_presend: "Подтверждено, что запрос поставщику не отправлялся.",
    unknown: "Исход проверки неизвестен. Автоматический повтор заблокирован.",
    unavailable: "RUNNER не смог прочитать статус карточки. Исход проверки остаётся неизвестным.",
  });
  const intervalMs = 2_000;
  const pollWindowMs = 180_000;
  let activeJob = "";
  let listRequest = null;
  const cards = new Map();

  /** Accept a public link only to the server-bound host and reject credentials or fragments. */
  function publicCardUrl(value, host) {
    if (typeof value !== "string" || /[\\\s?#]/.test(value) || value.length > 2048) return "";
    try {
      const url = new URL(value);
      const domain = url.hostname.replace(/^www\./, "");
      return ["http:", "https:"].includes(url.protocol)
        && !url.username && !url.password && !url.port
        && (domain === host || domain.endsWith("." + host)) ? url.href : "";
    } catch {
      return "";
    }
  }

  /** Clear old controls when the user opens another job or replaces the workspace. */
  function clear() {
    activeJob = "";
    listRequest = null;
    cards.clear();
    const panel = document.getElementById("resultCardStatus");
    if (!panel) return;
    panel.hidden = true;
    document.getElementById("resultCardStatusItems").replaceChildren();
  }

  /** Stop a stale request from writing into a restored or newly opened job. */
  function current(card) {
    return activeJob === card.jobId && cards.get(card.operation) === card;
  }

  /** Fetch a closed, same-job status and reject redirects and mismatched responses. */
  async function request(card, method) {
    const options = { method, signal: AbortSignal.timeout(15_000), redirect: "error" };
    if (method === "POST") {
      options.headers = { "Content-Type": "application/json" };
      options.body = "{}";
    }
    const response = await fetch(engineUrl() + card.path, options);
    if (!response.ok) throw new Error("card_status_unavailable");
    const result = await response.json();
    if (result.origin_job_id !== card.jobId || result.operation_id !== card.operation) {
      throw new Error("card_status_invalid");
    }
    switch (result.status) {
      case "not_requested": return null;
      case "queued":
      case "running": return "pending";
      case "error":
      case "uncertain": return "unavailable";
      case "done":
        switch (result.result?.outcome) {
          case "observation_present":
            return result.result.observation_id === card.operation ? "observation_present" : "unknown";
          case "proven_presend": return "proven_presend";
          case "evidence_unavailable": return "unavailable";
          case "no_observation":
          case "journal_mismatch": return "unknown";
          default: throw new Error("card_status_invalid");
        }
      default: throw new Error("card_status_invalid");
    }
  }

  /** Update the live region and leave the last evidenced states visible. */
  function show(card, message) {
    card.message.textContent = message;
  }

  /** Issue at most one POST for this displayed card, then use GET even after a lost ACK. */
  async function check(card) {
    if (card.busy || !current(card)) return;
    card.busy = true;
    card.button.disabled = true;
    show(card, "Сверяем сохранённые данные карточки…");
    const deadline = Date.now() + pollWindowMs;
    try {
      let status = await request(card, "GET");
      if (!current(card)) return;
      if (status === null && !card.submitted) {
        card.submitted = true;
        try {
          status = await request(card, "POST");
        } catch {
          // The server may already have accepted the check. Only read its status now.
        }
      }
      while (current(card)) {
        if (status && status !== "pending") {
          show(card, labels[status]);
          card.finished = true;
          return;
        }
        if (Date.now() >= deadline) break;
        show(card, "Сверка в очереди или выполняется. RUNNER может запуститься для чтения.");
        await new Promise((resolve) => setTimeout(resolve, intervalMs));
        if (!current(card)) return;
        try {
          status = await request(card, "GET");
        } catch {
          status = null;
        }
      }
      if (current(card)) show(card, "Ответ пока недоступен. Проверьте результат этой же сверки.");
    } catch {
      if (current(card)) show(card, "Связь с сервисом недоступна. Проверьте статус ещё раз.");
    } finally {
      if (current(card)) {
        card.busy = false;
        card.button.disabled = card.finished;
        if (card.submitted && !card.finished) card.button.textContent = "Проверить результат сверки";
      }
    }
  }

  /** Build a card row using DOM text and a separately validated external link. */
  function appendCard(container, data, url, jobId) {
    const item = document.createElement("li");
    const card = {
      jobId, operation: data.operation_id,
      path: `/research/${jobId}/pending-cards/${data.operation_id}/reconcile`,
      button: document.createElement("button"),
      message: document.createElement("p"),
      busy: false, submitted: false, finished: false,
    };
    const link = document.createElement("a");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = `Позиция №${data.position_number} · ${data.host}`;
    card.button.type = "button";
    card.button.className = "workflow-button";
    card.button.textContent = "Проверить статус карточки";
    card.button.setAttribute("aria-label", `Проверить статус карточки: позиция №${data.position_number}, ${data.host}`);
    card.button.onclick = () => check(card);
    card.message.setAttribute("role", "status");
    item.append(link, card.button, card.message);
    container.append(item);
    cards.set(card.operation, card);
  }

  /** Load the protected list once per opened result, ignoring stale jobs and workspace resets. */
  function load(jobId) {
    if (!document.getElementById("resultCardStatus") || !/^[0-9a-f]{12}$/.test(jobId)) {
      return Promise.resolve(false);
    }
    if (activeJob === jobId && listRequest) return listRequest;
    clear();
    activeJob = jobId;
    const request = fetch(engineUrl() + `/research/${jobId}/pending-cards`, {
      signal: AbortSignal.timeout(15_000), redirect: "error",
    }).then(async (response) => {
      if (!response.ok) return false;
      const body = await response.json();
      if (listRequest !== request || body?.origin_job_id !== jobId || !Array.isArray(body.cards)) return false;
      return render(jobId, body.cards);
    }).catch(() => false).then((available) => {
      if (!available && listRequest === request) listRequest = null;
      return available;
    });
    listRequest = request;
    return request;
  }

  /** Render exact protected selectors that carry a navigable public card link. */
  function render(jobId, items) {
    const container = document.getElementById("resultCardStatusItems");
    for (const item of items) {
      if (!item || !/^[0-9a-f]{32}$/.test(item.operation_id)
          || !Number.isSafeInteger(item.position_number)
          || typeof item.host !== "string" || !/^[a-z0-9][a-z0-9.-]{0,252}$/.test(item.host)
          || cards.has(item.operation_id)) continue;
      const url = publicCardUrl(item.url, item.host);
      if (url) appendCard(container, item, url, jobId);
    }
    document.getElementById("resultCardStatus").hidden = cards.size === 0;
    return cards.size > 0;
  }

  return { load, clear };
})();
