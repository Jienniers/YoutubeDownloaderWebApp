const videoDownloadButton = document.getElementById("video_download_btn");
const queuePanel = document.getElementById("download-queue");
const queueItems = document.getElementById("queue-items");
const queueCount = document.getElementById("queue-count");
const progressPanel = document.getElementById("download-progress");
const progressFill = document.getElementById("progress-fill");
const progressValue = document.getElementById("progress-value");
const progressLabel = document.getElementById("progress-label");
const progressNote = document.getElementById("progress-note");
let queue = [];
let processing = false;
let currentUrl = document.getElementById("main-form")?.dataset.currentUrl || "";
let activeJobId = null;
const bulkRuns = new Map();
const activeBulkIds = new Set();
const cancelledBulkRunIds = new Set();
const formElement = document.getElementById("main-form");
const bulkEnabled = formElement?.dataset.bulkEnabled === "true";
const phoneUser = navigator.userAgentData?.mobile
  || /iPhone|iPod|Android.*Mobile|Windows Phone|IEMobile|BlackBerry|Opera Mini/i.test(navigator.userAgent)
  || (navigator.maxTouchPoints > 0 && Math.min(screen.width, screen.height) <= 600);
let pendingBulkItems = null;
let zipAssemblyId = null;

const bulkControls = document.getElementById("bulk-download-controls");
const bulkFileInput = document.getElementById("bulk-file-input");
const bulkDialog = document.getElementById("bulk-mode-dialog");
const bulkAlerts = document.getElementById("bulk-alerts");
const bulkAlertList = document.getElementById("bulk-alert-list");

if (bulkEnabled && !phoneUser) bulkControls?.classList.remove("hidden");

function appendBulkAlert(message) {
  if (!bulkAlerts || !bulkAlertList) return;
  bulkAlerts.classList.remove("hidden");
  const row = document.createElement("li");
  row.textContent = message;
  bulkAlertList.append(row);
}

function isYouTubeVideoLink(value) {
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password) return false;
    const host = url.hostname.toLowerCase();
    const allowedHosts = new Set(["youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"]);
    if (!allowedHosts.has(host)) return false;
    let videoId = "";
    if (host.endsWith("youtu.be")) {
      videoId = url.pathname.split("/").filter(Boolean)[0] || "";
    } else if (url.pathname === "/watch") {
      videoId = url.searchParams.get("v") || "";
    } else {
      const parts = url.pathname.split("/").filter(Boolean);
      if (parts.length === 2 && ["shorts", "live", "embed"].includes(parts[0])) videoId = parts[1];
    }
    return /^[A-Za-z0-9_-]{11}$/.test(videoId);
  } catch {
    return false;
  }
}

function triggerBrowserDownload(blob, filename) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

async function finishBulkIfReady(bulkId, result) {
  const run = bulkRuns.get(bulkId);
  if (!run || result.completed < result.total) return;
  if (run.mode === "zip" && result.succeeded > 0) {
    try {
      setIndeterminateProgress(
        "Preparing ZIP download",
        "The archive is ready. Keeping this tab open while it is sent to your browser.",
      );
      const response = await fetch(`/api/bulk-download/${bulkId}/file`);
      if (!response.ok) throw new Error("Could not retrieve the completed ZIP archive.");
      triggerBrowserDownload(await response.blob(), "youtube-videos.zip");
    } catch (error) {
      appendBulkAlert(error.message);
      fetch(`/api/bulk-download/${bulkId}/cancel`, { method: "POST", keepalive: true }).catch(() => {});
    }
  } else if (run.mode === "zip") {
    appendBulkAlert("No videos in this batch finished successfully, so no ZIP was created.");
  }
  activeBulkIds.delete(bulkId);
  bulkRuns.delete(bulkId);
  if (activeBulkIds.size === 0) {
    setTimeout(() => {
      if (activeBulkIds.size === 0) bulkAlerts?.classList.add("hidden");
    }, 8000);
  }
}

