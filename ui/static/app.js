"use strict";
/* HL7 -> FHIR dashboard frontend. Vanilla JS, no build step, no external
   requests -- it only talks to this server's /api/* endpoints.
   Honesty rule: sample data is always labelled "sample"; live panels only
   fill from real API responses. */

const $ = (id) => document.getElementById(id);
const STAGES = ["device", "mllp", "mirth", "transform", "fhir"];
let stackLive = false;
let busy = false;

/* ---------- small helpers ---------- */
function esc(text) {
  return String(text).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

async function api(path, options) {
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || ("HTTP " + response.status));
  return data;
}

/* Links that work both locally and behind Codespaces port forwarding:
   in Codespaces the UI host looks like <name>-3000.app.github.dev, so the
   Mirth/FHIR ports live on <name>-8443 / <name>-8090. */
function serviceUrl(port, path, scheme) {
  const host = window.location.hostname;
  const match = host.match(/^(.*)-3000(\..*)$/);
  if (match) return scheme + "://" + match[1] + "-" + port + match[2] + path;
  return scheme + "://" + host + ":" + port + path;
}

/* ---------- route stages ---------- */
function setStage(name, state, label) {
  const el = $("stage-" + name);
  el.className = "stage" + (state ? " " + state : "");
  el.querySelector(".stage-state").textContent = label || state || "idle";
}
function resetStages() { STAGES.forEach((s) => setStage(s, "", "idle")); }
function stagesSending() {
  setStage("device", "active", "sending");
  setStage("mllp", "active", "MLLP frame…");
  setStage("mirth", "", "waiting");
  setStage("transform", "", "waiting");
  setStage("fhir", "", "waiting");
}
function stagesFromResult(message) {
  if (!message || message.preview_only) {
    setStage("device", "success", "generated");
    ["mllp", "mirth", "transform", "fhir"].forEach((s) =>
      setStage(s, "retrying", "preview only"));
    return;
  }
  const retried = message.attempts > 1;
  setStage("device", message.ok ? "success" : "error",
           retried ? "retried ×" + (message.attempts - 1) : "sent");
  if (message.ok) {
    setStage("mllp", "success", "ACK AA");
    setStage("mirth", "success", "validated");
    setStage("transform", "success", "Bundle built");
    setStage("fhir", "success", "stored*");
  } else if (message.ack_code === "AE" || message.ack_code === "AR") {
    setStage("mllp", "error", "NAK " + message.ack_code);
    setStage("mirth", "error", "rejected");
    setStage("transform", "", "not run");
    setStage("fhir", "", "not reached");
  } else {
    setStage("mllp", "error", "no ACK");
    setStage("mirth", "error", "unreachable?");
    setStage("transform", "", "unknown");
    setStage("fhir", "", "unknown");
  }
}

/* ---------- stats + events ---------- */
function renderStats(stats) {
  if (!stats) return;
  $("stat-sent").textContent = stats.sent;
  $("stat-ok").textContent = stats.succeeded;
  $("stat-retries").textContent = stats.retries;
  $("stat-failed").textContent = stats.failed;
  $("stat-dup").textContent = stats.duplicate_deliveries;
  $("stat-latency").textContent =
    stats.last_latency_ms == null ? "—" : stats.last_latency_ms + " ms";
  $("stat-ack").textContent = stats.last_ack || "—";
}
function addEvents(events) {
  const list = $("events");
  (events || []).forEach((event) => {
    const li = document.createElement("li");
    li.className = "event " + (event.level || "info");
    const time = (event.time || "").slice(11, 19);
    li.innerHTML = "<time>" + esc(time) + "</time>" + esc(event.message);
    list.prepend(li);
  });
  while (list.children.length > 80) list.removeChild(list.lastChild);
}

/* ---------- HL7 / FHIR viewers ---------- */
function highlightHl7(raw) {
  return raw.split("\n").map((line) => {
    if (!line.trim()) return "";
    const seg = line.slice(0, 3);
    const cls = seg === "OBX" ? "seg-obx" : seg === "PID" ? "seg-pid" : "seg";
    let html = '<span class="' + cls + '">' + esc(seg) + "</span>" + esc(line.slice(3));
    // LOINC codes (e.g. 2345-7) and UCUM marker
    html = html.replace(/(\d{3,5}-\d)/g, '<span class="hl-code">$1</span>');
    html = html.replace(/UCUM/g, '<span class="hl-code">UCUM</span>');
    // Abnormal flag field |H| / |L| / |N|
    html = html.replace(/\|(HH|LL|H|L)\|/g,
      '|<span class="hl-flag-h">$1</span>|');
    html = html.replace(/\|N\|/g, '|<span class="hl-flag-n">N</span>|');
    return html;
  }).join("\n");
}
function highlightJson(value) {
  const json = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  return esc(json).replace(
    /(&quot;(\\.|[^&])*?&quot;)(\s*:)?|\b(true|false|null)\b|-?\d+(\.\d+)?([eE][+-]?\d+)?/g,
    (match, str, _esc, colon, bool) => {
      if (str) return colon
        ? '<span class="j-key">' + str + "</span>" + colon
        : '<span class="j-str">' + str + "</span>";
      if (bool) return '<span class="j-bool">' + match + "</span>";
      return '<span class="j-num">' + match + "</span>";
    });
}
function resourceBadges(resources) {
  const counts = {};
  (resources || []).forEach((r) => {
    const type = r.resourceType || "Resource";
    counts[type] = (counts[type] || 0) + 1;
  });
  $("resource-badges").innerHTML = Object.keys(counts).sort()
    .map((t) => '<span class="rbadge">' + esc(t) + " × " + counts[t] + "</span>")
    .join("");
}
function showHl7(raw, chipText, chipClass, title) {
  $("hl7-view").innerHTML = highlightHl7(raw || "(no message)");
  const chip = $("hl7-chip");
  chip.textContent = chipText;
  chip.className = "chip" + (chipClass ? " " + chipClass : "");
  if (title) $("hl7-title").textContent = title;
}
function showFhir(value, resources, chipText, chipClass, title) {
  $("fhir-view").innerHTML = highlightJson(value);
  resourceBadges(resources);
  const chip = $("fhir-chip");
  chip.textContent = chipText;
  chip.className = "chip" + (chipClass ? " " + chipClass : "");
  if (title) $("fhir-title").textContent = title;
}
function bundleResources(bundle) {
  if (!bundle || !Array.isArray(bundle.entry)) return [];
  return bundle.entry.map((e) => e.resource).filter(Boolean);
}

