/* Jobby — The Agents tab: the AI engine, the approval queue, the facts bank
   and the run log. ES module, no build step. */

import { $, $$, api, esc, formatTimestamp, state, toast } from "./core.js";
import { openDrawer } from "./drawer.js";
import { setTab } from "./workspace.js";


const LEVELS = [
  ["", "Not set"],
  ["none", "None"],
  ["A1", "A1"],
  ["A2", "A2"],
  ["B1", "B1"],
  ["B2", "B2"],
  ["C1", "C1"],
  ["C2", "C2"],
  ["native", "Native"],
];

const crew = {
  loadedFor: null, // the profile whose data is on screen
  loading: false,
  overview: null,
  candidate: null,
};


const list = (value) => (Array.isArray(value) ? value.join(", ") : "");
const split = (value) => value.split(",").map((part) => part.trim()).filter(Boolean);


function when(iso) {
  return iso ? formatTimestamp(iso) : "";
}


export async function loadCrew() {
  if (crew.loading) return;
  crew.loading = true;
  try {
    const [overview, candidate] = await Promise.all([api("/api/crew"), api("/api/candidate")]);
    crew.overview = overview;
    crew.candidate = candidate;
    crew.loadedFor = state.profileId;
    fillForm();
    drawCrew();
  } catch (error) {
    toast(error.message || "Could not load the agents", true);
  } finally {
    crew.loading = false;
  }
}


/* Called on every render: draws the tab when it is showing, and fetches the
   first time it is opened (or after the profile changes). */
export function renderCrewPanel() {
  const showing = state.tab === "agents";
  const panel = $("#panel-agents");
  if (panel) panel.hidden = !showing;
  if (state.tab === "overview") {
    if (crew.loadedFor !== state.profileId) loadCrew();
    else drawDigest();
    return;
  }
  if (!showing) return;
  if (crew.loadedFor !== state.profileId) loadCrew();
  else drawCrew();
}


const LABELS = { "job-scout": "Find jobs now", "fit-checker": "Check fit", keeper: "Tidy list", writer: "Write" };


function drawDigest() {
  const list = $("#agents-digest");
  const data = crew.overview;
  if (!list || !data || !data.digest) return;
  const d = data.digest;
  const plural = (count, word) => count + " " + word + (count === 1 ? "" : "s");
  const rows = [];
  if (d.fits_waiting) rows.push(`<li><strong>${plural(d.fits_waiting, "strong fit")}</strong> waiting for your approval</li>`);
  if (d.drafts_waiting) rows.push(`<li><strong>${plural(d.drafts_waiting, "draft")}</strong> ready for your check</li>`);
  rows.push(`<li>${d.found_today ? plural(d.found_today, "new job") + " found today" : "No new jobs found yet today"}</li>`);
  if (d.trashed_today) rows.push(`<li>${plural(d.trashed_today, "weak or closed posting")} moved to Trash today</li>`);
  d.closing_soon.forEach((job) => {
    rows.push(`<li><button type="button" class="link-btn" data-crew-open="${job.id}">${esc(job.company)}: ${esc(job.role)}</button> closes ${esc(job.deadline)}</li>`);
  });
  if (!data.ai.available && data.engine.provider !== "off") {
    rows.push(`<li class="crew-empty">${esc(data.ai.message)}</li>`);
  }
  list.innerHTML = rows.join("");
}