async function reportBulkItem(item, jobId, action) {
  const run = item.bulkId ? bulkRuns.get(item.bulkId) : null;
  const buildingZip = action === "complete" && run?.mode === "zip";
  if (buildingZip) {
    zipAssemblyId = item.bulkId;
    const itemNumber = Math.min((run.completed || 0) + 1, run.total);
    setIndeterminateProgress(
      "Building ZIP archive",
      `Adding video ${itemNumber} of ${run.total}. Keep this tab open while the archive is prepared.`,
    );
  }
  try {
    const response = await fetch(`/api/bulk-download/${item.bulkId}/items/${jobId}/${action}`, {
      method: "POST",
    });
    if (!response.ok) throw new Error("Could not update the bulk download queue.");
    const result = await response.json();
    if (run) run.completed = result.completed;
    if (!cancelledBulkRunIds.has(item.bulkId)) {
      await finishBulkIfReady(item.bulkId, result);
    }
    return result;
  } finally {
    if (buildingZip && zipAssemblyId === item.bulkId) zipAssemblyId = null;
  }
}

async function skipRemovedBulkItems(items) {
  const grouped = new Map();
  items.filter(item => item.bulkId).forEach(item => {
    grouped.set(item.bulkId, (grouped.get(item.bulkId) || 0) + 1);
  });
  for (const [bulkId, count] of grouped) {
    const response = await fetch(`/api/bulk-download/${bulkId}/skip-pending`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ count, requestId: crypto.randomUUID() }),
    });
    if (response.ok) {
      const result = await response.json();
      const run = bulkRuns.get(bulkId);
      if (run) run.completed = result.completed;
      await finishBulkIfReady(bulkId, result);
    }
  }
}

setInterval(() => {
  for (const bulkId of activeBulkIds) {
    fetch(`/api/bulk-download/${bulkId}/heartbeat`, { method: "POST" }).catch(() => {});
  }
}, 15000);

window.addEventListener("pagehide", () => {
  for (const bulkId of activeBulkIds) {
    const endpoint = `/api/bulk-download/${bulkId}/cancel`;
    if (!navigator.sendBeacon(endpoint, new Blob([], { type: "text/plain" }))) {
      fetch(endpoint, { method: "POST", keepalive: true }).catch(() => {});
    }
  }
});

