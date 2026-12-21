"use strict";

const byId = id => document.getElementById(id);
const form = byId("planner");
const historyPanel = byId("history");
const messages = {
  busy: "A plan is already in progress. Wait for it to finish.",
  slow_down: "Too many requests. Please wait a few minutes.",
  model_not_configured: "Connect a model to MAX before generating a plan.",
  model_unavailable: "The model couldn't return a plan. Check your provider settings.",
  github_access_denied: "GitHub refused access. Check the connection in Tools & apps or try later.",
  github_timeout: "GitHub took too long to respond.",
  github_unavailable: "GitHub is unavailable. Try again later.",
  not_found: "GitHub couldn't find an issue or document. Check the numbers and repository access.",
  not_an_open_issue: "Choose open issues only. Pull requests and closed issues are excluded.",
  no_recent_issues: "No open issues found among recent updates. Enter issue numbers to look them up directly.",
  repository_identity_changed: "The repository or default branch changed. Planning stopped.",
  plan_input_too_large: "There’s too much text for one plan. Try fewer issues.",
  history_unavailable: "Saved sources are unavailable.",
};

async function request(path, options) {
  const response = await fetch(path, options);
  if (response.status === 401) {
    location.replace("/");
    throw new Error("Sign in to MAX again.");
  }
  const data = await response.json();
  if (!response.ok) {
    const known = typeof data.detail === "string" && Object.hasOwn(messages, data.detail);
    throw new Error(known ? messages[data.detail] : "MAX couldn't complete the request.");
  }
  return data;
}

// Only host-validated source identifiers become links. Model prose stays plain text.
function sourceLinks({commit, issues, document: doc}) {
  const row = document.createElement("div");
  row.className = "sources";
  function link(label, path) {
    const a = document.createElement("a");
    a.textContent = label;
    a.href = "https://github.com/Flanxiyum001/Max/" + path;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    row.append(a);
  }
  link(commit.slice(0, 8), "commit/" + commit);
  link("Architecture", "blob/" + commit + "/ARCHITECTURE.md");
  link("Docs", "tree/" + commit + "/docs");
  if (doc) link(doc, "blob/" + commit + "/docs/" + doc);
  for (const number of issues) link("#" + number, "issues/" + number);
  return row;
}

let historyVersion = 0;
async function loadHistory() {
  const version = ++historyVersion;
  const entries = byId("entries");
  const status = byId("history-status");
  entries.replaceChildren();
  byId("clear").hidden = true;
  status.textContent = "Loading sources…";
  try {
    const data = await request("/api/self-plan/history");
    if (version !== historyVersion) return;
    for (const entry of data.entries) {
      const time = document.createElement("time");
      time.dateTime = entry.created_at;
      time.textContent = new Date(entry.created_at).toLocaleString();
      entries.append(time, sourceLinks(entry));
    }
    byId("clear").hidden = !data.entries.length;
    status.textContent = data.entries.length ? "" : "No saved sources.";
  } catch (error) {
    if (version !== historyVersion) return;
    status.textContent = "Couldn’t load saved sources.";
    // A malformed saved record may prevent listing but still allow deletion.
    byId("clear").hidden = error.message !== messages.history_unavailable;
  }
}

historyPanel.addEventListener("toggle", () => {
  if (historyPanel.open) loadHistory();
});
byId("clear").addEventListener("click", async () => {
  if (!confirm("Remove all saved source records from this MAX server?")) return;
  byId("clear").disabled = true;
  try {
    await request("/api/self-plan/history", {method: "DELETE"});
    await loadHistory();
  } catch (error) {
    byId("history-status").textContent = error.message === messages.busy
      ? messages.busy : "Couldn’t clear saved sources. Check local storage.";
  } finally {
    byId("clear").disabled = false;
  }
});

form.addEventListener("submit", async event => {
  event.preventDefault();
  const generate = byId("generate");
  if (generate.disabled) return;
  const status = byId("status");
  const raw = byId("issues").value.trim();
  const parts = raw ? raw.split(",").map(n => n.trim()) : [];
  if (parts.length > 3 || parts.some(n => !/^#?[1-9][0-9]{0,9}$/.test(n))) {
    status.textContent = "Enter up to three positive issue numbers, separated by commas.";
    byId("issues").focus();
    return;
  }
  const issues = [...new Set(parts.map(n => Number(n.replace("#", ""))))];
  const save = byId("save").checked;
  const body = {issues, document: byId("document").value || null, save_sources: save};
  byId("result").hidden = true;
  status.textContent = "Reading GitHub sources and preparing your plan…";
  for (const field of form.elements) field.disabled = true;
  byId("clear").disabled = true;
  try {
    const data = await request("/api/self-plan", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
    });
    byId("sources").replaceChildren(sourceLinks(data));
    byId("plan").textContent = data.plan;
    byId("result").hidden = false;
    status.textContent = save
      ? (data.sources_saved ? "Sources saved." : "Plan ready, but MAX couldn’t save the sources.")
      : "Plan ready.";
    byId("heading").focus();
    if (data.sources_saved && historyPanel.open) await loadHistory();
  } catch (error) {
    status.textContent = error instanceof TypeError || error instanceof SyntaxError
      ? "Couldn’t reach MAX. Check your connection." : error.message;
  } finally {
    byId("save").checked = false;
    for (const field of form.elements) field.disabled = false;
    byId("clear").disabled = false;
  }
});