/* ---------- status + preview ---------- */
async function refreshStatus() {
  try {
    const status = await api("/api/status");
    stackLive = status.live;
    const mirth = $("dot-mirth"), fhir = $("dot-fhir");
    mirth.className = "dot " + (status.mirth_mllp.reachable ? "up" : "down");
    fhir.className = "dot " + (status.fhir.reachable ? "up" : "down");
    $("val-mirth").textContent = status.mirth_mllp.reachable
      ? "reachable " + status.config.mllp_host + ":" + status.config.mllp_port
      : "unreachable";
    $("val-fhir").textContent = status.fhir.reachable ? "reachable" : "unreachable";
    $("status-hint").textContent = status.live
      ? "Stack is up. Send a lab result — watch the route light up."
      : "Stack not fully reachable. Panels show labelled sample data until it is.";
    $("preview-banner").hidden = status.live;
    renderStats(status.stats);
  } catch (err) {
    $("status-hint").textContent = "Status check failed: " + err.message;
  }
}
async function loadPreview() {
  try {
    const preview = await api("/api/preview");
    if (preview.hl7) showHl7(preview.hl7, "sample preview", "", "HL7 v2 message (sample)");
    if (preview.fhir_bundle) {
      showFhir(preview.fhir_bundle, bundleResources(preview.fhir_bundle),
               "expected sample", "", "FHIR R4 Bundle (expected sample)");
    }
  } catch (err) {
    addEvents([{ level: "error", message: "Preview load failed: " + err.message }]);
  }
}
async function refreshFhirPanel() {
  const latest = await api("/api/fhir/latest");
  if (!latest.reachable) {
    showFhir({ note: "HAPI FHIR not reachable -- no live resources to show.",
               error: latest.error }, [], "unreachable", "error",
             "FHIR R4 resources (live)");
    return;
  }
  const resources = [].concat(latest.Patient || [], latest.DiagnosticReport || [],
                              latest.Observation || []);
  showFhir({
    source: "live from HAPI FHIR",
    totals: {
      Patient: latest.Patient_total,
      DiagnosticReport: latest.DiagnosticReport_total,
      Observation: latest.Observation_total,
    },
    resources: resources,
  }, resources, "live from HAPI", "live", "FHIR R4 resources (live)");
}

/* ---------- actions ---------- */
function setBusy(value) {
  busy = value;
  ["send-btn", "demo-btn", "reset-btn"].forEach((id) => { $(id).disabled = value; });
}
async function handleOutcome(outcome) {
  addEvents(outcome.events);
  renderStats(outcome.stats);
  const last = outcome.messages[outcome.messages.length - 1];
  if (last) {
    stagesFromResult(last);
    showHl7(last.raw,
            last.preview_only ? "ASTM preview" :
              (last.ok ? "live · ACK AA" : "live · " + (last.ack_code || "no ACK")),
            last.preview_only ? "" : (last.ok ? "live" : "error"),
            last.format === "astm" ? "ASTM E1394 records (preview)"
                                   : "HL7 v2 message (sent)");
  }
  if (last && last.ok && !last.preview_only) {
    // Give Mirth's destination a moment, then show what HAPI stored.
    await new Promise((resolve) => setTimeout(resolve, 900));
    await refreshFhirPanel().catch(() => {});
  }
  await refreshStatus();
}
async function post(path, payload) {
  if (busy) return;
  setBusy(true);
  stagesSending();
  try {
    const outcome = await api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {}),
    });
    await handleOutcome(outcome);
  } catch (err) {
    addEvents([{ level: "error", message: "Request failed: " + err.message }]);
    setStage("device", "error", "error");
  } finally {
    setBusy(false);
  }
}

$("send-btn").addEventListener("click", () => post("/api/send", {
  format: $("format").value,
  fail_mode: $("fail-mode").value,
  count: Number($("count").value),
  seed: Number($("seed").value || 42),
}));
$("demo-btn").addEventListener("click", () => post("/api/demo", {}));
$("reset-btn").addEventListener("click", async () => {
  const data = await api("/api/reset", { method: "POST", body: "{}" });
  renderStats(data.stats);
  $("events").innerHTML = "";
  resetStages();
  addEvents([{ level: "info", message: "Stats reset." }]);
});

/* ---------- init ---------- */
$("link-mirth").href = serviceUrl(8443, "/", "https");
$("link-fhir").href = serviceUrl(8090, "/fhir/Patient", "http");
resetStages();
loadPreview();
refreshStatus();
setInterval(refreshStatus, 5000);