document.getElementById("in-between")?.addEventListener("click", async event => {
  event.preventDefault();
  bulkControls?.classList.add("hidden");
  const input = document.getElementById("url_link");
  const url = input.value.trim();
  if (!url) return;
  const button = event.currentTarget;
  const oldLabel = button.textContent;
  button.disabled = true;
  button.textContent = "Searching…";
  try {
    const response = await fetch("/api/video-info", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Could not find that video.");
    currentUrl = url;
    document.getElementById("main-form").dataset.currentUrl = url;
    document.querySelector("h2").textContent = data.title;
    const image = document.getElementById("video-thumbnail");
    image.src = data.thumbnail;
    image.classList.remove("hidden");
    const select = document.getElementById("resolutions");
    select.replaceChildren(...data.resolutions.map(resolution => {
      const option = document.createElement("option");
      option.value = resolution;
      option.textContent = resolution;
      return option;
    }));
    select.style.visibility = "visible";
    document.getElementById("video_download_btn").style.visibility = "visible";
    document.getElementById("audio_download_btn").style.visibility = "visible";
    document.querySelector("[data-video-length]").textContent = `Video Length: ${data.length}`;
    document.querySelector("[data-video-length]").closest("div").style.visibility = "visible";
  } catch (error) {
    alert(error.message);
  } finally {
    button.disabled = false;
    button.textContent = oldLabel;
  }
});

document.getElementById("bulk-file-button")?.addEventListener("click", () => bulkFileInput?.click());

bulkFileInput?.addEventListener("change", async () => {
  const file = bulkFileInput.files?.[0];
  bulkFileInput.value = "";
  if (!file) return;
  bulkAlertList.replaceChildren();
  bulkAlerts.classList.remove("hidden");
  if (!file.name.toLowerCase().endsWith(".txt")) {
    appendBulkAlert("Only .txt files are accepted. Choose a text file with one YouTube video link per line.");
    return;
  }
  if (file.size > 10 * 1024 * 1024) {
    appendBulkAlert("This text file is larger than the 10 MB limit.");
    return;
  }
  try {
    const text = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
    if (text.includes("\0")) throw new Error("The file contains binary data instead of plain text.");
    const validItems = [];
    text.split(/\r?\n/).forEach((rawLine, index) => {
      const url = rawLine.trim().replace(/^\uFEFF/, "");
      if (!url) return;
      if (!isYouTubeVideoLink(url)) {
        appendBulkAlert(`Line ${index + 1} skipped: “${url}” is not a valid YouTube video link.`);
        return;
      }
      validItems.push({ url, lineNumber: index + 1 });
    });
    if (validItems.length > 1000) {
      appendBulkAlert("A bulk text file can contain at most 1,000 valid video links.");
      return;
    }
    if (validItems.length === 0) {
      appendBulkAlert("No valid YouTube video links were found in this file.");
      return;
    }
    if (bulkAlertList.children.length === 0) appendBulkAlert("All links passed validation.");
    pendingBulkItems = validItems;
    bulkDialog.showModal();
  } catch (error) {
    appendBulkAlert(`Could not read this file as UTF-8 plain text: ${error.message}`);
  }
});

document.getElementById("bulk-mode-cancel")?.addEventListener("click", () => {
  bulkDialog.close();
  pendingBulkItems = null;
});

document.getElementById("bulk-mode-start")?.addEventListener("click", async event => {
  if (!pendingBulkItems?.length) return;
  const button = event.currentTarget;
  button.disabled = true;
  const mode = document.querySelector('input[name="bulk-mode"]:checked')?.value || "individual";
  try {
    const response = await fetch("/api/bulk-download", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ total: pendingBulkItems.length, mode }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Could not start this bulk download.");
    bulkRuns.set(data.bulkId, { mode, total: data.total, completed: 0 });
    activeBulkIds.add(data.bulkId);
    queue.push(...pendingBulkItems.map(item => ({
      ...item, title: item.url, kind: "video", resolution: "best",
      bulkId: data.bulkId, selected: false, active: false,
    })));
    pendingBulkItems = null;
    bulkDialog.close();
    renderQueue();
    if (!processing) runQueue();
  } catch (error) {
    appendBulkAlert(error.message);
  } finally {
    button.disabled = false;
  }
});

document.getElementById("dismiss-bulk-alerts")?.addEventListener("click", () => {
  bulkAlerts.classList.add("hidden");
});

function renderQueue() {
  const waiting = queue.filter(item => !item.active);
  queuePanel.classList.toggle("hidden", waiting.length === 0);
  queueCount.textContent = `${waiting.length} ${waiting.length === 1 ? "item" : "items"}`;
  queueItems.replaceChildren();
  waiting.forEach(item => {
    const row = document.createElement("button");
    row.type = "button";
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", String(Boolean(item.selected)));
    row.className = `w-full rounded-lg border px-3 py-3 text-left transition-colors ${item.selected ? "border-blue-500 bg-blue-50 dark:bg-blue-950/40" : "border-gray-200 dark:border-zinc-700 bg-white dark:bg-zinc-800 hover:border-blue-300"} cursor-pointer`;
    const title = document.createElement("span");
    title.className = "block truncate font-medium text-gray-800 dark:text-zinc-100";
    title.textContent = item.title || item.url;
    const detail = document.createElement("span");
    detail.className = "mt-1 block text-xs text-gray-500 dark:text-zinc-400";
    const format = item.kind === "audio" ? "MP3 audio" : item.bulkId ? "Best available video quality" : item.resolution;
    detail.textContent = `${format} · Waiting in queue`;
    row.append(title, detail);
    row.addEventListener("click", () => { item.selected = !item.selected; renderQueue(); });
    queueItems.append(row);
  });
}

function setProgress(percent, title, kind = "video") {
  progressPanel.classList.remove("hidden");
  progressFill.classList.remove("bulk-indeterminate");
  progressFill.style.width = `${percent}%`;
  progressFill.setAttribute("aria-valuenow", String(percent));
  progressFill.removeAttribute("aria-valuetext");
  progressValue.textContent = `${percent}%`;
  progressLabel.textContent = `${kind === "audio" ? "Preparing audio" : "Preparing video"}${title ? `: ${title}` : "…"}`;
  if (activeJobId) {
    const cancelButton = document.getElementById("cancel-download");
    cancelButton.disabled = false;
    cancelButton.textContent = "Cancel download";
  }
}

function setIndeterminateProgress(label, note) {
  progressPanel.classList.remove("hidden");
  progressFill.classList.add("bulk-indeterminate");
  progressFill.style.width = "38%";
  progressFill.removeAttribute("aria-valuenow");
  progressFill.setAttribute("aria-valuetext", label);
  progressValue.textContent = "Working…";
  progressLabel.textContent = label;
  progressNote.textContent = note;
  const cancelButton = document.getElementById("cancel-download");
  cancelButton.disabled = false;
  cancelButton.textContent = zipAssemblyId ? "Cancel ZIP" : "Cancel download";
}

async function runQueue() {
  if (processing) return;
  processing = true;
  let resumeAfterBulkError = false;
  try {
    while (queue.length) {
      const item = queue[0];
      item.active = true;
      renderQueue();
      setProgress(0, item.title, item.kind);
      progressNote.textContent = `Getting the ${item.kind} ready. Your download will begin when processing is complete.`;
      const endpoint = item.kind === "audio" ? "/api/audio-download" : "/api/video-download";
      const start = await fetch(endpoint, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: item.url, resolution: item.resolution, bulkId: item.bulkId }),
      });
      if (!start.ok) throw new Error(`Could not start ${item.kind} processing.`);
      const { jobId } = await start.json();
      activeJobId = jobId;
      const cancelButton = document.getElementById("cancel-download");
      cancelButton.disabled = false;
      cancelButton.textContent = "Cancel download";
      let status;
      do {
        await new Promise(resolve => setTimeout(resolve, 650));
        const response = await fetch(`${endpoint}/${jobId}`);
        if (!response.ok) throw new Error(`Could not read ${item.kind} processing status.`);
        status = await response.json();
        setProgress(status.progress || 0, status.title || item.title, item.kind);
        if (status.status === "error") throw new Error(status.error || "Video processing failed.");
      } while (!["complete", "cancelled"].includes(status.status));
      if (status.status === "cancelled") {
        if (item.bulkId) {
          appendBulkAlert(`Line ${item.lineNumber} was cancelled; continuing with the next link.`);
          try {
            await reportBulkItem(item, jobId, "skip");
          } catch (error) {
            appendBulkAlert(error.message);
          }
        }
        activeJobId = null;
        const cancelButton = document.getElementById("cancel-download");
        cancelButton.disabled = false;
        cancelButton.textContent = "Cancel download";
        queue.shift();
        renderQueue();
        progressLabel.textContent = `${item.kind === "audio" ? "Audio" : "Video"} download cancelled`;
        progressNote.textContent = "The active download was cancelled. Remaining queue items will continue in order.";
        await new Promise(resolve => setTimeout(resolve, 700));
        continue;
      }
      progressLabel.textContent = `${item.kind === "audio" ? "Audio" : "Video"} ready`;
      const bulkRun = item.bulkId ? bulkRuns.get(item.bulkId) : null;
      if (bulkRun?.mode === "zip") {
        progressNote.textContent = "Adding the finished video to the ZIP archive…";
        await reportBulkItem(item, jobId, "complete");
        if (cancelledBulkRunIds.has(item.bulkId)) {
          queue = queue.filter(queuedItem => queuedItem.bulkId !== item.bulkId);
          cancelledBulkRunIds.delete(item.bulkId);
          activeJobId = null;
          renderQueue();
          progressLabel.textContent = "Bulk ZIP cancelled";
          progressNote.textContent = "The ZIP and its remaining videos were cancelled.";
          const cancelButton = document.getElementById("cancel-download");
          cancelButton.disabled = false;
          cancelButton.textContent = "Cancel download";
          continue;
        }
      } else {
        progressNote.textContent = "Starting your download…";
        const fileResponse = await fetch(`${endpoint}/${jobId}/file`);
        if (!fileResponse.ok) throw new Error(`The processed ${item.kind} could not be downloaded.`);
        const blob = await fileResponse.blob();
        const extension = item.kind === "audio" ? "mp3" : "mp4";
        const filename = status.title ? `${status.title}.${extension}` : `youtube-${item.kind}.${extension}`;
        triggerBrowserDownload(blob, filename);
        if (item.bulkId) await reportBulkItem(item, jobId, "complete");
      }
      queue.shift();
      activeJobId = null;
      document.getElementById("cancel-download").disabled = false;
      document.getElementById("cancel-download").textContent = "Cancel download";
      renderQueue();
      await new Promise(resolve => setTimeout(resolve, 700));
    }
    progressPanel.classList.add("hidden");
  } catch (error) {
    progressLabel.textContent = `Could not process this ${queue[0]?.kind || "video"}`;
    progressNote.textContent = error.message;
    if (queue.length) {
      const failedItem = queue[0];
      if (failedItem.bulkId && cancelledBulkRunIds.has(failedItem.bulkId)) {
        queue = queue.filter(item => item.bulkId !== failedItem.bulkId);
        cancelledBulkRunIds.delete(failedItem.bulkId);
        appendBulkAlert("The ZIP and its remaining videos were cancelled.");
        resumeAfterBulkError = queue.length > 0;
      } else if (failedItem.bulkId) {
        appendBulkAlert(`Line ${failedItem.lineNumber} skipped: ${error.message}`);
        try {
          await reportBulkItem(failedItem, activeJobId || `pending-${failedItem.lineNumber}`, "skip");
        } catch (skipError) {
          appendBulkAlert(skipError.message);
        }
        queue.shift();
        resumeAfterBulkError = queue.length > 0;
      } else {
        failedItem.active = false;
        failedItem.selected = true;
      }
      renderQueue();
    }
  } finally {
    processing = false;
    activeJobId = null;
    const cancelButton = document.getElementById("cancel-download");
    cancelButton.disabled = false;
    cancelButton.textContent = "Cancel download";
    if (resumeAfterBulkError) setTimeout(runQueue, 0);
  }
}

