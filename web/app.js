// Сметчик: спецификация → распознать и найти цены → проверить → собрать документы.
// Общая машинерия (helpers, рендер позиций, lightbox, poll) — в common.js.

const specFiles = [];
const letterFiles = [];
let parsedSpecFiles = [];
let remoteSourceDocuments = [];
let sourceOutcomes = [];
function sourceOutcomeSummary() {
  const reasons = {recognition_page_failed: "страница не прочитана",
    no_usable_positions: "пригодные позиции не выделены",
    source_image_unreadable: "изображение повреждено или недоступно",
    recognition_file_failed: "файл не прочитан", recognition_letter_failed: "письмо не прочитано",
    llm_auth_error: "провайдер отклонил доступ", llm_insufficient_balance: "недостаточно баланса",
    account_stopped: "не обработано после отказа провайдера"};
  return sourceOutcomes.filter((o) => o.status !== "done").map((o) =>
    `${o.filename || "Исходник"}${o.page ? `, страница ${o.page}` : ""}: ${reasons[o.code] || "обработка не завершена"}`).join("; ");
}
function sourceDocumentNoteSummary() {
  const notes = sourceOutcomes.flatMap((o) => Array.isArray(o.document_notes) ? o.document_notes : []);
  return notes.filter((n) => n && n.version === "native-document-notes-v1"
    && n.producer === "native_table_positions"
    && ((n.code === "native_name_only_fragment" && (n.original_cell == null || n.original_cell === "name"))
      || (n.code === "native_unnumbered_number_text" && n.original_cell === "number"))
    && n.scope === "document" && n.severity === "warning"
    && typeof n.text === "string" && n.text.trim()
    && Number.isInteger(n.page) && n.page > 0 && Number.isInteger(n.table) && n.table >= 0
    && Number.isInteger(n.row) && n.row >= 0)
    .map((n) => `${n.original_cell === "number" ? "безномерный текст из графы номера, назначение не определено; " : ""}стр. ${n.page}, таблица ${n.table}, строка ${n.row}: ${n.text}`).join("; ");
}
function renderSourceSummary() {
  const failures = sourceOutcomeSummary();
  const notes = sourceDocumentNoteSummary();
  $("sourceParseSummary").textContent = [failures ? `Проблемы исходников: ${failures}.` : "",
    notes ? `Предупреждения к документу (известные позиции обрабатываются): ${notes}` : ""].filter(Boolean).join(" ");
}
let sourceUrls = [];
let activeResearchJob = "";
let researchEpoch = 0;
let workflowStage = "start";
let workspaceEpoch = 0;
let buildState = "idle";
let buildEpoch = 0;
let parseBusy = false;
let buildReportSnapshot = null;
let buildDetails = "";
let reportTransfer = null;
let reportTransferError = "";
const rejectedZipUrls = new Set();
let researchView = { jobId: "", state: "idle", zip: null };
const RESEARCH_ZIP = "supplier-research-package.zip";

/** Accept only published native artifacts whose path identifies this exact job and hash. */
function nativeDownloads(jobId, job) {
  if (!/^[0-9a-f]{12}$/.test(jobId) || job?.job_id !== jobId || !Array.isArray(job.downloads)) return [];
  return job.downloads.filter((entry) => entry && typeof entry.name === "string"
    && /^[^/\\]+\.(xlsx|pdf|zip)$/i.test(entry.name) && /^[0-9a-f]{64}$/.test(entry.sha256)
    && Number.isSafeInteger(entry.bytes) && entry.bytes > 0
    && entry.url === `/runner-results/${jobId}/${entry.sha256}`);
}

/** Keep the cited report ID after polling ends and clear it when a new workspace takes over. */
function attachResearch(jobId) {
  activeResearchJob = /^[0-9a-f]{12}$/.test(jobId ?? "") ? jobId : "";
  if (activeResearchJob !== researchView.jobId) rejectedZipUrls.clear();
  researchEpoch += 1;
  reportTransfer?.abort();
  reportTransfer = null;
  reportTransferError = "";
  const coverage = $("researchWorkDetails");
  if (coverage) {
    coverage.hidden = true;
    coverage.open = false;
  }
  researchView = { jobId: activeResearchJob, state: activeResearchJob ? "waiting" : "idle", zip: null };
  renderResearchContinuation(activeResearchJob, null);
  renderWorkflow();
}

/** Derive download availability from a bound native snapshot, including saved partial results. */
function applyResearchDownload(jobId, job) {
  const registered = nativeDownloads(jobId, job).find((entry) =>
    entry.name === RESEARCH_ZIP && entry.content_type === "application/zip");
  const revoked = registered && rejectedZipUrls.has(registered.url);
  const zip = registered && !revoked ? registered : null;
  const waiting = !revoked && (["queued", "claimed"].includes(job.dispatch_state)
    || ["pending", "running"].includes(job.status) || job.recovered_report_status === "pending");
  if (researchView.zip?.url !== zip?.url) reportTransferError = "";
  researchView = { jobId, state: zip ? "ready" : waiting ? "waiting" : "unavailable",
    zip, partial: job.partial === true || job.status === "cancelled" };
  renderWorkflow();
}

/** Make a download link to a validated native artifact without rebuilding it from editor fields. */
function nativeDownloadLink(entry, label = entry.name) {
  const link = document.createElement("a");
  link.href = entry.url;
  link.download = entry.name;
  link.textContent = label;
  return link;
}

/** Preserve local package generation while remote controls only open the published ZIP. */
function bindResearchReport(button, status) {
  if (!button) return;
  if (!remoteCommands()) {
    button.hidden = false;
    return;
  }
  const descriptions = {
    idle: "ZIP появится после поиска по загруженной спецификации.",
    waiting: "ZIP ещё готовится.",
    unavailable: "Сводка ZIP для этого задания недоступна.",
    ready: "",
  };
  button.hidden = false;
  button.disabled = researchView.state !== "ready" || !!reportTransfer;
  if (status) status.textContent = reportTransferError
    || (reportTransfer ? "Скачиваем сводку ZIP…" : descriptions[researchView.state]);
}

/** Derive whether each navigation destination has real workspace data. */
function stageAvailable(stage) {
  if (stage === "start") return true;
  if (stage === "review") return positions.length > 0 || sourceOutcomes.length > 0;
  return stage === "result" && (buildState !== "idle" || researchView.state === "ready");
}

