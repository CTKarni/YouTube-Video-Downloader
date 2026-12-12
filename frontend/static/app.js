(() => {
  "use strict";

  const BYTES_PER_MB = 1000 * 1000;
  const MB_PER_GB = 1000;
  const PREFERRED_HEIGHT = 1080;

  const ERROR_MESSAGES = new Map([
    [400, "That does not look like a YouTube video link."],
    [403, "The server refused this request. Open the app at http://127.0.0.1:8000 and try again."],
    [409, "Another download is already running. Wait for it to finish."],
    [422, "The link could not be read. Check it and try again."],
  ]);
  const JOB_ERROR_MESSAGES = new Map(ERROR_MESSAGES);
  JOB_ERROR_MESSAGES.set(422, "The request could not be read. Reload the page and try again.");
  const DEFAULT_ERROR_MESSAGE = "Something went wrong. Check the server console for details.";
  const NETWORK_ERROR_MESSAGE = "Could not reach the app. Is the server still running?";

  const linkForm = document.getElementById("link-form");
  const urlInput = document.getElementById("url-input");
  const fetchButton = document.getElementById("fetch-button");
  const messageEl = document.getElementById("message");
  const previewEl = document.getElementById("preview");
  const thumbnailEl = document.getElementById("thumbnail");
  const videoTitleEl = document.getElementById("video-title");
  const videoDurationEl = document.getElementById("video-duration");
  const qualityListEl = document.getElementById("quality-list");
  const startButton = document.getElementById("start-button");
  const progressEl = document.getElementById("progress");
  const progressLabelEl = document.getElementById("progress-label");
  const progressBarEl = document.getElementById("progress-bar");
  const saveLinkEl = document.getElementById("save-link");
  const resetButton = document.getElementById("reset-button");

  let fetchedUrl = "";
  let activeEventSource = null;

  // Show a status or error message in the banner.
  function showMessage(text, kindClass) {
    messageEl.textContent = text;
    messageEl.className = "message " + kindClass;
    messageEl.hidden = false;
  }

  // Hide and clear the status banner.
  function hideMessage() {
    messageEl.hidden = true;
    messageEl.textContent = "";
    messageEl.className = "message";
  }

  // Format seconds as m:ss, or h:mm:ss for 1 hour or longer.
  function formatDuration(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) {
      return "";
    }
    const total = Math.floor(seconds);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    const secText = String(secs).padStart(2, "0");
    if (hours > 0) {
      return `${hours}:${String(minutes).padStart(2, "0")}:${secText}`;
    }
    return `${minutes}:${secText}`;
  }

  // Format byte sizes using decimal units (1 GB = 1000 MB).
  function formatSize(bytes) {
    const mb = bytes / BYTES_PER_MB;
    if (mb < MB_PER_GB) {
      return `${Math.round(mb)} MB`;
    }
    return `${(mb / MB_PER_GB).toFixed(1)} GB`;
  }

  // Pick 1080p if available, otherwise the highest available height.
  function pickDefaultHeight(qualities) {
    let highest = null;
    for (const quality of qualities) {
      if (quality.height === PREFERRED_HEIGHT) {
        return PREFERRED_HEIGHT;
      }
      if (highest === null || quality.height > highest) {
        highest = quality.height;
      }
    }
    return highest;
  }

  // Build one radio quality chip element without HTML strings.
  function buildQualityChip(quality, isSelected) {
    const label = document.createElement("label");
    label.className = "chip";

    const input = document.createElement("input");
    input.className = "chip-input";
    input.type = "radio";
    input.name = "quality";
    input.value = String(quality.height);
    input.checked = isSelected;

    const body = document.createElement("span");
    body.className = "chip-body";

    const labelSpan = document.createElement("span");
    labelSpan.className = "chip-label";
    labelSpan.textContent = String(quality.label);
    body.appendChild(labelSpan);

    if (
      typeof quality.estimated_size_bytes === "number" &&
      Number.isFinite(quality.estimated_size_bytes) &&
      quality.estimated_size_bytes >= 0
    ) {
      const sizeSpan = document.createElement("span");
      sizeSpan.className = "chip-size";
      sizeSpan.textContent = formatSize(quality.estimated_size_bytes);
      body.appendChild(sizeSpan);
    }

    label.appendChild(input);
    label.appendChild(body);
    return label;
  }

  // Populate and reveal the video preview section from API metadata.
  function renderPreview(data) {
    videoTitleEl.textContent = typeof data.title === "string" ? data.title : "";
    videoDurationEl.textContent = formatDuration(data.duration_seconds);

    if (typeof data.thumbnail_url === "string" && data.thumbnail_url.startsWith("https://")) {
      thumbnailEl.src = data.thumbnail_url;
    } else {
      thumbnailEl.removeAttribute("src");
    }

    const qualities = Array.isArray(data.qualities) ? data.qualities : [];
    const defaultHeight = pickDefaultHeight(qualities);
    const fragment = document.createDocumentFragment();
    for (const quality of qualities) {
      fragment.appendChild(buildQualityChip(quality, quality.height === defaultHeight));
    }
    qualityListEl.replaceChildren(fragment);

    hideMessage();
    startButton.disabled = false;
    previewEl.hidden = false;
  }

  // Enable or disable every quality radio button.
  function setQualityRadiosDisabled(disabled) {
    for (const radio of qualityListEl.querySelectorAll('input[name="quality"]')) {
      radio.disabled = disabled;
    }
  }

  // Close the active EventSource connection if one is open.
  function closeEventSource() {
    if (activeEventSource) {
      activeEventSource.close();
      activeEventSource = null;
    }
  }

  // Set the progress bar width and accessible progress value.
  function setProgressBar(percent) {
    progressBarEl.style.width = `${percent}%`;
    progressBarEl.setAttribute("aria-valuenow", String(percent));
  }

  // Show the waiting pulse state on the progress card.
  function setProgressWaiting() {
    progressLabelEl.textContent = "Preparing the download...";
    setProgressBar(0);
    progressEl.classList.add("is-waiting");
  }

  // Show the failed state on the progress card and reveal reset.
  function setProgressFailed(label) {
    closeEventSource();
    progressLabelEl.textContent = label;
    progressEl.classList.remove("is-waiting");
    progressEl.classList.add("is-failed");
    resetButton.hidden = false;
  }

  // Apply one parsed server-sent progress event to the UI.
  function handleProgressEvent(jobId, payload) {
    const status = payload.status;
    if (status === "queued") {
      setProgressWaiting();
      return;
    }

    if (status === "downloading") {
      if (
        typeof payload.percent !== "number" ||
        !Number.isFinite(payload.percent) ||
        payload.percent === 0
      ) {
        setProgressWaiting();
        return;
      }
      const percent = Math.round(Math.max(0, Math.min(100, payload.percent)));
      progressLabelEl.textContent = `Downloading... ${percent}%`;
      setProgressBar(percent);
      progressEl.classList.remove("is-waiting");
      return;
    }

    if (status === "merging") {
      progressLabelEl.textContent = "Merging video and audio...";
      setProgressBar(100);
      progressEl.classList.remove("is-waiting");
      return;
    }

    if (status === "finished") {
      closeEventSource();
      progressLabelEl.textContent = "Finished";
      setProgressBar(100);
      progressEl.classList.remove("is-waiting");
      saveLinkEl.href = `/api/jobs/${encodeURIComponent(jobId)}/file`;
      saveLinkEl.hidden = false;
      resetButton.hidden = false;
      return;
    }

    if (status === "failed") {
      setProgressFailed("The download failed. Check the server console for details.");
    }
  }

  // Lock inputs, show progress, and stream job events until completion.
  function startJobStream(jobId) {
    hideMessage();
    progressEl.classList.remove("is-failed");
    saveLinkEl.hidden = true;
    saveLinkEl.setAttribute("href", "#");
    resetButton.hidden = true;
    setProgressWaiting();
    progressEl.hidden = false;

    startButton.disabled = true;
    fetchButton.disabled = true;
    urlInput.disabled = true;
    setQualityRadiosDisabled(true);

    closeEventSource();
    const source = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/events`);
    activeEventSource = source;

    source.addEventListener("message", (event) => {
      if (source !== activeEventSource) {
        return;
      }
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch {
        return;
      }
      if (!payload || typeof payload !== "object") {
        return;
      }
      handleProgressEvent(jobId, payload);
    });

    source.addEventListener("error", () => {
      if (source !== activeEventSource) {
        return;
      }
      setProgressFailed("Lost connection to the app. Check the server console.");
    });
  }

  // Send a JSON POST request and show a user-friendly error if it fails.
  async function postJson(endpoint, body, errorMessages, expectedStatus = null) {
    let response;
    try {
      response = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch {
      showMessage(NETWORK_ERROR_MESSAGE, "is-error");
      return null;
    }

    const isSuccess = expectedStatus === null ? response.ok : response.status === expectedStatus;
    if (!isSuccess) {
      const message = errorMessages.get(response.status) || DEFAULT_ERROR_MESSAGE;
      showMessage(message, "is-error");
      return null;
    }

    let data;
    try {
      data = await response.json();
    } catch {
      showMessage(DEFAULT_ERROR_MESSAGE, "is-error");
      return null;
    }

    if (!data || typeof data !== "object") {
      showMessage(DEFAULT_ERROR_MESSAGE, "is-error");
      return null;
    }

    return data;
  }

  // Look up video metadata when the link form is submitted.
  async function handleLinkSubmit(event) {
    event.preventDefault();
    if (fetchButton.disabled) {
      return;
    }

    const url = urlInput.value.trim();
    if (!url) {
      showMessage("Paste a YouTube link first.", "is-error");
      urlInput.focus();
      return;
    }

    showMessage("Looking up the video...", "is-info");
    fetchButton.disabled = true;
    startButton.disabled = true;
    previewEl.hidden = true;
    fetchedUrl = "";

    try {
      const data = await postJson("/api/info", { url }, ERROR_MESSAGES);
      if (!data) {
        return;
      }

      fetchedUrl = url;
      renderPreview(data);
    } finally {
      fetchButton.disabled = false;
    }
  }

  // Start a download job for the selected quality and stream its progress.
  async function handleStartClick() {
    if (startButton.disabled) {
      return;
    }

    const selected = qualityListEl.querySelector('input[name="quality"]:checked');
    const height = selected && selected.value ? Number(selected.value) : NaN;
    if (!Number.isInteger(height) || height <= 0) {
      showMessage("Choose a quality first.", "is-error");
      return;
    }

    if (!fetchedUrl) {
      showMessage("Paste a YouTube link first.", "is-error");
      return;
    }

    hideMessage();
    startButton.disabled = true;

    const data = await postJson(
      "/api/jobs",
      { url: fetchedUrl, height },
      JOB_ERROR_MESSAGES,
      202
    );
    if (!data || typeof data.job_id !== "string" || !data.job_id) {
      if (data) {
        showMessage(DEFAULT_ERROR_MESSAGE, "is-error");
      }
      startButton.disabled = false;
      return;
    }

    startJobStream(data.job_id);
  }

  // Reset the UI back to its initial state for another download.
  function handleResetClick() {
    closeEventSource();
    progressEl.hidden = true;
    progressEl.classList.remove("is-failed", "is-waiting");
    progressLabelEl.textContent = "";
    setProgressBar(0);
    saveLinkEl.hidden = true;
    saveLinkEl.setAttribute("href", "#");
    resetButton.hidden = true;
    previewEl.hidden = true;
    hideMessage();
    urlInput.value = "";
    fetchedUrl = "";
    fetchButton.disabled = false;
    urlInput.disabled = false;
    startButton.disabled = false;
    setQualityRadiosDisabled(false);
    urlInput.focus();
  }

  if (linkForm) {
    linkForm.addEventListener("submit", handleLinkSubmit);
  }
  if (startButton) {
    startButton.addEventListener("click", handleStartClick);
  }
  if (resetButton) {
    resetButton.addEventListener("click", handleResetClick);
  }
})();