document.getElementById("cancel-download")?.addEventListener("click", async event => {
  if (zipAssemblyId) {
    const bulkId = zipAssemblyId;
    cancelledBulkRunIds.add(bulkId);
    activeBulkIds.delete(bulkId);
    bulkRuns.delete(bulkId);
    const button = event.currentTarget;
    button.disabled = true;
    button.textContent = "Cancelling ZIP…";
    progressNote.textContent = "Cancelling this bulk ZIP and its remaining queued videos…";
    try {
      const response = await fetch(`/api/bulk-download/${bulkId}/cancel`, { method: "POST" });
      if (!response.ok) throw new Error("Could not cancel the bulk ZIP.");
    } catch (error) {
      appendBulkAlert(error.message);
    }
    return;
  }
  if (!activeJobId) return;
  const button = event.currentTarget;
  button.disabled = true;
  button.textContent = "Cancelling…";
  progressNote.textContent = "Stopping the current download…";
  try {
    const endpoint = queue[0]?.kind === "audio" ? "/api/audio-download" : "/api/video-download";
    const response = await fetch(`${endpoint}/${activeJobId}/cancel`, { method: "POST" });
    if (!response.ok && response.status !== 409) throw new Error("Could not cancel this download.");
  } catch (error) {
    progressNote.textContent = error.message;
    button.disabled = false;
    button.textContent = "Cancel download";
  }
});