/** Synchronize stage visibility and status from current editor and server state. */
function renderWorkflow() {
  if (!stageAvailable(workflowStage)) workflowStage = stageAvailable("review") ? "review" : "start";
  const sections = document.querySelectorAll("[data-workflow-stage]");
  sections.forEach((section) => { section.hidden = section.dataset.workflowStage !== workflowStage; });
  document.querySelectorAll("[data-stage-target]").forEach((button) => {
    const target = button.dataset.stageTarget;
    button.disabled = !stageAvailable(target);
    if (target === workflowStage) button.setAttribute("aria-current", "step");
    else button.removeAttribute("aria-current");
  });
  if ($("posCard") && !positions.length && sourceOutcomes.length) $("posCard").style.display = "block";
  if ($("buildCard")) $("buildCard").style.display = stageAvailable("result") ? "block" : "none";
  if ($("resultDocuments")) $("resultDocuments").hidden = buildState === "idle";
  const name = $("objectName")?.value.trim();
  const discipline = $("discipline")?.value;
  const review = [name, discipline, positions.length ? `Позиций: ${positions.length}` : ""].filter(Boolean).join(" · ");
  if ($("workflowSummary")) $("workflowSummary").textContent = review;
  if ($("resultSummary")) $("resultSummary").textContent = buildDetails;
  const reviewStatus = $("workflowReviewStatus");
  if (reviewStatus) {
    const issues = positions.filter(reviewPending).length;
    reviewStatus.textContent = researchView.partial ? "Поиск завершён частично"
      : issues ? `Требуют сверки: ${issues}` : "";
    reviewStatus.hidden = !reviewStatus.textContent;
  }
  if ($("resultState") && buildState === "idle") $("resultState").hidden = true;
  if ($("resultTitle")) $("resultTitle").textContent = buildState === "done" ? "Документы готовы"
    : buildState === "idle" ? "Результаты поиска" : "Скачать документы";
  bindResearchReport($("researchReportBtn"), $("researchReportStatus"));
  bindResearchReport($("researchReviewReportBtn"), $("researchReviewReportStatus"));
  const blocker = buildBlockReason();
  $("buildBtn").disabled = !!blocker || buildState === "running";
  if ($("buildBlockReason")) $("buildBlockReason").textContent = blocker?.message || "";
  const focusBlocker = $("focusBuildBlocker");
  if (focusBlocker) {
    focusBlocker.hidden = !blocker?.label;
    focusBlocker.textContent = blocker?.label || "";
  }
}

/** Switch to a real stage and move focus to its heading after the user acts. */
function showWorkflowStage(stage, focus = true) {
  if (!stageAvailable(stage)) return;
  workflowStage = stage;
  renderWorkflow();
  const heading = $(stage + "Title");
  if (focus) heading?.focus();
}

/** Called by the shared position renderer after edits, review decisions and removals. */
function onPositionsRendered() {
  renderWorkflow();
}

document.querySelectorAll("[data-stage-target]").forEach((button) => {
  // A stage tab never resets the calculation or submits a command.
  button.addEventListener("click", () => showWorkflowStage(button.dataset.stageTarget));
});