function drawCrew() {
  const data = crew.overview;
  if (!data) return;
  drawDigest();
  const badge = $("#count-agents");
  if (badge) {
    badge.textContent = data.queue.length;
    badge.hidden = !data.queue.length;
  }

  const running = data.running || [];
  $$("[data-crew-run]").forEach((button) => {
    const busy = running.includes(button.dataset.crewRun);
    button.disabled = busy || (button.dataset.crewRun === "job-scout" && running.length > 0);
    button.textContent = busy ? "Working…" : LABELS[button.dataset.crewRun];
  });
  pollWhileRunning();

  const ai = data.ai;
  const status = $("#crew-engine-status");
  status.className = "crew-engine-status " + (ai.available ? "is-ready" : "is-missing");
  status.textContent = ai.available
    ? "Ready. " + (ai.version ? ai.version + ". " : "") + ai.message
    : ai.message;
  const source = $("#crew-facts-source");
  if (source) {
    const notes = {
      editor: "Your facts bank is empty, so the agents use your newest master resume from the LaTeX Editor as your facts.",
      pasted: "Your facts bank is empty, so the agents use the master resume below as your facts.",
      "": "Add facts here, or a master resume below or in the LaTeX Editor: the agents need one of them.",
    };
    source.hidden = !(data.facts_source in notes);
    source.textContent = notes[data.facts_source] || "";
  }
  $("#crew-calls").textContent =
    data.calls_today + " of " + data.engine.daily_calls + " AI calls used today";

  const queue = $("#crew-queue");
  queue.innerHTML = data.queue.length
    ? data.queue.map((item) => `
      <li class="crew-item" data-id="${item.id}">
        <div class="crew-item-main">
          <span class="crew-tag">${esc(item.kind)}</span>
          <strong>${esc(item.title)}</strong>
          <span class="panel-hint">${esc(item.agent)} · ${esc(when(item.created_at))}</span>
          ${item.detail ? `<p class="crew-detail">${esc(item.detail)}</p>` : ""}
        </div>
        <div class="crew-item-actions">
          ${item.application_id ? `<button type="button" class="btn btn-ghost" data-crew-open="${item.application_id}">Open job</button>` : ""}
          <button type="button" class="btn btn-ghost" data-crew-decide="rejected">Reject</button>
          <button type="button" class="btn btn-primary" data-crew-decide="approved">Approve</button>
        </div>
      </li>`).join("")
    : `<li class="crew-empty">Nothing waiting. When an agent finds a job or finishes a draft, it shows up here for you to approve.</li>`;

  const runs = $("#crew-runs");
  runs.innerHTML = data.runs.length
    ? data.runs.map((run) => `
      <li class="crew-item crew-run is-${esc(run.status)}">
        <details>
          <summary>
            <span class="crew-tag">${esc(run.agent)}</span>
            <strong>${esc(run.summary || run.status)}</strong>
            <span class="panel-hint">${esc(when(run.started_at))}${run.ai_calls ? " · " + run.ai_calls + " AI calls" : ""}${run.status === "failed" ? " · failed" : run.status === "running" ? " · running" : ""}</span>
          </summary>
          <pre class="crew-log">${esc(run.log || "No log.")}</pre>
        </details>
      </li>`).join("")
    : `<li class="crew-empty">No runs yet. Fill in your facts and conditions, then press Find jobs now.</li>`;
}


function fillForm() {
  const candidate = crew.candidate;
  if (!candidate) return;
  const c = candidate.conditions;
  $$(".crew-level").forEach((select) => {
    if (!select.options.length) {
      select.innerHTML = LEVELS.map(([value, label]) => `<option value="${value}">${label}</option>`).join("");
    }
  });
  $("#crew-facts").value = candidate.facts;
  $("#crew-resume").value = candidate.resume;
  $("#crew-roles").value = list(c.roles);
  $("#crew-locations").value = list(c.locations);
  $$('input[name="crew-mode"]').forEach((box) => {
    box.checked = c.work_modes.includes(box.value);
  });
  $("#crew-salary").value = c.min_salary == null ? "" : c.min_salary;
  $("#crew-visa").value = c.visa;
  $("#crew-german").value = c.german_level;
  $("#crew-english").value = c.english_level;
  $("#crew-exclude").value = list(c.exclude_keywords);
  $("#crew-exclude-companies").value = list(c.exclude_companies);
  $("#crew-notes").value = c.notes;
  $("#crew-level").value = c.level || "";
  $("#crew-english-only").checked = !!c.english_only;
  $("#crew-auto").checked = candidate.engine.auto_daily !== false;
  $("#crew-provider").value = candidate.engine.provider;
  $("#crew-model").value = candidate.engine.model;
  $("#crew-daily").value = candidate.engine.daily_calls;
  $("#crew-saved").textContent = candidate.updated_at ? "Saved " + when(candidate.updated_at) : "Not saved yet";
}


