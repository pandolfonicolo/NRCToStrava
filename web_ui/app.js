"use strict";

const byId = (id) => document.getElementById(id);
const session = document.querySelector('meta[name="nrc-session"]').content;
const filesForm = byId("files-form");
const fileInput = byId("files");
const dropZone = byId("drop-zone");
const nikeForm = byId("nike-form");
const nikeSubmit = nikeForm.querySelector('button[type="submit"]');
const stravaForm = byId("strava-form");
const guide = byId("import-guide");
const feedbackIds = { convert: "archive", nike: "nike", strava: "strava" };
const trackResults = byId("track-results");
const exportHeading = byId("export-heading");
const runFile = byId("run-file");
const useToken = byId("use-token");
const uploadResult = byId("strava-result");
let sending = false;
let state = {};
let feedbackArea = "archive";
let focusResults = false;
let filesKey;
let warningsKey;
let pollTimer;
let pollFailures = 0;
let selectedFiles = [];
let dragDepth = 0;
let guideTrigger;

async function request(path, options = {}) {
  const response = await fetch("/api/" + path, {
    ...options,
    redirect: "error",
    headers: { "X-NRC-Session": session, ...options.headers },
  });
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    throw new Error(detail.error || "The local request failed.");
  }
  return response;
}

async function post(path, data) {
  const options = { method: "POST" };
  if (data) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(data);
  }
  await request(path, options);
}

function setStatus(message, announceOnly = false, area = feedbackArea) {
  const statusText = byId(`${area}-status`);
  statusText.classList.toggle("sr-only", announceOnly);
  if (statusText.textContent !== message) statusText.textContent = message;
}

function setError(message, area = feedbackArea) {
  const errorText = byId(`${area}-error`);
  if (errorText.textContent === message) return;
  errorText.hidden = !message;
  errorText.textContent = message;
}

function renderControls() {
  const busy = sending || !!state.busy;
  const prepared = !!state.result?.converted;
  nikeSubmit.disabled = busy;
  byId("prepare-runs").disabled = busy || selectedFiles.length === 0;
  byId("choose-files").disabled = busy;
  byId("clear-files").disabled = busy;
  byId("download-all").disabled = busy || !prepared;
  byId("download-one").disabled = busy || !prepared;
  byId("strava-submit").disabled = busy || !prepared;
  useToken.disabled = busy;
}

function render() {
  const result = state.result;
  if (!sending) {
    const converted = result && !state.busy && !state.error && state.operation !== "strava";
    if (converted) {
      setStatus(`Runs prepared. ${result.converted} ready, ${result.skipped} skipped.`, true);
    } else {
      setStatus(state.error ? "" : state.message || "");
    }
    setError(state.error || "");
  }
  trackResults.hidden = !result;
  byId("previous-results").hidden = !(result && state.error && state.operation !== "strava");
  byId("ready").textContent = result?.converted ?? "0";
  byId("skipped").textContent = result?.skipped ?? "0";
  byId("single-details").hidden = !result?.converted;
  const warnings = result?.warnings || [];
  byId("skip-details").hidden = !warnings.length;
  const nextWarnings = JSON.stringify(warnings);
  if (warningsKey !== nextWarnings) {
    byId("skip-reasons").replaceChildren(...warnings.map((item) => {
      const line = document.createElement("li");
      line.textContent = item;
      return line;
    }));
    warningsKey = nextWarnings;
  }
  const nextKey = JSON.stringify(result?.filenames || []);
  if (filesKey !== nextKey) {
    runFile.replaceChildren(
      ...(result?.filenames || []).map((name) => new Option(name, name))
    );
    filesKey = nextKey;
  }
  const upload = state.upload;
  uploadResult.hidden = !upload;
  uploadResult.textContent = upload
    ? `${upload.uploaded} uploaded · ${upload.duplicates + upload.skipped} already on Strava · ${upload.failed} failed · ${upload.remaining} remaining`
    : "";
  useToken.hidden = !state.hasUpdatedToken;
  renderControls();
  if (focusResults && !sending && !state.busy) {
    focusResults = false;
    if (result && !state.error) exportHeading.focus();
  }
}

async function poll() {
  state = await (await request("state")).json();
  if (!sending) feedbackArea = feedbackIds[state.operation] || feedbackArea;
  render();
}

async function watch() {
  try {
    await poll();
    pollFailures = 0;
    if (state.busy) pollTimer = setTimeout(watch, 900);
  } catch (error) {
    pollFailures += 1;
    setError(pollFailures < 4
      ? "The local connection was interrupted. Reconnecting…"
      : "The local connection is still unavailable. Check that NRCToStrava is running.");
    pollTimer = setTimeout(watch, Math.min(pollFailures * 1500, 9000));
  }
}