/** Poll only the active job; allow a bounded wait for its saved recovery downloads. */
async function pollResearch(jobId, recoveryUntil = 0, epoch = researchEpoch) {
  // Same-ID draft restoration also invalidates a prior in-flight read.
  const current = () => jobId && jobId === activeResearchJob && epoch === researchEpoch;
  if (!current()) return;
  try {
    const response = await fetch(`${engineUrl()}/research/${jobId}`);
    if (!current()) return;
    if (response.status === 404) {
      renderResearchContinuation(jobId, null);
      activeResearchJob = "";
      researchView = { jobId, zip: null, state: "unavailable" };
      renderWorkflow();
      positions.forEach((p) => {
        if (["pending", "running"].includes(p._researchStatus)) {
          p._researchStatus = "error";
          p._researchReason = remoteCommands() ? "Задание поиска больше недоступно."
            : "Задание исчезло после перезапуска движка; повторите поиск этой позиции";
        }
      });
      renderPositions();
      $("baseSummary").textContent = remoteCommands()
        ? "Задание поиска больше недоступно. Проверьте уже полученные результаты."
        : "Задание поиска больше не найдено в движке. Уже полученные результаты сохранены; повторите поиск для незавершённых позиций.";
      return;
    }
    await requireOk(response);
    if (!current()) return;
    const job = await response.json();
    if (!current()) return;
    if (job?.job_id !== jobId || !Array.isArray(job.rows)) throw new Error("Ответ относится к другому заданию");
    renderResearchContinuation(jobId, job);
    if (remoteCommands()) applyResearchDownload(jobId, job);
    let updated = false;
    job.rows.forEach((row, index) => {
      const version = `${jobId}:${row?.status}:${row?.revision || 0}`;
      if (!row || !positions[index] || positions[index]._researchApplied === version) return;
      updated = true;
      const p = positions[index];
      if (p._researchStatus === "stale") return;
      p._researchApplied = version;
      if (JSON.stringify(positionAlternatives(p)) !== JSON.stringify(positionAlternatives(row)) || p.name !== row.name || p.type_mark !== row.type_mark || p.unit !== row.unit
          || p.discipline !== row.discipline || p.is_unique !== row.is_unique
          || (row.qty !== undefined && Number(p.qty) !== Number(row.qty))) {
        p._researchStatus = "stale";
        p._researchReason = "Строка изменена во время поиска; повторите поиск для неё";
        p._researchDiagnostics = [];
        p._sourceChecks = [];
        return;
      }
      p._researchStatus = row.status;
      p._searchStatus = row.status;
      if (!row.catalogue_read && row.quote_status === "sufficient") p._researchStatus = "complete";
      else if (row.quote_status === "insufficient" && row.status === "complete") p._researchStatus = "partial";
      p._comparableSources = row.comparable_sources;
      p._coverage = row.coverage;
      p._researchReason = row.reason;
      p._researchDiagnostics = Array.isArray(row.diagnostics) ? row.diagnostics : [];
      p._sourceChecks = Array.isArray(row.source_checks) ? row.source_checks : [];
      applyCatalogueMetadata(p, row);
      p._searched = !["skipped"].includes(row.status);
      p._found = row.found;
      p._target = row.target;
      p._matchReviewCount = row.match_review_count || 0;
      p._in_base = row.from_base;
      if (!p.is_unique) {
        p.offers = (row.offers || []).map((o) => ({ ...o, _busy: false }));
        p._candidates = row.candidates || [];
      }
    });
    if (updated) renderPositions();
    const resultSummary = researchPresentation.summaryText(job.rows);
    const matchReviewRows = job.rows.filter((row) => row && row.match_review_count > 0).length;
    const work = job.rows.reduce((sum, row) => {
      if (!row) return sum;
      for (const key of ["sites_attempted", "sites_finished", "queries_attempted", "cards_attempted"])
        sum[key] += Number(row[key]) || 0;
      return sum;
    }, { sites_attempted: 0, sites_finished: 0, queries_attempted: 0, cards_attempted: 0 });
    if ($("researchWorkText")) {
      $("researchWorkText").textContent = `Запросы: ${work.queries_attempted}, карточки: ${work.cards_attempted}; начаты проверки позиция–сайт: ${work.sites_attempted}, зафиксированы результаты: ${work.sites_finished}`;
      $("researchWorkDetails").hidden = false;
    }
    const matchReview = matchReviewRows ? ` Сверьте карточки по ${matchReviewRows} поз.` : "";
    $("baseSummary").textContent = `Обработаны строки ${job.completed}/${job.total}. ${resultSummary}.${matchReview}`;
    if (job.status === "cancelled") {
      activeResearchJob = "";
      $("baseSummary").textContent = "Поиск остановлен. Непроверенные сайты отмечены как незавершённые.";
    } else if (job.status === "error") {
      if (job.dispatch_state === "uncertain" && job.recovered_report_status === "pending") {
        recoveryUntil ||= Date.now() + 6 * 60 * 1000;
        if (Date.now() < recoveryUntil) {
          $("baseSummary").textContent = "Поиск прерван. Ждём частичные отчёты из сохранённых данных.";
          setTimeout(() => pollResearch(jobId, recoveryUntil, epoch), 5000);
          return;
        }
      }
      activeResearchJob = "";
      positions.forEach((p) => {
        if (["pending", "running"].includes(p._researchStatus)) {
          p._researchStatus = "error";
          p._researchReason = job.error || (remoteCommands() ? "Поиск прерван." : "Поиск прерван; повторите эту позицию");
        }
      });
      renderPositions();
      if (job.dispatch_state === "uncertain") {
        const reports = job.recovered_report_status === "ready"
          ? "Частичные XLSX и ZIP доступны в ссылках." : "Частичные отчёты пока недоступны.";
        $("baseSummary").textContent = `Поиск прерван: ${job.error || "исход задания неизвестен"}. ${reports}`;
      } else {
        $("baseSummary").textContent = `Поиск прерван: ${job.error || "ошибка движка"}. `
          + (remoteCommands() ? "Проверьте доступные результаты и сохраните черновик."
            : "Сохраните черновик и повторите незавершённые позиции.");
      }
    } else if ((job.awaiting_provider === true || job.awaiting_supplier === true || job.awaiting_slice === true) && job.status === "running") {
      const reasons = [];
      if (job.awaiting_provider === true) reasons.push(job.awaiting_provider_reason || "поисковый сервис временно недоступен");
      if (job.awaiting_supplier === true) reasons.push(job.awaiting_supplier_reason || "обращение к поставщику временно отложено");
      if (job.awaiting_slice === true) reasons.push(job.awaiting_slice_reason || "завершён ограниченный проверочный запуск; оставшиеся проверки сохранены для продолжения");
      $("baseSummary").textContent = `Проверки отложены: ${reasons.join("; ")}. Полученные предложения и скриншоты доступны. Незавершённые проверки отмечены в отчёте.`;
      setTimeout(() => pollResearch(jobId, 0, epoch), 5000);
    } else if (job.status === "done") {
      activeResearchJob = "";
    } else {
      setTimeout(() => pollResearch(jobId, 0, epoch), 1500);
    }
  } catch (error) {
    if (!current()) return;
    $("baseSummary").textContent = `Связь с поиском прервана: ${error.message}. Повторяем подключение…`;
    if (recoveryUntil && Date.now() >= recoveryUntil) {
      activeResearchJob = "";
      if (researchView.state !== "ready") researchView.state = "unavailable";
      renderWorkflow();
      $("baseSummary").textContent = "Связь с поиском прервана. Состояние частичных отчётов пока неизвестно.";
      return;
    }
    setTimeout(() => pollResearch(jobId, recoveryUntil, epoch), 5000);
  }
}
let continuationView = null;
let continuationPending = "";
let continuationError = "";
/** Expose the explicit supplier continuation only on the supported local engine. */
function renderResearchContinuation(jobId, job) {
  if (jobId !== activeResearchJob) return;
  if (continuationView?.id !== jobId) continuationError = "";
  continuationView = { id: jobId, job };
  const button = $("researchContinueBtn"), message = $("researchContinueMessage");
  if (!button?.style || !message) return;
  if (remoteCommands()) {
    button.hidden = true;
    button.disabled = true;
    message.textContent = "";
    return;
  }
  const paused = /^[0-9a-f]{12}$/.test(jobId) && job && ["pending", "running"].includes(job.status)
    && job.awaiting_supplier === true && job.awaiting_provider !== true
    && !job.cancel_requested && !job.first_stop && !job.error && !job.error_code;
  const retry = job?.awaiting_supplier_retry_at;
  const known = typeof retry === "number" && Number.isFinite(retry) && retry > 0;
  button.style.display = paused || continuationPending === jobId ? "" : "none";
  button.disabled = !!continuationPending || !paused || !known || retry * 1000 > Date.now();
  button.onclick = continueResearchExplicitly;
  message.textContent = continuationError || (continuationPending === jobId
    ? "Продолжаем проверки…" : paused ? known
      ? `Пауза поставщика. Продолжение доступно после ${new Date(retry * 1000).toLocaleString()}.`
      : "Пауза поставщика: время продолжения пока неизвестно." : "");
}
/** Submit an explicitly requested local continuation and keep its active poll. */
async function continueResearchExplicitly() {
  if (remoteCommands()) return;
  const id = activeResearchJob;
  if (!id || continuationView?.id !== id || continuationPending) return;
  renderResearchContinuation(id, continuationView.job);
  if ($("researchContinueBtn").disabled) return;
  continuationPending = id; continuationError = "";
  renderResearchContinuation(id, continuationView.job);
  try {
    const response = await fetch(`${engineUrl()}/research/${encodeURIComponent(id)}/continue`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}),
    });
    await requireOk(response);
    if (activeResearchJob === id) await pollResearch(id);
  } catch (error) {
    if (activeResearchJob === id) continuationError = `Продолжение не выполнено: ${error.message}`;
  } finally {
    if (continuationPending === id) continuationPending = "";
    if (activeResearchJob === id && continuationView?.id === id)
      renderResearchContinuation(id, continuationView.job);
  }
}
window.POS.openSource = (index) => {
  const file = parsedSpecFiles[index];
  if (!file && remoteSourceDocuments[index]?.url) { window.open(engineUrl()+remoteSourceDocuments[index].url,"_blank","noopener"); return; }
  if (!file) return alert("Исходный файл недоступен — распознайте спецификацию повторно");
  if (!sourceUrls[index]) sourceUrls[index] = URL.createObjectURL(file);
  window.open(sourceUrls[index], "_blank", "noopener");
};
window.addEventListener("beforeunload", () => sourceUrls.forEach((url) => url && URL.revokeObjectURL(url)));
if ($("fixDate")) $("fixDate").valueAsDate = new Date();

