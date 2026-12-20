/* Resonance Lab web interface — talks only to the local server on 127.0.0.1 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));

  const fmtSize = (n) => {
    if (!Number.isFinite(n) || n < 0) return "";
    const units = ["B", "KB", "MB", "GB"];
    let i = 0;
    let v = n;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
    return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
  };

  const fmtTime = (s) => {
    const total = Math.max(0, Math.round(s || 0));
    return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
  };

  const state = {
    file: null,
    theme: "dark",
    jobId: null,
    lastJob: null,
    currentJob: null,
    pollTimer: null,
    sessionToken: null,
  };

  async function getJSON(url) {
    const res = await fetch(url, { cache: "no-store" });
    if (!res.ok) {
      let msg = `Request failed (${res.status})`;
      try { msg = (await res.json()).error || msg; } catch (e) { /* ignore */ }
      throw new Error(msg);
    }
    return res.json();
  }

  // ------------------------------ panels ------------------------------ //

  const PANELS = ["panel-start", "panel-progress", "panel-finished", "panel-result", "panel-error"];
  function show(id) {
    for (const p of PANELS) $(p).hidden = p !== id;
    window.scrollTo(0, 0);
  }

  // ------------------------------- theme ------------------------------ //

  function paintTheme(theme) {
    state.theme = theme;
    document.documentElement.dataset.theme = theme;
    for (const name of ["dark", "light"]) {
      const btn = $(`btn-${name}`);
      btn.classList.toggle("active", name === theme);
      btn.setAttribute("aria-pressed", String(name === theme));
    }
    try { localStorage.setItem("resonance-lab.theme", theme); } catch (e) { /* ignore */ }
  }

  async function setTheme(theme, persist) {
    paintTheme(theme);
    if (!persist) return;
    try {
      await fetch("/api/theme", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Resonance-Lab": "1" },
        body: JSON.stringify({ theme }),
      });
    } catch (e) { /* server offline — theme still applies to the page */ }
    // Re-render the report currently on screen so its PNG matches the new theme.
    if (state.currentJob && !$("panel-result").hidden) {
      try {
        const job = await getJSON(`/api/job/${state.currentJob}`);
        if (job.state === "done" && job.result) showResult(job);
      } catch (e) { /* ignore */ }
    }
  }

  // --------------------------- file selection ------------------------- //

  function setFile(file) {
    if (!file) return;
    state.file = file;
    $("file-name").textContent = file.name;
    $("file-size").textContent = `${fmtSize(file.size)} · ready to process`;
    $("dz-empty").hidden = true;
    $("dz-file").hidden = false;
    $("btn-process").disabled = false;
  }

  function resetSelection() {
    state.file = null;
    $("file-input").value = "";
    $("dz-empty").hidden = false;
    $("dz-file").hidden = true;
    $("btn-process").disabled = true;
  }

  function backToStart() {
    clearTimeout(state.pollTimer);
    state.jobId = null;
    state.currentJob = null;
    resetSelection();
    show("panel-start");
    loadRecent();
  }

  // ------------------------------- flow ------------------------------- //

  function beginUpload() {
    const file = state.file;
    if (!file) return;
    state.jobId = null;
    state.currentJob = null;
    show("panel-progress");
    $("progress-stage").textContent = "Uploading…";
    $("progress-sub").textContent = `${file.name} · ${fmtSize(file.size)}`;
    $("progressbar").hidden = false;
    $("progress-fill").style.width = "4%";

    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/process?name=${encodeURIComponent(file.name)}&theme=${state.theme}`);
    xhr.setRequestHeader("X-Resonance-Lab", "1");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");

    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) {
        const pct = Math.max(4, Math.round((e.loaded / e.total) * 100));
        $("progress-fill").style.width = `${pct}%`;
        $("progress-stage").textContent = `Uploading… ${pct}%`;
      }
    };
    xhr.onerror = () => showError("Could not reach the local Resonance Lab server. Is it still running?");
    xhr.onload = () => {
      $("progressbar").hidden = true;
      if (xhr.status !== 200) {
        let msg = `Upload failed (${xhr.status}).`;
        try { msg = JSON.parse(xhr.responseText).error || msg; } catch (e) { /* ignore */ }
        showError(msg);
        return;
      }
      let id;
      try { id = JSON.parse(xhr.responseText).id; } catch (e) { showError("Unexpected server response."); return; }
      state.jobId = id;
      state.currentJob = id;
      $("progress-stage").textContent = "Reading file…";
      pollJob(id);
    };
    xhr.send(file);
  }

  function pollJob(id) {
    clearTimeout(state.pollTimer);
    const tick = async () => {
      if (state.jobId !== id) return;
      let job;
      try { job = await getJSON(`/api/job/${id}`); }
      catch (e) { state.pollTimer = setTimeout(tick, 800); return; }
      if (state.jobId !== id) return;
      if (job.state === "working") {
        $("progress-stage").textContent = job.stage || "Working…";
        state.pollTimer = setTimeout(tick, 280);
      } else if (job.state === "done") {
        state.lastJob = job;
        showFinished(job);
        loadRecent();
      } else {
        showError(job.error || "Something went wrong while processing that file.");
        loadRecent();
      }
    };
    tick();
  }

  function showFinished(job) {
    const r = job.result;
    $("finished-summary").innerHTML =
      `<b>${esc(job.filename)}</b> &nbsp;·&nbsp; median <b>${Math.round(r.median_hz)} Hz</b> &nbsp;·&nbsp; ` +
      `<span class="zone zone-${r.zone_index}">${esc(r.voice_range)} range</span>`;
    show("panel-finished");
    try { $("btn-view").focus({ preventScroll: true }); } catch (e) { /* ignore */ }
  }

  function showResult(job) {
    const r = job.result;
    if (!r) { showError("This result is no longer available."); return; }
    state.currentJob = job.id;
    state.lastJob = job;

    $("result-title").textContent = job.filename;
    $("result-meta").textContent = [
      `median ${Math.round(r.median_hz)} Hz`,
      `${r.voice_range} range`,
      `${fmtTime(r.voiced_seconds)} voiced of ${fmtTime(r.duration_s)}`,
    ].join("  ·  ");

    const saved = [];
    if (r.png_path) saved.push(`PNG (temporary) → ${r.png_path}`);
    if (r.mp3_path) saved.push(`${r.converted_to_mp3 ? "MP3 converted (temporary) →" : "MP3 (temporary) →"} ${r.mp3_path}`);
    $("result-saved").textContent = saved.join("   ·   ");

    const v = `?v=${job.rev}`;
    const png = r.png_url ? r.png_url + v : "";
    $("report-img").src = png;
    $("img-link").href = png;
    $("link-open").href = png;
    $("link-png").href = png;
    $("link-png").download = r.png_name || "report.png";
    if (r.mp3_url) {
      $("link-mp3").hidden = false;
      $("link-mp3").href = r.mp3_url + v;
      $("link-mp3").download = r.mp3_name || "audio.mp3";
    } else {
      $("link-mp3").hidden = true;
    }
    show("panel-result");
  }

  function showError(message) {
    $("error-msg").textContent = message;
    clearTimeout(state.pollTimer);
    show("panel-error");
  }

  // --------------------------- recent results ------------------------- //

  async function loadRecent() {
    try {
      const data = await getJSON("/api/jobs");
      const jobs = (data.jobs || []).filter((j) => j.state === "done" || j.state === "error").slice(0, 8);
      const wrap = $("recent-wrap");
      if (!jobs.length) { wrap.hidden = true; return; }
      const ul = $("recent-list");
      ul.innerHTML = "";
      for (const j of jobs) {
        const li = document.createElement("li");
        const info = document.createElement("div");
        info.className = "recent-info";
        if (j.state === "done" && j.result) {
          info.innerHTML = `<span class="recent-name">${esc(j.filename)}</span>` +
            `<span class="muted"> · ${Math.round(j.result.median_hz)} Hz · </span>` +
            `<span class="zone zone-${j.result.zone_index}">${esc(j.result.voice_range)}</span>`;
        } else {
          info.innerHTML = `<span class="recent-name">${esc(j.filename)}</span><span class="muted"> · failed</span>`;
        }
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "ghost small";
        btn.textContent = j.state === "done" ? "View" : "Details";
        btn.addEventListener("click", async () => {
          try {
            const job = await getJSON(`/api/job/${j.id}`);
            if (job.state === "done") showResult(job);
            else if (job.state === "error") showError(job.error || "Processing failed.");
          } catch (e) { showError(e.message || "Could not load that result."); }
        });
        li.append(info, btn);
        ul.append(li);
      }
      wrap.hidden = false;
    } catch (e) { /* recent list is optional */ }
  }

  // ------------------------------ wiring ------------------------------ //

  window.addEventListener("DOMContentLoaded", async () => {
    let initial = "dark";
    try { initial = localStorage.getItem("resonance-lab.theme") || "dark"; } catch (e) { /* ignore */ }
    try {
      const s = await getJSON("/api/settings");
      if (s.theme === "dark" || s.theme === "light") initial = s.theme;
      if (s.session_token) state.sessionToken = s.session_token;
    } catch (e) { /* ignore */ }
    paintTheme(initial);
    loadRecent();

    // When this tab/window is closed, tell the local server so it can shut
    // itself down and wipe the temporary outputs. A reload fires /api/bye too,
    // but the fresh page load cancels it within the grace period.
    window.addEventListener("pagehide", () => {
      if (!state.sessionToken || !navigator.sendBeacon) return;
      try {
        const blob = new Blob([JSON.stringify({ token: state.sessionToken })], { type: "application/json" });
        navigator.sendBeacon("/api/bye", blob);
      } catch (e) { /* ignore */ }
    });

    $("btn-dark").addEventListener("click", () => setTheme("dark", true));
    $("btn-light").addEventListener("click", () => setTheme("light", true));

    const dropzone = $("dropzone");
    const input = $("file-input");
    dropzone.addEventListener("click", (e) => { if (e.target.closest("button")) return; input.click(); });
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); }
    });
    $("btn-change").addEventListener("click", (e) => { e.stopPropagation(); input.click(); });
    input.addEventListener("change", () => { if (input.files && input.files[0]) setFile(input.files[0]); });

    // Drag & drop anywhere on the page (start screen only)
    let dragDepth = 0;
    window.addEventListener("dragenter", (e) => {
      e.preventDefault();
      dragDepth += 1;
      if (!$("panel-start").hidden) dropzone.classList.add("dragging");
    });
    window.addEventListener("dragover", (e) => { e.preventDefault(); });
    window.addEventListener("dragleave", (e) => {
      e.preventDefault();
      dragDepth = Math.max(0, dragDepth - 1);
      if (!dragDepth) dropzone.classList.remove("dragging");
    });
    window.addEventListener("drop", (e) => {
      e.preventDefault();
      dragDepth = 0;
      dropzone.classList.remove("dragging");
      const files = e.dataTransfer && e.dataTransfer.files;
      if (files && files.length && !$("panel-start").hidden) setFile(files[0]);
    });

    $("btn-process").addEventListener("click", beginUpload);
    $("btn-view").addEventListener("click", () => { if (state.lastJob) showResult(state.lastJob); });
    $("btn-again1").addEventListener("click", backToStart);
    $("btn-again2").addEventListener("click", backToStart);
    $("btn-again3").addEventListener("click", backToStart);
  });
})();