async function run(operation, action) {
  if (sending || state.busy) return;
  clearTimeout(pollTimer);
  setStatus("");
  setError("");
  feedbackArea = feedbackIds[operation];
  setError("");
  sending = true;
  renderControls();
  try {
    await action();
    focusResults = operation !== "strava";
    state.busy = true;
    sending = false;
    await watch();
  } catch (error) {
    sending = false;
    renderControls();
    setStatus("");
    setError(error.message);
  }
}

function showSelection(files) {
  selectedFiles = files;
  byId("file-selection").hidden = !files.length;
  byId("file-count").textContent = `${files.length} ${files.length === 1 ? "file" : "files"} selected`;
  const names = files.slice(0, 3).map((file) => file.name);
  if (files.length > names.length) names.push(`+${files.length - names.length} more`);
  byId("file-list").replaceChildren(...names.map((name) => {
    const row = document.createElement("li");
    row.textContent = name;
    return row;
  }));
  renderControls();
}

function selectFiles(files) {
  if (sending || state.busy || !files.length) return;
  const accepted = files.filter((file) =>
    /\.(zip|json|tcx)$/i.test(file.name) && file.name.length <= 180 && file.size > 0);
  const size = accepted.reduce((total, file) => total + file.size, 0);
  if (accepted.length > 2000 || size > 168 * 1024 * 1024) {
    setError("Choose up to 2,000 files or 168 MiB per import.", "archive");
    return;
  }
  if (!accepted.length) {
    setError("Choose a non-empty ZIP, JSON or TCX file.", "archive");
    return;
  }
  showSelection(accepted);
  setStatus(byId("file-count").textContent + ".", true, "archive");
  setError(accepted.length < files.length ? "Some files were empty or had an unsupported name or type." : "", "archive");
}

byId("choose-files").addEventListener("click", () => fileInput.click());
byId("clear-files").addEventListener("click", () => {
  showSelection([]);
  setStatus("Selection cleared.", true, "archive");
  setError("", "archive");
  byId("choose-files").focus();
});
fileInput.addEventListener("change", () => {
  selectFiles(Array.from(fileInput.files));
  fileInput.value = "";
});

function isFileDrag(event) {
  return Array.from(event.dataTransfer?.types || []).includes("Files");
}

dropZone.addEventListener("dragenter", (event) => {
  if (!isFileDrag(event) || sending || state.busy) return;
  dragDepth += 1;
  dropZone.setAttribute("data-dragging", "");
});
dropZone.addEventListener("dragleave", () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) dropZone.removeAttribute("data-dragging");
});
document.addEventListener("dragover", (event) => {
  if (!isFileDrag(event)) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = dropZone.contains(event.target) && !sending && !state.busy ? "copy" : "none";
});
document.addEventListener("drop", (event) => {
  if (!isFileDrag(event)) return;
  event.preventDefault();
  dragDepth = 0;
  dropZone.removeAttribute("data-dragging");
  if (dropZone.contains(event.target)) selectFiles(Array.from(event.dataTransfer.files));
});

document.querySelectorAll("[data-open-guide]").forEach((button) => {
  button.addEventListener("click", () => {
    guideTrigger = button;
    guide.showModal();
    const section = button.dataset.openGuide;
    if (section === "token" || section === "archive") byId(`${section}-guide`).focus();
  });
});
guide.addEventListener("close", () => {
  if (!guide.open) {
    guideTrigger?.focus();
    guideTrigger = undefined;
  }
});

filesForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!selectedFiles.length) return;
  run("convert", async () => {
    setStatus("Preparing your selected files…");
    await post("prepare");
    for (const file of selectedFiles) {
      await request("files", {
        method: "POST",
        headers: { "X-NRC-Filename": encodeURIComponent(file.name) },
        body: file,
      });
    }
    await post("convert");
  });
});

nikeForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const token = byId("nike-token");
  run("nike", async () => {
    setStatus("Connecting to Nike…");
    await post("nike", { token: token.value });
    token.value = "";
  });
});

stravaForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const secret = byId("client-secret");
  const token = byId("refresh-token");
  run("strava", async () => {
    setStatus("Connecting to Strava…");
    await post("strava", {
      client_id: byId("client-id").value,
      client_secret: secret.value,
      refresh_token: token.value,
    });
    secret.value = "";
    token.value = "";
  });
});

useToken.addEventListener("click", async () => {
  try {
    const { token } = await (await request("updated-token")).json();
    if (!token) throw new Error("There is no updated token for this session.");
    const field = byId("refresh-token");
    field.value = token;
    field.focus();
    field.select();
    setStatus("The updated Strava refresh token is in the field. Save it if you need it after closing the tool.", false, "strava");
  } catch (error) {
    setError(error.message, "strava");
  }
});

async function download(name) {
  setError("", "export");
  try {
    const response = await request("download/" + encodeURIComponent(name));
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    setError(error.message, "export");
  }
}

byId("download-all").addEventListener("click", () => download("Nike-runs.zip"));
byId("download-one").addEventListener("click", () => {
  if (runFile.value) download(runFile.value);
});
watch();