// Экспортируем также исходники: без них после восстановления нельзя сверить строки.
const DRAFT_VERSION = 1;
const DRAFT_SOURCE_TYPES = {
  pdf: "application/pdf", jpg: "image/jpeg", jpeg: "image/jpeg",
  png: "image/png", tif: "image/tiff", tiff: "image/tiff",
  docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  xlsm: "application/vnd.ms-excel.sheet.macroEnabled.12", xls: "application/vnd.ms-excel",
};
/** Save a browser blob and release its temporary URL after the download has started. */
function saveReportBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  // A slow download must keep access to the blob while the browser accepts it.
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

/** Recognize definitive native loss without mistaking temporary transport failure for revocation. */
async function nativeArchiveRefused(response) {
  if ([404, 410].includes(response.status)) return true;
  if (response.status !== 409) return false;
  try {
    const { detail } = await response.clone().json();
    return ["runner_artifact_missing", "runner_artifact_changed"].includes(detail);
  } catch {
    return false;
  }
}

/** Retrieve only the current job's registered ZIP; let the server verify its stored bytes. */
async function downloadNativeResearch() {
  const entry = researchView.zip;
  if (!entry || researchView.state !== "ready" || reportTransfer) return;
  const controller = new AbortController();
  reportTransfer = controller;
  reportTransferError = "";
  const deadline = setTimeout(() => controller.abort(), 30000);
  renderWorkflow();
  try {
    const response = await fetch(engineUrl() + entry.url, { signal: controller.signal, redirect: "error" });
    if (await nativeArchiveRefused(response)) {
      if (reportTransfer === controller && researchView.zip?.url === entry.url) {
        rejectedZipUrls.add(entry.url);
        researchView = { ...researchView, state: "unavailable", zip: null };
      }
      return;
    }
    await requireOk(response);
    const archive = await response.blob();
    if (reportTransfer === controller && researchView.zip?.url === entry.url) saveReportBlob(archive, entry.name);
  } catch {
    if (reportTransfer === controller) reportTransferError = "Не удалось скачать сводку ZIP. Попробуйте ещё раз.";
  } finally {
    clearTimeout(deadline);
    if (reportTransfer === controller) {
      reportTransfer = null;
      renderWorkflow();
    }
  }
}