videoDownloadButton?.addEventListener("click", event => {
  event.preventDefault();
  const url = currentUrl;
  const title = document.querySelector("h2")?.textContent.trim() || url;
  const resolution = document.getElementById("resolutions")?.value;
  if (!url || !resolution) return;
  queue.push({ url, title, resolution, kind: "video", selected: false, active: false });
  renderQueue();
  if (!processing) runQueue();
});

document.getElementById("delete-selected")?.addEventListener("click", () => {
  const removed = queue.filter(item => item.selected && !item.active);
  queue = queue.filter(item => !item.selected || item.active);
  renderQueue();
  skipRemovedBulkItems(removed).catch(error => appendBulkAlert(error.message));
});

document.getElementById("clear-queue")?.addEventListener("click", () => {
  const removed = queue.filter(item => !item.active);
  queue = queue.filter(item => item.active);
  renderQueue();
  skipRemovedBulkItems(removed).catch(error => appendBulkAlert(error.message));
});

document.getElementById("audio_download_btn")?.addEventListener("click", event => {
  event.preventDefault();
  if (!currentUrl) return;
  const title = document.querySelector("h2")?.textContent.trim() || currentUrl;
  queue.push({ url: currentUrl, title, kind: "audio", selected: false, active: false });
  renderQueue();
  if (!processing) runQueue();
});

const themeToggle = document.getElementById("theme-toggle");
const savedTheme = localStorage.getItem("theme");
if (savedTheme === "dark" || (!savedTheme && window.matchMedia("(prefers-color-scheme: dark)").matches)) {
  document.documentElement.classList.add("dark");
}
themeToggle?.addEventListener("click", () => {
  document.documentElement.classList.toggle("dark");
  localStorage.setItem("theme", document.documentElement.classList.contains("dark") ? "dark" : "light");
});