async function saveCandidate(payload, quiet) {
  try {
    crew.candidate = await api("/api/candidate", { method: "PUT", body: JSON.stringify(payload) });
    if (!quiet) toast("Saved");
    $("#crew-saved").textContent = "Saved " + when(crew.candidate.updated_at);
    crew.overview = await api("/api/crew");
    drawCrew();
    return true;
  } catch (error) {
    toast(error.message || "Could not save", true);
    return false;
  }
}


function saveFacts(event) {
  event.preventDefault();
  saveCandidate({
    facts: $("#crew-facts").value,
    resume: $("#crew-resume").value,
    conditions: {
      roles: split($("#crew-roles").value),
      locations: split($("#crew-locations").value),
      work_modes: $$('input[name="crew-mode"]:checked').map((box) => box.value),
      min_salary: $("#crew-salary").value.trim(),
      visa: $("#crew-visa").value,
      german_level: $("#crew-german").value,
      english_level: $("#crew-english").value,
      level: $("#crew-level").value,
      english_only: $("#crew-english-only").checked,
      exclude_keywords: split($("#crew-exclude").value),
      exclude_companies: split($("#crew-exclude-companies").value),
      notes: $("#crew-notes").value,
    },
  });
}


function saveEngine() {
  const daily = parseInt($("#crew-daily").value, 10);
  saveCandidate({
    engine: {
      provider: $("#crew-provider").value,
      model: $("#crew-model").value,
      daily_calls: Number.isFinite(daily) ? daily : 30,
      auto_daily: $("#crew-auto").checked,
    },
  }, true);
}


async function decide(itemId, decision) {
  try {
    await api("/api/crew/queue/" + itemId, { method: "PATCH", body: JSON.stringify({ state: decision }) });
    crew.overview.queue = crew.overview.queue.filter((item) => item.id !== itemId);
    drawCrew();
    toast(decision === "approved" ? "Approved" : "Rejected");
  } catch (error) {
    toast(error.message || "Could not save that decision", true);
  }
}


let pollTimer = 0;


/* While an agent works, re-read the tab every few seconds so the run log grows
   in front of you. Stops when nothing is running or the tab is left. */
function pollWhileRunning() {
  clearTimeout(pollTimer);
  if (!crew.overview || !crew.overview.running || !crew.overview.running.length) return;
  pollTimer = setTimeout(async () => {
    if (state.tab !== "agents" && state.tab !== "overview") return;
    try {
      crew.overview = await api("/api/crew");
      drawCrew();
    } catch (error) {
      return;
    }
    pollWhileRunning();
  }, 4000);
}


async function runAgent(name) {
  try {
    await api("/api/crew/agents/" + name + "/run", { method: "POST" });
    toast({ "job-scout": "Looking for new jobs…", "fit-checker": "Checking fit…", keeper: "Checking saved postings…" }[name] || "Started");
    crew.overview = await api("/api/crew");
    drawCrew();
  } catch (error) {
    toast(error.message || "Could not start the agent", true);
  }
}


export function bindCrewEvents() {
  $("#crew-facts-form").addEventListener("submit", saveFacts);
  $("#crew-refresh").addEventListener("click", loadCrew);
  $$("[data-crew-run]").forEach((button) => {
    button.addEventListener("click", () => runAgent(button.dataset.crewRun));
  });
  ["#crew-provider", "#crew-model", "#crew-daily", "#crew-auto"].forEach((selector) => {
    $(selector).addEventListener("change", saveEngine);
  });
  $("#digest-open-agents").addEventListener("click", () => setTab("agents"));
  $("#agents-digest").addEventListener("click", (event) => {
    const open = event.target.closest("[data-crew-open]");
    if (open) openDrawer(Number(open.dataset.crewOpen));
  });
  $("#crew-queue").addEventListener("click", (event) => {
    const open = event.target.closest("[data-crew-open]");
    if (open) {
      openDrawer(Number(open.dataset.crewOpen));
      return;
    }
    const button = event.target.closest("[data-crew-decide]");
    if (!button) return;
    const item = button.closest("[data-id]");
    decide(Number(item.dataset.id), button.dataset.crewDecide);
  });
}