/** Download an exact remote ZIP or assemble the local report from the current snapshot. */
async function downloadResearchReport(reportPositions = positions, button = $("researchReportBtn")) {
  if (remoteCommands()) return downloadNativeResearch();
  if (!reportPositions.length) return alert("Нет позиций для сводки");
  button.disabled = true;
  try {
    const response = await fetch(engineUrl() + "/research/package", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        object_name: $("objectName").value.trim(),
        positions: reportPositions.map((p) => ({
          ...p,
          research_status: p._researchStatus || "",
          research_reason: p._researchReason || "",
          research_target: p._target || 0,
          candidates: researchCandidates(p),
          diagnostics: p._researchDiagnostics || [],
          source_checks: p._sourceChecks || [],
          catalogue_read: !!p._catalogueRead,
          catalogue_coverage_warning: p._coverageWarning || "",
          catalogue_product_id: p._catalogueProductId || "",
          catalogue_revision: p._catalogueRevision || 0,
          catalogue_refresh_attempts: p._catalogueRefreshAttempts || [],
        })),
      }),
    });
    await requireOk(response);
    saveReportBlob(await response.blob(), `сводка-поиска-${new Date().toISOString().slice(0, 10)}.zip`);
  } catch (error) {
    alert("Не удалось скачать сводку: " + error.message);
  } finally {
    button.disabled = false;
  }
}
for (const id of ["researchReportBtn", "researchReviewReportBtn"]) {
  const button = $(id);
  if (!button) continue;
  // Both entry points share exactly the same published-report state.
  button.onclick = () => downloadResearchReport(id === "researchReportBtn" && buildReportSnapshot || positions, button);
}
function fileDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}
$("saveDraftBtn").onclick = async () => {
  if (!positions.length && !sourceOutcomes.length) return alert("Нет результатов для сохранения");
  const button = $("saveDraftBtn");
  button.disabled = true;
  try {
    const sources = await Promise.all(parsedSpecFiles.map(async (file) => ({
      name: file.name, type: file.type, data: await fileDataUrl(file),
    })));
    const draft = {
      version: DRAFT_VERSION,
      object_name: $("objectName").value,
      discipline: $("discipline").value,
      fix_date: $("fixDate").value,
      unique_names: $("uniqueNames").value,
      positions,
      sources,
      source_outcomes: sourceOutcomes,
      research_job_id: researchView.jobId || null,
    };
    const url = URL.createObjectURL(new Blob([JSON.stringify(draft)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `сметчик-черновик-${new Date().toISOString().slice(0, 10)}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (error) {
    alert("Не удалось сохранить черновик: " + error.message);
  } finally {
    button.disabled = false;
  }
};
$("loadDraftBtn").onclick = () => $("draftInput").click();
$("draftInput").onchange = async (event) => {
  const file = event.target.files[0];
  event.target.value = "";
  if (!file) return;
  const epoch = ++workspaceEpoch;
  try {
    const draft = JSON.parse(await file.text());
    if (draft.version !== DRAFT_VERSION || !Array.isArray(draft.positions)
        || (!draft.positions.length && !draft.source_outcomes?.length) || draft.positions.length > 5000
        || !Array.isArray(draft.sources))
      throw new Error("неверный формат или версия черновика");
    if (draft.source_outcomes != null && (!Array.isArray(draft.source_outcomes)
        || draft.source_outcomes.some((o) => !o || typeof o !== "object"
          || !["done", "partial", "failed", "not_attempted"].includes(o.status)
          || typeof o.code !== "string" || typeof o.filename !== "string")))
      throw new Error("повреждён отчёт об обработке исходников");
    const sources = await Promise.all(draft.sources.map(async (source) => {
      const ext = typeof source.name === "string" ? source.name.split(".").pop().toLowerCase() : "";
      if (!DRAFT_SOURCE_TYPES[ext] || typeof source.data !== "string"
          || !/^data:[^;]*;base64,/.test(source.data))
        throw new Error("повреждён исходный файл в черновике");
      const blob = await (await fetch(source.data)).blob();
      return new File([blob], source.name, { type: DRAFT_SOURCE_TYPES[ext] });
    }));
    if (draft.positions.some((p) => !p || typeof p !== "object"
        || !Number.isInteger(p.number) || typeof p.name !== "string"
        || !Array.isArray(p.offers)
        || (p.source_index != null &&
            (!Number.isInteger(p.source_index) || p.source_index < 0 || p.source_index >= sources.length))))
      throw new Error("повреждены позиции или ссылки на исходные файлы");
    const restored = draft.positions.map(normalizePos);
    if (epoch !== workspaceEpoch) return;
    sourceUrls.forEach((url) => url && URL.revokeObjectURL(url));
    sourceUrls = [];
    parsedSpecFiles = sources;
    sourceOutcomes = Array.isArray(draft.source_outcomes) ? draft.source_outcomes : [];
    remoteSourceDocuments = [];
    positions = restored;
    resetBuildResult();
    attachResearch(draft.research_job_id);
    $("objectName").value = String(draft.object_name || "");
    if (["ЭМ", "АК"].includes(draft.discipline)) $("discipline").value = draft.discipline;
    $("fixDate").value = String(draft.fix_date || "");
    $("uniqueNames").value = String(draft.unique_names || "");
    renderPositions();
    const waiting = positions.filter((p) => p._researchStatus === "pending").length;
    $("baseSummary").textContent = `Черновик восстановлен: ${positions.length} позиций; ${positions.filter(reviewPending).length} требуют решения`
      + (!activeResearchJob && waiting
        ? (remoteCommands() ? `. Нет активного поиска по ${waiting} позициям.`
          : `; ${waiting} ждут поиска — запустите поиск цен вручную`) : "");
    renderSourceSummary();
    showWorkflowStage("review");
    if (activeResearchJob) pollResearch(activeResearchJob);
  } catch (error) {
    alert("Не удалось открыть черновик: " + error.message);
  }
};

wireDrop("dropSpec", "specInput", specFiles, "specFiles", [".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".docx", ".xlsx", ".xlsm", ".xls"]);
wireDrop("dropLetter", "letterInput", letterFiles, "letterFiles", [".pdf"]);

/** Keep the upload action and visible file count synchronized with native drop zones. */
function syncParseFiles() {
  const count = specFiles.length + letterFiles.length;
  const parse = $("parseBtn");
  parse.disabled = parseBusy || !count;
  parse.textContent = parseBusy ? "Распознаём…" : "Распознать и найти цены";
  if ($("specFileNote")) $("specFileNote").textContent = count
    ? `Выбрано файлов: ${count}` : "После загрузки станет доступен поиск цен.";
}

if (typeof MutationObserver !== "undefined") {
  const fileObserver = new MutationObserver(syncParseFiles);
  for (const id of ["specFiles", "letterFiles"]) fileObserver.observe($(id), { childList: true });
}
syncParseFiles();

/* ---------- шаг 1 → 2: распознать + заполнить из базы ---------- */
/** Replace workspace inputs only after successful native parsing and open review. */
function applyParsedResult(data) {
    sourceUrls.forEach((url) => url && URL.revokeObjectURL(url));
    sourceUrls = [];
    parsedSpecFiles = [...specFiles];
    sourceOutcomes = Array.isArray(data.source_outcomes) ? data.source_outcomes : [];
    positions = data.positions.map(normalizePos);
    resetBuildResult();
    attachResearch(data.research_job_id);
    if (activeResearchJob) positions.forEach((p) => { p._researchStatus = "pending"; });
    renderPositions();
    const imageSource = specFiles.some((f) => /\.(jpe?g|png|tiff?)$/i.test(f.name));
    const missingQty = positions.filter((p) => !(Number(p.qty) > 0)).map((p) => p.number);
    const missingUnit = positions.filter((p) => !String(p.unit).trim()).map((p) => p.number);
    const pending = positions.filter(reviewPending).map((p) => p.number);
    $("baseSummary").textContent = `Автоматический поиск запущен для ${positions.length} строк. Можно сверять распознавание во время поиска. Сохраните черновик, чтобы вернуться к нему после перезагрузки страницы.`;
    if (imageSource || pending.length || missingQty.length || missingUnit.length)
      $("baseSummary").title = `Сверьте OCR с оригиналом перед сборкой. Требуют решения: ${pending.length}; нет количества: ${missingQty.join(", ") || "нет"}; нет единицы: ${missingUnit.join(", ") || "нет"}.`;
    const failures = sourceOutcomeSummary();
    renderSourceSummary();
    if (!activeResearchJob) $("baseSummary").textContent = `Сохранено ${positions.length} строк. Проверьте распознавание.`
      + (remoteCommands() ? "" : " Для проверенных позиций можно отдельно запустить поиск цен.")
      + (failures ? ` Проблемы исходников: ${failures}.` : "");
    showWorkflowStage("review");
    if (activeResearchJob) pollResearch(activeResearchJob);
}

$("parseBtn").onclick = async () => {
  if (!specFiles.length && !letterFiles.length)
    return alert("Добавьте файлы спецификации или письма");
  const fd = new FormData();
  fd.append("object_name", $("objectName").value.trim());
  fd.append("discipline", $("discipline").value);
  fd.append("unique_names", $("uniqueNames").value);
  specFiles.forEach((f) => fd.append("specs", f));
  letterFiles.forEach((f) => fd.append("letters", f));

  if (parseBusy) return;
  const epoch = ++workspaceEpoch;
  parseBusy = true;
  syncParseFiles();
  try {
    let data;
    if (remoteCommands()) {
      const fingerprint=await uploadFingerprint({object_name:$("objectName").value.trim(),discipline:$("discipline").value,unique_names:$("uniqueNames").value},[['spec',specFiles],['letter',letterFiles]]);
      const state = await submitCommand("parse", fd, fingerprint);
      if (epoch !== workspaceEpoch) return;
      data = state.result;
      remoteSourceDocuments = (state.source_documents || []).filter((item) => item.kind === "spec").sort((a, b) => a.index - b.index);
    } else {
      const r=await fetch(engineUrl()+"/parse",{method:"POST",body:fd});await requireOk(r);data=await r.json();
    }
    if (epoch !== workspaceEpoch) return;
    applyParsedResult(data);
    if (remoteCommands()) consumeCommand('parse');
  } catch (e) {
    alert("Не удалось распознать: " + e.message + "\nМожно заполнить вручную.");
  } finally {
    parseBusy = false;
    syncParseFiles();
  }
};

/** Open the editor from the manual entry point and place the cursor in the selected row. */
function openManualReview(addNew) {
  workspaceEpoch += 1;
  if (addNew || !positions.length) addPosition();
  renderPositions();
  showWorkflowStage("review", false);
  if (typeof focusEstimatorPosition === "function") focusEstimatorPosition(addNew ? positions.length - 1 : 0);
  else $("reviewTitle")?.focus();
}

$("manualBtn").onclick = () => openManualReview(false);
$("addPosBtn").onclick = () => openManualReview(true);
if (remoteCommands()) {
  $("refillBtn").hidden = true;
  $("bulkPriceBtn").hidden = true;
} else {
  $("refillBtn").onclick = fillFromBase;
  $("bulkPriceBtn").onclick = () => bulkSearch("bulkPriceBtn");
}
for (const id of ["objectName", "discipline", "fixDate"]) {
  $(id).addEventListener("change", renderWorkflow);
}

// Заполняет позиции готовыми блоками из базы (без онлайн-поиска), помечает «нет в базе».
async function fillFromBase() {
  if (!positions.length) return;
  const ready = positions.map((p, i) => (!p.is_unique && !reviewPending(p) ? i : -1)).filter((i) => i >= 0);
  const invalid = ready.filter((i) => !(Number(positions[i].qty) > 0) || !String(positions[i].unit).trim());
  if (invalid.length)
    return alert(`Сначала заполните количество и единицу у позиций: ${invalid.map((i) => positions[i].number).join(", ")}`);
  if (!ready.length) return alert("Пока нет проверенных позиций для поиска в базе");
  $("baseSummary").textContent = "запрос к базе…";
  try {
    const r = await fetch(engineUrl() + "/base/fill", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ positions: ready.map((i) => positions[i]).map((p) => ({
        number: p.number, name: p.name, full_name: p.full_name || p.name, type_mark: p.type_mark, ...positionAlternatives(p), unit: p.unit,
        qty: p.qty, discipline: p.discipline, needs_review: p.needs_review,
        review_issue: p.review_issue, review_accepted: p.review_accepted,
        review_fields: p.review_fields, source_is_image: p.source_is_image,
      source_evidence: p.source_evidence, source_index: p.source_index, offers: [],
      })) }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || r.statusText);
    const d = await r.json();
    d.results.forEach((res, i) => {
      const position = positions[ready[i]];
      position.offers = (res.offers || []).map((o) => ({ ...o, _busy: false }));
      position._in_base = res.in_base;
      position._candidates = res.candidates || [];
      position._sourceChecks = res.source_checks || [];
      position._researchStatus = res.status || "not_started";
      position._researchReason = res.reason || "";
      position._researchDiagnostics = res.diagnostics || [];
      position._comparableSources = res.comparable_sources;
      position._coverage = res.coverage;
      applyCatalogueMetadata(position, res);
    });
    renderPositions();
    $("baseSummary").textContent = `в каталоге: ${d.found} из ${d.total} позиций; цены и причины показаны в результатах`;
  } catch (e) {
    $("baseSummary").textContent = "база недоступна: " + e.message;
  }
}

/* ---------- шаг 3: сборка (без ТСН, без онлайн-поиска) ---------- */
/** Point a precondition at its first affected editor row without changing its data. */
function positionBuildBlock(affected, message, field = "") {
  const position = affected[0];
  return { message, position, field, label: `Открыть позицию №${position.number}` };
}

/** Explain which original build precondition still prevents document generation. */
function buildBlockReason() {
  if (!$("objectName").value.trim())
    return { message: "Укажите наименование объекта.", field: "objectName", label: "Указать объект" };
  if (!positions.length) return { message: "Добавьте позиции." };
  if (sourceOutcomes.some((outcome) => outcome.status !== "done"))
    return { message: "Не все исходные файлы обработаны. Сохраните черновик и проверьте файлы.",
      field: "specPickBtn", label: "Открыть исходники" };
  const pending = positions.filter(reviewPending);
  if (pending.length)
    return positionBuildBlock(pending, `Сверьте или примите с замечанием позиции № ${pending.map((position) => position.number).join(", ")}.`);
  const incomplete = positions.filter((position) => !(Number(position.qty) > 0) || !String(position.unit).trim());
  if (incomplete.length) {
    const field = Number(incomplete[0].qty) > 0 ? "unit" : "qty";
    return positionBuildBlock(incomplete, `Заполните количество и единицу у позиций № ${incomplete.map((position) => position.number).join(", ")}.`, field);
  }
  const unfinished = positions.filter((position) => ["pending", "running", "stale", "error"].includes(position._researchStatus));
  if (unfinished.length) {
    const numbers = unfinished.map((position) => position.number).join(", ");
    const action = activeResearchJob ? "Дождитесь завершения поиска"
      : remoteCommands() ? "Проверьте результаты прерванного поиска"
      : "Повторите поиск";
    return positionBuildBlock(unfinished, `${action} по позициям № ${numbers}.`);
  }
  const unpriced = positions.filter((position) =>
    !isGraftioEquipment(position) && !position.offers.some((offer) => Number(offer.price_with_vat) > 0));
  if (unpriced.length)
    return positionBuildBlock(unpriced, `Добавьте подтверждённую цену для позиций № ${unpriced.map((position) => position.number).join(", ")}.`);
  const unitPending = positions.filter((position) => position.offers.some((offer) => offer.unit_review_required));
  if (unitPending.length)
    return positionBuildBlock(unitPending, `Проверьте единицы продажи и комплектацию у позиций № ${unitPending.map((position) => position.number).join(", ")}.`);
  const modelPending = positions.filter((position) => position.offers.some((offer) => offer.match_review_required && !offer.model_review_accepted));
  if (modelPending.length)
    return positionBuildBlock(modelPending, `Сверьте марки у предложений в позициях № ${modelPending.map((position) => position.number).join(", ")}.`);
  return null;
}

/** Focus the first current build blocker using the existing editor or the source form. */
function focusBuildBlocker() {
  const blocker = buildBlockReason();
  if (!blocker?.label) return;
  if (!blocker.position) {
    showWorkflowStage("start", false);
    $(blocker.field)?.focus();
    return;
  }
  const index = positions.indexOf(blocker.position);
  if (blocker.field && typeof focusEstimatorPosition === "function") focusEstimatorPosition(index, blocker.field);
  else if (typeof selectEstimatorPosition === "function") selectEstimatorPosition(index, { showEvidence: true, focusHeading: true });
}

if ($("focusBuildBlocker")) $("focusBuildBlocker").onclick = focusBuildBlocker;

/** Derive result labels from the submitted build payload rather than the editable form. */
function describeBuildInput(body) {
  if (!body || typeof body !== "object" || !Array.isArray(body.positions)
      || !body.positions.length || body.positions.length > 5000 || typeof body.object_name !== "string") return "";
  const name = body.object_name.trim();
  const date = typeof body.fix_date === "string" && /^\d{2}\.\d{2}\.\d{4}$/.test(body.fix_date) ? body.fix_date : "";
  const disciplines = [...new Set(body.positions.map((position) => position?.discipline)
    .filter((value) => ["ЭМ", "АК"].includes(value)))];
  return [name, disciplines.join(" / "), date].filter(Boolean).join(" · ");
}

/** Read saved build labels when their recorded fingerprint contains the original JSON body. */
function describeRestoredBuild(record) {
  try {
    return describeBuildInput(JSON.parse(record.fingerprint));
  } catch {
    return "";
  }
}

/** Submit an eligible document build and show the actual result stage while it runs. */
$("buildBtn").onclick = async () => {
  const block = buildBlockReason();
  if (block || buildState === "running") return;
  const uncertain = positions.filter(reviewUncertain);
  if (uncertain.length && !confirm(`В документ войдут ${uncertain.length} позиций с неустранённой неопределённостью:\n${uncertain.map((p) => `№${p.number}: ${p.review_issue}`).join("\n")}\n\nИспользовать текущие данные?`)) return;
  // The server validates final independent sources and explicit letter/own exceptions.
  const body = {
    object_name: $("objectName").value.trim(),
    fix_date: $("fixDate").value ? $("fixDate").value.split("-").reverse().join(".") : "",
    use_tsn: false,
    skip_search: true,
    source_outcomes: sourceOutcomes,
    positions: positions.map((p) => ({
      number: p.number, name: p.name, full_name: p.full_name, type_mark: p.type_mark, ...positionAlternatives(p),
      unit: p.unit, qty: p.qty, is_unique: p.is_unique, needs_review: p.needs_review,
      review_issue: p.review_issue, review_accepted: p.review_accepted,
      review_fields: p.review_fields, source_is_image: p.source_is_image,
      source_evidence: p.source_evidence, source_index: p.source_index,
      discipline: p.discipline,
      offers: p.offers,
    })),
  };
  const epoch = ++buildEpoch;
  buildDetails = describeBuildInput(body);
  buildReportSnapshot = positions.map((p) => JSON.parse(JSON.stringify(p)));
  $("progressWrap").style.display = "block";
  $("downloads").replaceChildren();
  $("stepText").textContent = "";
  $("logBox").textContent = "";
  setStatus("running", "Запуск…");
  showWorkflowStage("result");
  try {
    if (remoteCommands()) {
      const raw = JSON.stringify(body);
      const state = await submitCommand("build", raw, raw);
      if (epoch !== buildEpoch) return;
      renderNativeBuild(state.job_id, state);
      consumeCommand("build");
      return;
    }
    const response = await requireOk(await fetch(engineUrl() + "/build", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }));
    const { job_id: jobId } = await response.json();
    if (epoch !== buildEpoch) return;
    if (!/^[0-9a-f]{12}$/.test(jobId)) throw new Error("Сборка не подтверждена.");
    pollJob(jobId, {
      bar: "barFill", step: "stepText", log: "logBox",
      onDone: (job) => {
        // The build belongs to this editor snapshot even if a newer workspace is opened.
        if (epoch === buildEpoch) renderLocalBuild(jobId, job);
      },
      onError: (job) => {
        // A superseded polling result cannot interrupt the current calculation.
        if (epoch === buildEpoch) setStatus("error", "Ошибка: " + (job.error || ""));
      },
    });
  } catch (error) {
    if (epoch === buildEpoch) setStatus("error", "Ошибка: " + error.message);
  }
};

const DOCUMENT_OUTPUTS = {
  kac: { heading: "КАЦ", description: "Таблица цен и выбранных предложений", action: "Скачать Excel" },
  tkp: { heading: "Том ТКП", description: "Карточки поставщиков и подтверждающие материалы", action: "Скачать PDF" },
  tsn: { heading: "ТСН-2001", description: "", action: "Скачать Excel" },
  research_xlsx: { heading: "Проверки источников", description: "", action: "Скачать Excel" },
  research_package: { heading: "Проверки и снимки", description: "", action: "Скачать ZIP" },
};

/** Add one accessible result card for a known output or an original artifact name. */
function outputCard(link, output, fallback) {
  const entry = DOCUMENT_OUTPUTS[output];
  const card = document.createElement("div");
  card.className = "workflow-artifact";
  const details = document.createElement("div");
  const heading = document.createElement("h3");
  heading.textContent = entry?.heading || fallback;
  details.append(heading);
  if (entry?.description) {
    const description = document.createElement("p");
    description.textContent = entry.description;
    details.append(description);
  }
  link.className = "workflow-button" + (output === "kac" ? " workflow-primary" : "");
  link.textContent = entry?.action || "Скачать";
  card.append(details, link);
  return card;
}

/** Present only manifest-registered documents bound to the completed remote build. */
function renderNativeBuild(jobId, job) {
  const artifacts = nativeDownloads(jobId, job);
  $("downloads").replaceChildren(...artifacts.map((entry) => {
    // The artifact name also works when the native snapshot supplies no output aliases.
    const output = entry.name.split(".")[0].toLowerCase();
    return outputCard(nativeDownloadLink(entry), output, entry.name);
  }));
  setStatus(artifacts.length ? "done" : "error", artifacts.length
    ? "Документы готовы" : "Документы для скачивания не опубликованы.");
}

/** Preserve existing local output endpoints and the snapshot used for its research package. */
function renderLocalBuild(jobId, job) {
  const outputs = (job.outputs || []).filter((kind) => typeof kind === "string" && /^[a-z0-9_]+$/.test(kind));
  $("downloads").replaceChildren(...outputs.map((kind) => {
    const link = document.createElement("a");
    link.href = `${engineUrl()}/jobs/${jobId}/download/${kind}`;
    return outputCard(link, kind, kind);
  }));
  setStatus("done", job.coverage_warnings?.length
    ? "Документы готовы; ошибки и неопределённые источники сохранены в сводке" : "Документы готовы");
}

/** Make a replaced workspace independent of late results from an older build. */
function resetBuildResult() {
  buildEpoch += 1;
  buildState = "idle";
  buildDetails = "";
  buildReportSnapshot = null;
  $("progressWrap").style.display = "none";
  $("downloads").replaceChildren();
}

/** Show accurate work, success and failure states in the result stage. */
function setStatus(state, text) {
  buildState = state;
  const status = $("statusText");
  status.className = "status " + state;
  status.textContent = text;
  $("progressWrap").style.display = state === "done" && text === "Документы готовы" ? "none" : "block";
  if ($("resultState")) {
    $("resultState").dataset.state = state;
    $("resultState").textContent = state === "running" ? "Сборка выполняется"
      : state === "done" ? "Сборка завершена" : "Сборка не завершена";
    $("resultState").hidden = false;
  }
  renderWorkflow();
}

/** Restore only original-file links from older parsing without applying its positions. */
async function restoreOriginals(epoch, record) {
  const original = pendingCommand("parse") || lastCommand("parse");
  if (!original?.job_id || original.generation >= record.generation) return;
  try {
    const response = await requireOk(await fetch(`${engineUrl()}/jobs/${original.job_id}`));
    const saved = await response.json();
    if (epoch !== workspaceEpoch || saved.job_id !== original.job_id) return;
    for (const file of saved.source_documents || []) {
      if (file.kind === "spec" && Number.isInteger(file.index)
          && positions.some((position) => position.source_index === file.index && position.source_evidence?.source_hash === file.sha256)
          && file.url === `/runner-inputs/${original.job_id}/${file.sha256}`) remoteSourceDocuments[file.index] = file;
    }
  } catch {
    // An unproven original link stays unavailable without hiding the restored research.
  }
}

/** Restore the newest saved workspace through GET only and reopen native terminal downloads. */
async function restoreRemoteCommands() {
  const epoch = workspaceEpoch;
  try {
    const plan = remoteRestorePlan();
    if (plan.kind === "research" || plan.kind === "research_unknown") {
      positions = plan.positions.map(normalizePos);
      if (plan.kind === "research_unknown") {
        renderPositions();
        showWorkflowStage("review");
        $("baseSummary").textContent = "Отправка поиска не подтверждена. Сохранённые позиции восстановлены.";
        return;
      }
      attachResearch(plan.record.job_id);
      positions.forEach((position) => { position._researchStatus = "pending"; });
      renderPositions();
      showWorkflowStage("review");
      pollResearch(activeResearchJob);
      restoreOriginals(epoch, plan.record);
    } else if (plan.kind === "parse") {
      if (!plan.record.job_id)
        throw new Error("Отправка распознавания не подтверждена. Повторите те же исходники: сохранённый ключ не изменится.");
      const state = await awaitCommand("parse", plan.record);
      if (epoch !== workspaceEpoch || remoteRestorePlan().kind !== "parse") return;
      remoteSourceDocuments = (state.source_documents || []).filter((item) => item.kind === "spec").sort((a, b) => a.index - b.index);
      applyParsedResult(state.result);
      consumeCommand("parse");
    }
    const build = pendingCommand("build") || lastCommand("build");
    if (build?.job_id && !(build.generation < plan.record?.generation)) {
      const currentBuild = ++buildEpoch;
      buildDetails = describeRestoredBuild(build);
      setStatus("running", "Восстанавливаем документы…");
      $("progressWrap").style.display = "block";
      showWorkflowStage("result");
      try {
        const state = await awaitCommand("build", build);
        if (epoch !== workspaceEpoch || currentBuild !== buildEpoch) return;
        renderNativeBuild(build.job_id, state);
        consumeCommand("build");
      } catch (error) {
        if (epoch === workspaceEpoch && currentBuild === buildEpoch) setStatus("error", error.message);
      }
    }
  } catch (error) {
    if (epoch === workspaceEpoch) $("baseSummary").textContent = error.message;
  }
}

renderWorkflow();
if (remoteCommands()) restoreRemoteCommands();
