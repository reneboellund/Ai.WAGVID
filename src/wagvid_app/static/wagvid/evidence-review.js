(() => {
  const root = document.querySelector("[data-evidence-workspace]");
  if (!root) return;

  document.querySelectorAll("[data-annotation-form]").forEach((form) => {
    const kind = form.querySelector("[name=kind]");
    const updateFields = () => {
      form.querySelectorAll("[data-annotation-kinds]").forEach((group) => {
        group.hidden = !group.dataset.annotationKinds.split(" ").includes(kind.value);
        group.querySelectorAll("input,select").forEach((field) => { field.disabled = group.hidden; });
      });
    };
    kind.addEventListener("change", updateFields);
    updateFields();
  });

  const progress = document.querySelector("[data-media-progress]");
  if (progress) {
    const refresh = async () => {
      try {
        const response = await fetch(progress.dataset.mediaProgress, { credentials: "same-origin" });
        if (!response.ok) throw new Error("Status unavailable");
        const job = await response.json();
        if (!["queued", "running"].includes(job.state)) {
          const link = document.createElement("a");
          link.href = window.location.href;
          link.className = "button button-primary";
          link.textContent = job.state === "needs-review" ? "Video klar · Åbn review" : "Vis jobstatus";
          progress.replaceChildren(link);
          return;
        }
        progress.textContent = job.state === "queued" ? "Venter på videoworker" : "Klargør video · " + job.progress_percent + " %";
        window.setTimeout(refresh, 5000);
      } catch {
        progress.textContent = "Status kunne ikke hentes. Genindlæs siden for at prøve igen.";
      }
    };
    window.setTimeout(refresh, 2500);
  }

  const video = root.querySelector("[data-evidence-video]");
  const placeholder = root.querySelector("[data-evidence-placeholder]");
  const loadButton = root.querySelector("[data-load-media]");
  const status = root.querySelector("[data-evidence-status]");
  const timeLabel = root.querySelector("[data-evidence-time]");
  const frameLabel = root.querySelector("[data-evidence-frame]");
  const csrf = root.querySelector("[data-media-grant-form] input[name='csrfmiddlewaretoken']");
  const timelineUrl = root.dataset.timelineUrl || "";
  let loadPromise = null;
  let timelinePromise = null;
  let frames = null;
  let timelineDigest = null;
  let currentFrameIndex = null;

  const formatTime = (seconds) => {
    const safe = Number.isFinite(seconds) ? Math.max(0, seconds) : 0;
    const minutes = Math.floor(safe / 60);
    const remainder = safe - minutes * 60;
    return `${String(minutes).padStart(2, "0")}:${remainder.toFixed(3).padStart(6, "0")}`;
  };

  const setStatus = (text, kind = "neutral") => {
    if (!status) return;
    status.textContent = text;
    status.classList.remove("info", "warning", "danger", "neutral");
    status.classList.add(kind);
  };

  const loadMedia = async () => {
    if (!video || !loadButton || !csrf) throw new Error("Evidence player is unavailable");
    if (video.src) return video;
    if (loadPromise) return loadPromise;
    loadPromise = (async () => {
      setStatus("Autoriserer…", "info");
      loadButton.disabled = true;
      try {
        const response = await fetch(loadButton.dataset.grantUrl, {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-CSRFToken": csrf.value,
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
          },
          body: new URLSearchParams({ disposition: "inline" }),
        });
        if (!response.ok) throw new Error(`Grant failed (${response.status})`);
        const grant = await response.json();
        if (!grant.url) throw new Error("Grant response did not contain a media URL");
        video.src = grant.url;
        video.hidden = false;
        if (placeholder) placeholder.hidden = true;
        video.load();
        setStatus("Source klar", "info");
        return video;
      } catch (error) {
        setStatus("Kunne ikke åbne source", "danger");
        loadButton.disabled = false;
        loadPromise = null;
        throw error;
      }
    })();
    return loadPromise;
  };

  const loadTimeline = async () => {
    if (frames) return frames;
    if (!timelineUrl) throw new Error("Canonical timeline is unavailable");
    if (timelinePromise) return timelinePromise;
    timelinePromise = (async () => {
      const response = await fetch(timelineUrl, { credentials: "same-origin" });
      if (response.status === 404) {
        setStatus("Canonical timeline ikke klar", "warning");
        throw new Error("Canonical timeline is not ready");
      }
      if (!response.ok) {
        setStatus("Canonical timeline kunne ikke valideres", "danger");
        throw new Error(`Timeline failed (${response.status})`);
      }
      const payload = await response.json();
      if (!Array.isArray(payload.frames) || payload.frames.length === 0) {
        throw new Error("Timeline contains no frames");
      }
      if (payload.diagnostics?.non_monotonic_indices?.length) {
        setStatus("Tidsstemplerne er ikke i rækkefølge", "danger");
        throw new Error("Cannot seek a non-monotonic timeline");
      }
      timelineDigest = payload.timeline_digest;
      frames = payload.frames.map((frame) => ({
        ...frame,
        playback_s: frame.playback_s ?? frame.timestamp_s,
      }));
      setStatus(`${frames.length} canonical frames`, "info");
      return frames;
    })().catch((error) => {
      timelinePromise = null;
      throw error;
    });
    return timelinePromise;
  };

  const frameAtOrBefore = (time) => {
    if (!frames?.length) return null;
    let low = 0;
    let high = frames.length - 1;
    let answer = 0;
    while (low <= high) {
      const middle = Math.floor((low + high) / 2);
      if (frames[middle].playback_s <= time + 0.000001) {
        answer = middle;
        low = middle + 1;
      } else {
        high = middle - 1;
      }
    }
    return answer;
  };

  const updateFrameLabel = () => {
    if (!frameLabel || !frames?.length || !video) return;
    const index = frameAtOrBefore(video.currentTime);
    if (index === null) return;
    currentFrameIndex = frames[index].frame_index;
    frameLabel.textContent = `${frames[index].frame_index} / ${frames.length - 1}`;
  };

  document.querySelectorAll("[data-seek-frame]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        const player = await loadMedia();
        await loadTimeline();
        const target = frames[Number(button.dataset.seekFrame)];
        if (!target || timelineDigest !== button.dataset.timelineDigest) {
          setStatus("Markøren tilhører en anden tidslinje", "danger");
          return;
        }
        player.pause();
        player.currentTime = target.playback_s;
        player.focus();
        root.scrollIntoView({ block: "start" });
        updateFrameLabel();
      } catch {
        setStatus("Markøren kunne ikke åbnes", "warning");
      }
    });
  });

  const stepFrame = async (delta) => {
    const player = await loadMedia();
    await loadTimeline();
    const current = frameAtOrBefore(player.currentTime);
    if (current === null) return;
    const targetIndex = Math.min(frames.length - 1, Math.max(0, current + delta));
    const target = frames[targetIndex];
    player.pause();
    player.currentTime = target.playback_s;
    player.focus();
    if (frameLabel) frameLabel.textContent = `${target.frame_index} / ${frames.length - 1}`;
    currentFrameIndex = target.frame_index;
    setStatus(`Frame ${target.frame_index} @ ${formatTime(target.playback_s)}`, "info");
  };

  loadButton?.addEventListener("click", () => {
    loadMedia().catch(() => {});
  });

  document.querySelectorAll("[data-seek-ms]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        const player = await loadMedia();
        const target = Number(button.dataset.seekMs) / 1000;
        if (Number.isFinite(target)) {
          player.currentTime = Math.max(0, target);
          player.focus();
          setStatus(`Evidens @ ${formatTime(target)}`, "info");
        }
      } catch (_) {
        // Status is already surfaced in the evidence workspace.
      }
    });
  });

  root.querySelectorAll("[data-nudge-ms]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        const player = await loadMedia();
        const delta = Number(button.dataset.nudgeMs) / 1000;
        if (Number.isFinite(delta)) player.currentTime = Math.max(0, player.currentTime + delta);
      } catch (_) {
        // Status is already surfaced in the evidence workspace.
      }
    });
  });

  root.querySelector("[data-frame-prev]")?.addEventListener("click", () => {
    stepFrame(-1).catch(() => {});
  });
  root.querySelector("[data-frame-next]")?.addEventListener("click", () => {
    stepFrame(1).catch(() => {});
  });

  root.querySelector("[data-playback-rate]")?.addEventListener("change", (event) => {
    if (video) video.playbackRate = Number(event.target.value) || 1;
  });

  const markFrame = async (selector) => {
    await loadMedia();
    await loadTimeline();
    updateFrameLabel();
    const input = document.querySelector(selector);
    if (input && currentFrameIndex !== null) input.value = currentFrameIndex;
  };
  document.querySelector("[data-mark-start]")?.addEventListener("click", () => markFrame("[data-annotation-start]").catch(() => {}));
  document.querySelector("[data-mark-end]")?.addEventListener("click", () => markFrame("[data-annotation-end]").catch(() => {}));

  document.addEventListener("keydown", (event) => {
    if (event.target.closest("input, textarea, select, button, [contenteditable='true']")) return;
    const key = event.key.toLowerCase();
    if (key === " ") {
      event.preventDefault();
      loadMedia().then((player) => (player.paused ? player.play() : player.pause())).catch(() => {});
    } else if (key === "arrowleft" || key === "arrowright") {
      event.preventDefault();
      stepFrame(key === "arrowleft" ? -1 : 1).catch(() => {});
    } else if (key === "j" || key === "l") {
      event.preventDefault();
      loadMedia().then((player) => { player.currentTime = Math.max(0, player.currentTime + (key === "j" ? -0.1 : 0.1)); }).catch(() => {});
    } else if (key === "[" || key === "]") {
      event.preventDefault();
      markFrame(key === "[" ? "[data-annotation-start]" : "[data-annotation-end]").catch(() => {});
    }
  });

  video?.addEventListener("loadedmetadata", () => {
    loadTimeline().then(updateFrameLabel).catch(() => {});
  });

  video?.addEventListener("error", () => {
    if (!video.getAttribute("src")) return;
    video.removeAttribute("src");
    video.hidden = true;
    if (placeholder) placeholder.hidden = false;
    if (loadButton) loadButton.disabled = false;
    loadPromise = null;
    setStatus("Åbn videoen igen for at forny adgangen", "warning");
  });

  video?.addEventListener("timeupdate", () => {
    if (timeLabel) timeLabel.textContent = formatTime(video.currentTime);
    updateFrameLabel();
  });
})();
