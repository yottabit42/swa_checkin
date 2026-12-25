/* SWA Auto Check-In — Vanilla ES2022 Dashboard Client (Strict CSP Compliant) */

(() => {
  "use strict";

  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const csrfToken = csrfMeta ? csrfMeta.getAttribute("content") || "" : "";

  const ACTIVE_STATUSES = new Set([
    "SCHEDULED",
    "PREFLIGHT",
    "COUNTDOWN",
    "PREPARING",
    "ARMED",
    "POLLING",
  ]);

  const state = {
    trips: [],
    settings: {
      default_timezone: "America/Chicago",
      default_engine: "browser",
      default_poll_interval_seconds: 0.5,
      default_max_poll_seconds: 30,
      allow_debug_screenshots: false,
    },
    ntp: {
      synced: false,
      offset_seconds: 0,
      server: null,
      last_sync: null,
    },
    pushSubscribed: false,
    swRegistration: null,
    eventSource: null,
    sseReconnectMs: 1000,
    // Map<res_id, { pnr, firstName, lastName, expiresAt, intervalId }>
    revealed: new Map(),
    confirmResolve: null,
  };

  // ==================== Helpers ====================

  function $(id) {
    return document.getElementById(id);
  }

  function showToast(title, body, variant = "info", durationMs = 5000) {
    const container = $("toast-container");
    if (!container) return;

    const toast = document.createElement("div");
    toast.className = `toast toast-${variant}`;

    const titleEl = document.createElement("div");
    titleEl.className = "toast-title";
    titleEl.textContent = title;
    toast.appendChild(titleEl);

    if (body) {
      const bodyEl = document.createElement("div");
      bodyEl.className = "toast-body";
      bodyEl.textContent = body;
      toast.appendChild(bodyEl);
    }

    container.appendChild(toast);
    window.setTimeout(() => {
      toast.remove();
    }, durationMs);
  }

  async function apiFetch(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = new Headers(options.headers || {});
    headers.set("Accept", "application/json");

    if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
      headers.set("X-CSRF-Token", csrfToken);
      if (options.body && typeof options.body === "object" && !(options.body instanceof FormData)) {
        headers.set("Content-Type", "application/json");
      }
    }

    const fetchOpts = {
      ...options,
      method,
      headers,
      credentials: "same-origin",
    };

    if (fetchOpts.body && typeof fetchOpts.body === "object" && !(fetchOpts.body instanceof FormData)) {
      fetchOpts.body = JSON.stringify(fetchOpts.body);
    }

    const res = await fetch(url, fetchOpts);
    if (res.status === 401) {
      window.location.assign("/login");
      throw new Error("Session expired");
    }

    const contentType = res.headers.get("content-type") || "";
    const isJson = contentType.includes("application/json");
    const data = isJson ? await res.json() : await res.text();

    if (!res.ok) {
      const detail =
        (data && typeof data === "object" && (data.detail || data.error || data.message)) ||
        `Request failed (${res.status})`;
      throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    }
    return data;
  }

  function formatCountdown(secondsRemaining) {
    if (!Number.isFinite(secondsRemaining)) return "--:--:--";
    if (secondsRemaining <= 0) return "00:00:00.0";

    const totalTenths = Math.floor(secondsRemaining * 10);
    const tenths = totalTenths % 10;
    const totalSeconds = Math.floor(totalTenths / 10);
    const secs = totalSeconds % 60;
    const totalMinutes = Math.floor(totalSeconds / 60);
    const mins = totalMinutes % 60;
    const totalHours = Math.floor(totalMinutes / 60);

    const pad2 = (n) => String(n).padStart(2, "0");
    if (totalHours >= 24) {
      const days = Math.floor(totalHours / 24);
      const hrs = totalHours % 24;
      return `${days}d ${pad2(hrs)}:${pad2(mins)}:${pad2(secs)}`;
    }
    return `${pad2(totalHours)}:${pad2(mins)}:${pad2(secs)}.${tenths}`;
  }

  function formatBoardingPass(bp) {
    if (!bp) return "";
    if (typeof bp === "string") return bp;
    if (bp.position_str) return String(bp.position_str);
    const group = bp.boarding_group || bp.group || "";
    const pos = bp.boarding_position || bp.position || "";
    if (group && pos) return `${group}${pos}`;
    if (bp.full_position) return bp.full_position;
    if (pos) return String(pos);
    return "";
  }

  function statusClass(status) {
    return `badge-${String(status || "pending").toLowerCase().replace(/[^a-z0-9_]/g, "_")}`;
  }

  function toDatetimeLocalValue(checkinTimeStr) {
    if (!checkinTimeStr) return "";
    // Convert "YYYY-MM-DD HH:MM:SS" -> "YYYY-MM-DDTHH:MM:SS"
    const normalized = String(checkinTimeStr).trim().replace(" ", "T");
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(normalized)) {
      return `${normalized}:00`;
    }
    return normalized.slice(0, 19);
  }

  function fromDatetimeLocalValue(val) {
    if (!val) return "";
    const cleaned = val.trim().replace("T", " ");
    if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(cleaned)) {
      return `${cleaned}:00`;
    }
    return cleaned;
  }

  function defaultFutureDatetimeLocal() {
    const d = new Date(Date.now() + 24 * 3600 * 1000);
    const pad2 = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}T${pad2(d.getHours())}:${pad2(d.getMinutes())}:00`;
  }

  function urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const rawData = window.atob(base64);
    const outputArray = new Uint8Array(rawData.length);
    for (let i = 0; i < rawData.length; i += 1) {
      outputArray[i] = rawData.charCodeAt(i);
    }
    return outputArray;
  }

  // ==================== Dialog Helpers ====================

  function setupDialogCloseControls() {
    document.querySelectorAll("[data-close-dialog]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const dialogId = btn.getAttribute("data-close-dialog");
        const dlg = $(dialogId);
        if (dlg && dlg.open) dlg.close();
      });
    });

    // Progressive-enhancement fallback for closedby="any" where unsupported (e.g. Safari)
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      const outside = (e, dialog) => {
        const r = dialog.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      document.querySelectorAll('dialog[closedby="any"]').forEach((dialog) => {
        let pressedOutside = false;
        dialog.addEventListener("pointerdown", (e) => {
          pressedOutside = outside(e, dialog);
        });
        dialog.addEventListener("pointerup", (e) => {
          if (pressedOutside && outside(e, dialog)) dialog.close();
        });
      });
    }

    const confirmDialog = $("confirm-dialog");
    if (confirmDialog) {
      confirmDialog.addEventListener("close", () => {
        const confirmed = confirmDialog.returnValue === "confirm";
        confirmDialog.returnValue = "";
        if (state.confirmResolve) {
          const resolve = state.confirmResolve;
          state.confirmResolve = null;
          resolve(confirmed);
        }
      });
    }
  }

  function askConfirm(title, message, confirmLabel = "Confirm") {
    const dialog = $("confirm-dialog");
    $("confirm-dialog-title").textContent = title;
    $("confirm-dialog-message").textContent = message;
    $("btn-confirm-ok").textContent = confirmLabel;
    dialog.returnValue = "";
    dialog.showModal();
    return new Promise((resolve) => {
      state.confirmResolve = resolve;
    });
  }

  // ==================== Reveal PNR (15s Auto-Hide) ====================

  function hideRevealedPnr(resId) {
    const entry = state.revealed.get(resId);
    if (!entry) return;
    if (entry.intervalId) window.clearInterval(entry.intervalId);
    state.revealed.delete(resId);
    updateReservationRevealDom(resId);
  }

  function hideAllRevealedPnrs() {
    for (const resId of Array.from(state.revealed.keys())) {
      hideRevealedPnr(resId);
    }
  }

  function updateReservationRevealDom(resId) {
    const pnrEl = document.querySelector(`[data-pnr-display="${CSS.escape(resId)}"]`);
    const nameEl = document.querySelector(`[data-name-display="${CSS.escape(resId)}"]`);
    const btnEl = document.querySelector(`[data-reveal-btn="${CSS.escape(resId)}"]`);
    if (!pnrEl || !btnEl) return;

    const entry = state.revealed.get(resId);
    if (entry) {
      const remaining = Math.max(0, Math.ceil((entry.expiresAt - Date.now()) / 1000));
      pnrEl.textContent = entry.pnr;
      pnrEl.classList.add("pnr-revealed");
      if (nameEl) nameEl.textContent = `${entry.firstName} ${entry.lastName}`.trim();
      btnEl.textContent = `Hide (${remaining}s)`;
    } else {
      pnrEl.textContent = pnrEl.dataset.maskedPnr || "••••••";
      pnrEl.classList.remove("pnr-revealed");
      if (nameEl) nameEl.textContent = nameEl.dataset.maskedName || "••••";
      btnEl.textContent = "Reveal (15s)";
    }
  }

  async function toggleRevealPnr(tripId, resId) {
    if (state.revealed.has(resId)) {
      hideRevealedPnr(resId);
      return;
    }

    try {
      const data = await apiFetch(
        `/api/trips/${encodeURIComponent(tripId)}/reservations/${encodeURIComponent(resId)}/reveal`,
        { method: "POST" }
      );
      const expiresAt = Date.now() + 15000;
      const intervalId = window.setInterval(() => {
        if (Date.now() >= expiresAt) {
          hideRevealedPnr(resId);
        } else {
          updateReservationRevealDom(resId);
        }
      }, 500);

      state.revealed.set(resId, {
        pnr: data.confirmation_number || data.pnr || "",
        firstName: data.first_name || "",
        lastName: data.last_name || "",
        expiresAt,
        intervalId,
      });
      updateReservationRevealDom(resId);
    } catch (err) {
      showToast("Unable to reveal PNR", err.message, "error");
    }
  }

  // ==================== Rendering ====================

  function updateStats() {
    const activeTrips = state.trips.filter((t) => ACTIVE_STATUSES.has(String(t.status || "").toUpperCase()));
    const totalPax = state.trips.reduce((sum, t) => sum + ((t.reservations && t.reservations.length) || 0), 0);

    $("stat-active-trips").textContent = String(activeTrips.length);
    $("stat-total-passengers").textContent = String(totalPax);

    const engineNames = { browser: "Browser", api: "Direct API", mock: "Mock" };
    const defaultEng = state.settings.default_engine || state.settings.engine_type || "browser";
    $("stat-default-engine").textContent = engineNames[defaultEng] || defaultEng;

    updateCountdownClocks();
  }

  function updateCountdownClocks() {
    const nowEpoch = Date.now() / 1000 + (state.ntp.offset_seconds || 0);

    document.querySelectorAll("[data-countdown-epoch]").forEach((el) => {
      const status = String(el.dataset.tripStatus || "").toUpperCase();
      const target = Number(el.dataset.countdownEpoch);

      el.classList.remove("countdown-imminent", "countdown-done");

      if (status === "COMPLETED") {
        el.textContent = "COMPLETED";
        el.classList.add("countdown-done");
        return;
      }
      if (status === "CANCELLED") {
        el.textContent = "CANCELLED";
        return;
      }
      if (status === "FAILED" || status === "PARTIAL") {
        el.textContent = status;
        return;
      }

      const diff = target - nowEpoch;
      if (diff <= 0) {
        el.textContent = status === "POLLING" ? "POLLING" : "00:00:00.0";
        el.classList.add("countdown-imminent");
      } else {
        el.textContent = formatCountdown(diff);
        if (diff <= 300) {
          el.classList.add("countdown-imminent");
        }
      }
    });

    // Update top summary "Next Check-In"
    const nextEl = $("stat-next-countdown");
    if (nextEl) {
      const upcoming = state.trips
        .filter((t) => ACTIVE_STATUSES.has(String(t.status || "").toUpperCase()) && Number.isFinite(Number(t.target_epoch)))
        .sort((a, b) => Number(a.target_epoch) - Number(b.target_epoch));

      if (upcoming.length === 0) {
        nextEl.textContent = "--:--:--";
      } else {
        const diff = Number(upcoming[0].target_epoch) - nowEpoch;
        nextEl.textContent = diff <= 0 ? "LIVE" : formatCountdown(diff);
      }
    }
  }

  function renderNtpStatus() {
    const pill = $("ntp-pill");
    if (!pill) return;
    pill.classList.remove("pill-muted", "pill-ok", "pill-warn");

    if (state.ntp && state.ntp.synced) {
      const ms = Math.round((state.ntp.offset_seconds || 0) * 1000);
      const sign = ms >= 0 ? "+" : "";
      pill.textContent = `NTP: ${sign}${ms}ms`;
      pill.classList.add("pill-ok");
    } else {
      pill.textContent = "NTP: local clock";
      pill.classList.add("pill-warn");
    }
  }

  function renderTrips() {
    const container = $("trips-container");
    const emptyEl = $("trips-empty");
    if (!container || !emptyEl) return;

    container.replaceChildren();

    if (!state.trips.length) {
      emptyEl.classList.remove("hidden");
      updateStats();
      return;
    }

    emptyEl.classList.add("hidden");

    for (const trip of state.trips) {
      const card = document.createElement("article");
      card.className = "trip-card";
      card.dataset.tripId = trip.id;

      // ---- Header ----
      const header = document.createElement("div");
      header.className = "trip-card-header";

      const meta = document.createElement("div");
      meta.className = "trip-meta";

      const titleRow = document.createElement("div");
      titleRow.className = "trip-title-row";

      const title = document.createElement("h3");
      title.className = "trip-title";
      title.textContent = trip.label || "Untitled Trip";
      titleRow.appendChild(title);

      const statusBadge = document.createElement("span");
      const statusText = String(trip.status || "SCHEDULED").toUpperCase();
      statusBadge.className = `badge ${statusClass(statusText)}`;
      statusBadge.textContent = statusText;
      titleRow.appendChild(statusBadge);

      const engineBadge = document.createElement("span");
      engineBadge.className = "badge badge-engine";
      engineBadge.textContent = String(trip.engine_type || "browser").toUpperCase();
      titleRow.appendChild(engineBadge);

      if (trip.is_dry_run) {
        const dryBadge = document.createElement("span");
        dryBadge.className = "badge badge-dry-run";
        dryBadge.textContent = "DRY-RUN";
        titleRow.appendChild(dryBadge);
      }

      meta.appendChild(titleRow);

      const schedLine = document.createElement("div");
      schedLine.className = "trip-schedule-line";
      const timeSpan = document.createElement("span");
      timeSpan.className = "mono";
      timeSpan.textContent = `${trip.checkin_time_str || ""} (${trip.timezone || "America/Chicago"})`;
      schedLine.appendChild(timeSpan);
      meta.appendChild(schedLine);

      header.appendChild(meta);

      const countdownBox = document.createElement("div");
      countdownBox.className = "trip-countdown-box";
      const cdLabel = document.createElement("span");
      cdLabel.className = "countdown-label";
      cdLabel.textContent = ACTIVE_STATUSES.has(statusText) ? "Time to Check-In" : "Status";
      countdownBox.appendChild(cdLabel);

      const cdClock = document.createElement("div");
      cdClock.className = "countdown-clock";
      cdClock.dataset.countdownEpoch = String(trip.target_epoch || 0);
      cdClock.dataset.tripStatus = statusText;
      cdClock.textContent = "--:--:--";
      countdownBox.appendChild(cdClock);

      header.appendChild(countdownBox);
      card.appendChild(header);

      // ---- Actions Bar ----
      const actionsBar = document.createElement("div");
      actionsBar.className = "trip-actions";

      const actionsLeft = document.createElement("div");
      actionsLeft.className = "trip-actions-left";

      const btnAddPax = document.createElement("button");
      btnAddPax.type = "button";
      btnAddPax.className = "btn btn-secondary btn-xs";
      btnAddPax.textContent = "+ Passenger";
      btnAddPax.addEventListener("click", () => openAddPassengerModal(trip.id));
      actionsLeft.appendChild(btnAddPax);

      const btnEdit = document.createElement("button");
      btnEdit.type = "button";
      btnEdit.className = "btn btn-ghost btn-xs";
      btnEdit.textContent = "Edit";
      btnEdit.addEventListener("click", () => openEditTripModal(trip));
      actionsLeft.appendChild(btnEdit);

      if (ACTIVE_STATUSES.has(statusText)) {
        const btnCancel = document.createElement("button");
        btnCancel.type = "button";
        btnCancel.className = "btn btn-amber btn-xs";
        btnCancel.textContent = "Cancel";
        btnCancel.addEventListener("click", () => cancelTrip(trip.id));
        actionsLeft.appendChild(btnCancel);
      } else {
        const btnArm = document.createElement("button");
        btnArm.type = "button";
        btnArm.className = "btn btn-emerald btn-xs";
        btnArm.textContent = "Arm";
        btnArm.addEventListener("click", () => armTrip(trip.id));
        actionsLeft.appendChild(btnArm);
      }

      const btnRunNow = document.createElement("button");
      btnRunNow.type = "button";
      btnRunNow.className = "btn btn-secondary btn-xs";
      btnRunNow.textContent = "Run Now";
      btnRunNow.addEventListener("click", () => runTripNow(trip.id));
      actionsLeft.appendChild(btnRunNow);

      const btnShots = document.createElement("button");
      btnShots.type = "button";
      btnShots.className = "btn btn-ghost btn-xs";
      btnShots.textContent = "Screenshots";
      btnShots.addEventListener("click", () => openScreenshotsModal(trip.id, trip.label));
      actionsLeft.appendChild(btnShots);

      const actionsRight = document.createElement("div");
      actionsRight.className = "trip-actions-right";

      const btnDelete = document.createElement("button");
      btnDelete.type = "button";
      btnDelete.className = "btn btn-danger-ghost btn-xs";
      btnDelete.textContent = "Delete";
      btnDelete.addEventListener("click", () => deleteTrip(trip.id, trip.label));
      actionsRight.appendChild(btnDelete);

      actionsBar.appendChild(actionsLeft);
      actionsBar.appendChild(actionsRight);
      card.appendChild(actionsBar);

      // ---- Passenger Table ----
      const tableWrap = document.createElement("div");
      tableWrap.className = "table-wrap";
      const table = document.createElement("table");
      table.className = "pax-table";

      const thead = document.createElement("thead");
      const headRow = document.createElement("tr");
      for (const col of ["Passenger", "Confirmation #", "Status", "Boarding Position", "Details", ""]) {
        const th = document.createElement("th");
        th.textContent = col;
        headRow.appendChild(th);
      }
      thead.appendChild(headRow);
      table.appendChild(thead);

      const tbody = document.createElement("tbody");
      const reservations = trip.reservations || [];
      if (!reservations.length) {
        const emptyRow = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 6;
        td.className = "pax-empty-row";
        td.textContent = "No passengers attached to this trip yet.";
        emptyRow.appendChild(td);
        tbody.appendChild(emptyRow);
      } else {
        for (const res of reservations) {
          const tr = document.createElement("tr");
          const resId = res.id;

          // Masked Name
          const tdName = document.createElement("td");
          const nameSpan = document.createElement("span");
          const maskedName = res.name_masked || res.masked_name || res.passenger_name_masked || "J••• D•••";
          nameSpan.dataset.nameDisplay = resId;
          nameSpan.dataset.maskedName = maskedName;
          nameSpan.textContent = maskedName;
          tdName.appendChild(nameSpan);
          tr.appendChild(tdName);

          // Masked PNR + Reveal (15s)
          const tdPnr = document.createElement("td");
          const pnrWrap = document.createElement("div");
          pnrWrap.className = "pnr-cell";
          const pnrSpan = document.createElement("span");
          const maskedPnr = res.pnr_masked || res.masked_pnr || res.confirmation_number_masked || "••••••";
          pnrSpan.className = "pnr-code";
          pnrSpan.dataset.pnrDisplay = resId;
          pnrSpan.dataset.maskedPnr = maskedPnr;
          pnrSpan.textContent = maskedPnr;
          pnrWrap.appendChild(pnrSpan);

          const btnReveal = document.createElement("button");
          btnReveal.type = "button";
          btnReveal.className = "btn btn-ghost btn-xs";
          btnReveal.dataset.revealBtn = resId;
          btnReveal.textContent = "Reveal (15s)";
          btnReveal.addEventListener("click", () => toggleRevealPnr(trip.id, resId));
          pnrWrap.appendChild(btnReveal);

          tdPnr.appendChild(pnrWrap);
          tr.appendChild(tdPnr);

          // Status
          const tdStatus = document.createElement("td");
          const paxBadge = document.createElement("span");
          const paxStatus = String(res.status || "PENDING").toUpperCase();
          paxBadge.className = `badge ${statusClass(paxStatus)}`;
          paxBadge.textContent = paxStatus;
          tdStatus.appendChild(paxBadge);
          tr.appendChild(tdStatus);

          // Boarding Positions
          const tdPos = document.createElement("td");
          const passes = Array.isArray(res.boarding_passes) ? res.boarding_passes : [];
          if (passes.length) {
            for (const bp of passes) {
              const label = formatBoardingPass(bp);
              if (label) {
                const pill = document.createElement("span");
                pill.className = "boarding-pill";
                pill.textContent = label;
                tdPos.appendChild(pill);
              }
            }
          } else {
            const dash = document.createElement("span");
            dash.className = "field-help";
            dash.textContent = "—";
            tdPos.appendChild(dash);
          }
          tr.appendChild(tdPos);

          // Last redacted message
          const tdMsg = document.createElement("td");
          tdMsg.className = "pax-message";
          tdMsg.textContent = res.last_message || "";
          tr.appendChild(tdMsg);

          // Delete reservation
          const tdDel = document.createElement("td");
          const btnRem = document.createElement("button");
          btnRem.type = "button";
          btnRem.className = "btn btn-danger-ghost btn-xs";
          btnRem.textContent = "Remove";
          btnRem.addEventListener("click", () => deleteReservation(trip.id, resId));
          tdDel.appendChild(btnRem);
          tr.appendChild(tdDel);

          tbody.appendChild(tr);

          // Restore active reveal display if currently revealed
          if (state.revealed.has(resId)) {
            window.queueMicrotask(() => updateReservationRevealDom(resId));
          }
        }
      }

      table.appendChild(tbody);
      tableWrap.appendChild(table);
      card.appendChild(tableWrap);
      container.appendChild(card);
    }

    updateStats();
  }

  // ==================== Data Loading ====================

  async function loadTrips() {
    try {
      const data = await apiFetch("/api/trips");
      state.trips = Array.isArray(data) ? data : (data.trips || []);
      renderTrips();
    } catch (err) {
      showToast("Failed to load trips", err.message, "error");
    }
  }

  async function loadNtp() {
    try {
      const data = await apiFetch("/api/ntp");
      state.ntp = { ...state.ntp, ...data };
      renderNtpStatus();
    } catch (_err) {
      renderNtpStatus();
    }
  }

  async function loadSettings() {
    try {
      const data = await apiFetch("/api/settings");
      state.settings = { ...state.settings, ...data };
      updateStats();
    } catch (_err) {
      // keep defaults
    }
  }

  // ==================== Trip & Passenger Actions ====================

  function createPassengerInputRow(initial = {}) {
    const row = document.createElement("div");
    row.className = "passenger-row";

    const pnrField = document.createElement("div");
    pnrField.className = "field";
    const pnrLabel = document.createElement("label");
    pnrLabel.textContent = "PNR (6 chars)";
    const pnrInput = document.createElement("input");
    pnrInput.type = "text";
    pnrInput.name = "res_pnr";
    pnrInput.required = true;
    pnrInput.minLength = 6;
    pnrInput.maxLength = 6;
    pnrInput.pattern = "[A-Za-z0-9]{6}";
    pnrInput.placeholder = "ABC123";
    pnrInput.className = "mono uppercase";
    pnrInput.value = initial.confirmation_number || "";
    pnrField.appendChild(pnrLabel);
    pnrField.appendChild(pnrInput);

    const firstField = document.createElement("div");
    firstField.className = "field";
    const firstLabel = document.createElement("label");
    firstLabel.textContent = "First Name";
    const firstInput = document.createElement("input");
    firstInput.type = "text";
    firstInput.name = "res_first";
    firstInput.required = true;
    firstInput.maxLength = 64;
    firstInput.placeholder = "Jane";
    firstInput.value = initial.first_name || "";
    firstField.appendChild(firstLabel);
    firstField.appendChild(firstInput);

    const lastField = document.createElement("div");
    lastField.className = "field";
    const lastLabel = document.createElement("label");
    lastLabel.textContent = "Last Name";
    const lastInput = document.createElement("input");
    lastInput.type = "text";
    lastInput.name = "res_last";
    lastInput.required = true;
    lastInput.maxLength = 64;
    lastInput.placeholder = "Doe";
    lastInput.value = initial.last_name || "";
    lastField.appendChild(lastLabel);
    lastField.appendChild(lastInput);

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "btn btn-danger-ghost btn-xs";
    removeBtn.textContent = "Remove";
    removeBtn.addEventListener("click", () => {
      const container = $("passenger-rows");
      if (container && container.children.length > 1) {
        row.remove();
      }
    });

    row.appendChild(pnrField);
    row.appendChild(firstField);
    row.appendChild(lastField);
    row.appendChild(removeBtn);
    return row;
  }

  function openNewTripModal() {
    $("trip-dialog-title").textContent = "Schedule New Trip";
    $("btn-trip-submit").textContent = "Save & Arm Trip";
    $("trip-id-input").value = "";
    $("trip-form-error").classList.add("hidden");
    $("trip-label").value = "";
    $("trip-checkin-time").value = defaultFutureDatetimeLocal();
    $("trip-timezone").value = state.settings.default_timezone || state.settings.timezone || "America/Chicago";
    $("trip-poll-interval").value = String(
      state.settings.default_poll_interval_seconds ?? state.settings.poll_interval_seconds ?? 0.5
    );
    $("trip-max-poll").value = String(
      state.settings.default_max_poll_seconds ?? state.settings.max_poll_seconds ?? 30
    );

    const eng = state.settings.default_engine || state.settings.engine_type || "browser";
    const radio = document.querySelector(`input[name="engine_type"][value="${eng}"]`);
    if (radio) radio.checked = true;

    $("trip-passengers-section").classList.remove("hidden");
    const rows = $("passenger-rows");
    rows.replaceChildren(createPassengerInputRow());

    $("trip-dialog").showModal();
  }

  function openEditTripModal(trip) {
    $("trip-dialog-title").textContent = "Edit Trip Schedule";
    $("btn-trip-submit").textContent = "Save & Re-Arm";
    $("trip-id-input").value = trip.id;
    $("trip-form-error").classList.add("hidden");
    $("trip-label").value = trip.label || "";
    $("trip-checkin-time").value = toDatetimeLocalValue(trip.checkin_time_str);
    $("trip-timezone").value = trip.timezone || "America/Chicago";
    $("trip-poll-interval").value = String(trip.poll_interval_seconds ?? 1.5);
    $("trip-max-poll").value = String(trip.max_poll_seconds ?? 120);

    const eng = trip.engine_type || "browser";
    const radio = document.querySelector(`input[name="engine_type"][value="${eng}"]`);
    if (radio) radio.checked = true;

    $("trip-passengers-section").classList.add("hidden");
    $("passenger-rows").replaceChildren();

    $("trip-dialog").showModal();
  }

  async function handleTripFormSubmit(e) {
    e.preventDefault();
    const errEl = $("trip-form-error");
    errEl.classList.add("hidden");

    const tripId = $("trip-id-input").value.trim();
    const engineChecked = document.querySelector('input[name="engine_type"]:checked');
    const payload = {
      label: $("trip-label").value.trim(),
      checkin_time_str: fromDatetimeLocalValue($("trip-checkin-time").value),
      timezone: $("trip-timezone").value,
      engine_type: engineChecked ? engineChecked.value : "browser",
      poll_interval_seconds: parseFloat($("trip-poll-interval").value),
      max_poll_seconds: parseInt($("trip-max-poll").value, 10),
    };

    try {
      if (!tripId) {
        const reservations = [];
        document.querySelectorAll("#passenger-rows .passenger-row").forEach((row) => {
          const pnr = row.querySelector('input[name="res_pnr"]').value.trim().toUpperCase();
          const first = row.querySelector('input[name="res_first"]').value.trim();
          const last = row.querySelector('input[name="res_last"]').value.trim();
          if (pnr || first || last) {
            reservations.push({
              confirmation_number: pnr,
              first_name: first,
              last_name: last,
            });
          }
        });
        if (!reservations.length) {
          throw new Error("Please add at least one passenger.");
        }
        payload.reservations = reservations;

        await apiFetch("/api/trips", { method: "POST", body: payload });
        showToast("Trip scheduled", `${payload.label} is armed and encrypted.`, "success");
      } else {
        await apiFetch(`/api/trips/${encodeURIComponent(tripId)}`, { method: "PUT", body: payload });
        showToast("Trip updated", `${payload.label} has been re-armed.`, "success");
      }

      $("trip-dialog").close();
      await loadTrips();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  }

  function openAddPassengerModal(tripId) {
    $("passenger-trip-id").value = tripId;
    $("passenger-form-error").classList.add("hidden");
    $("add-pnr").value = "";
    $("add-first-name").value = "";
    $("add-last-name").value = "";
    $("passenger-dialog").showModal();
  }

  async function handlePassengerFormSubmit(e) {
    e.preventDefault();
    const errEl = $("passenger-form-error");
    errEl.classList.add("hidden");

    const tripId = $("passenger-trip-id").value;
    const payload = {
      confirmation_number: $("add-pnr").value.trim().toUpperCase(),
      first_name: $("add-first-name").value.trim(),
      last_name: $("add-last-name").value.trim(),
    };

    try {
      await apiFetch(`/api/trips/${encodeURIComponent(tripId)}/reservations`, {
        method: "POST",
        body: payload,
      });
      $("passenger-dialog").close();
      showToast("Passenger added", "Encrypted reservation attached to trip.", "success");
      await loadTrips();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  }

  async function cancelTrip(tripId) {
    try {
      await apiFetch(`/api/trips/${encodeURIComponent(tripId)}/cancel`, { method: "POST" });
      showToast("Trip cancelled", "Background check-in task stopped.", "warn");
      await loadTrips();
    } catch (err) {
      showToast("Cancel failed", err.message, "error");
    }
  }

  async function armTrip(tripId) {
    try {
      await apiFetch(`/api/trips/${encodeURIComponent(tripId)}/arm`, { method: "POST" });
      showToast("Trip armed", "Scheduler is tracking countdown.", "success");
      await loadTrips();
    } catch (err) {
      showToast("Arm failed", err.message, "error");
    }
  }

  async function runTripNow(tripId) {
    try {
      await apiFetch(`/api/trips/${encodeURIComponent(tripId)}/run-now`, { method: "POST" });
      showToast("Check-in started", "Running immediate check-in attempt.", "info");
      await loadTrips();
    } catch (err) {
      showToast("Run Now failed", err.message, "error");
    }
  }

  async function deleteTrip(tripId, label) {
    const ok = await askConfirm(
      "Delete Trip?",
      `Permanently delete "${label || "this trip"}" and all encrypted passenger records?`,
      "Delete Trip"
    );
    if (!ok) return;

    try {
      await apiFetch(`/api/trips/${encodeURIComponent(tripId)}`, { method: "DELETE" });
      showToast("Trip deleted", "Encrypted trip records removed.", "info");
      await loadTrips();
    } catch (err) {
      showToast("Delete failed", err.message, "error");
    }
  }

  async function deleteReservation(tripId, resId) {
    const ok = await askConfirm(
      "Remove Passenger?",
      "Remove this encrypted passenger record from the trip?",
      "Remove"
    );
    if (!ok) return;

    try {
      hideRevealedPnr(resId);
      await apiFetch(
        `/api/trips/${encodeURIComponent(tripId)}/reservations/${encodeURIComponent(resId)}`,
        { method: "DELETE" }
      );
      showToast("Passenger removed", "Reservation deleted.", "info");
      await loadTrips();
    } catch (err) {
      showToast("Remove failed", err.message, "error");
    }
  }

  async function triggerDryRun() {
    const btn = $("btn-dry-run");
    if (btn) btn.disabled = true;
    try {
      await apiFetch("/api/dry-run", { method: "POST" });
      showToast("8s Dry-Run Armed", "Mock check-in will complete in ~8 seconds.", "info");
      await loadTrips();
    } catch (err) {
      showToast("Dry-Run failed", err.message, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function syncNtp() {
    const btn = $("btn-ntp-sync");
    if (btn) btn.disabled = true;
    try {
      const data = await apiFetch("/api/ntp/sync", { method: "POST" });
      state.ntp = { ...state.ntp, ...data };
      renderNtpStatus();
      showToast("NTP Synchronized", `Clock offset: ${Math.round((state.ntp.offset_seconds || 0) * 1000)}ms`, "success");
    } catch (err) {
      showToast("NTP sync failed", err.message, "warn");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // ==================== Settings, Logs & Screenshots ====================

  async function openSettingsModal() {
    $("settings-form-error").classList.add("hidden");
    $("settings-form-success").classList.add("hidden");
    $("set-timezone").value = state.settings.default_timezone || state.settings.timezone || "America/Chicago";
    $("set-engine").value = state.settings.default_engine || state.settings.engine_type || "browser";
    $("set-poll-interval").value = String(
      state.settings.default_poll_interval_seconds ?? state.settings.poll_interval_seconds ?? 0.5
    );
    $("set-max-poll").value = String(
      state.settings.default_max_poll_seconds ?? state.settings.max_poll_seconds ?? 30
    );
    $("set-debug-screenshots").checked = Boolean(state.settings.allow_debug_screenshots);

    $("settings-dialog").showModal();
    await refreshLogs();
  }

  async function handleSettingsSubmit(e) {
    e.preventDefault();
    const errEl = $("settings-form-error");
    const okEl = $("settings-form-success");
    errEl.classList.add("hidden");
    okEl.classList.add("hidden");

    const payload = {
      default_timezone: $("set-timezone").value,
      default_engine: $("set-engine").value,
      default_poll_interval_seconds: parseFloat($("set-poll-interval").value),
      default_max_poll_seconds: parseFloat($("set-max-poll").value),
      allow_debug_screenshots: $("set-debug-screenshots").checked,
    };

    try {
      const updated = await apiFetch("/api/settings", { method: "PUT", body: payload });
      state.settings = { ...state.settings, ...updated };
      okEl.classList.remove("hidden");
      updateStats();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  }

  async function refreshLogs() {
    const viewer = $("logs-viewer");
    if (!viewer) return;
    viewer.textContent = "Loading redacted logs…";
    try {
      const data = await apiFetch("/api/logs?lines=120");
      viewer.textContent = data.logs || "(No diagnostic log entries yet.)";
    } catch (err) {
      viewer.textContent = `Unable to fetch logs: ${err.message}`;
    }
  }

  async function openScreenshotsModal(tripId, label) {
    $("screenshots-dialog-title").textContent = `Debug Screenshots — ${label || "Trip"}`;
    const listEl = $("screenshots-list");
    listEl.textContent = "Loading…";
    $("screenshots-dialog").showModal();

    try {
      const data = await apiFetch(`/api/trips/${encodeURIComponent(tripId)}/screenshots`);
      const items = Array.isArray(data) ? data : (data.screenshots || []);
      listEl.replaceChildren();
      if (!items.length) {
        const p = document.createElement("p");
        p.className = "field-help";
        p.textContent = "No encrypted debug screenshots captured for this trip (disabled by default in Settings).";
        listEl.appendChild(p);
        return;
      }

      for (const item of items) {
        const card = document.createElement("div");
        card.className = "screenshot-item";

        const meta = document.createElement("div");
        meta.className = "screenshot-meta";
        const lbl = document.createElement("strong");
        lbl.textContent = item.label || "Capture";
        const ts = document.createElement("span");
        ts.className = "field-help mono";
        ts.textContent = item.created_at ? new Date(item.created_at * 1000).toLocaleString() : "";
        meta.appendChild(lbl);
        meta.appendChild(ts);
        card.appendChild(meta);

        const img = document.createElement("img");
        img.className = "screenshot-img";
        img.alt = item.label || "Encrypted debug screenshot";
        img.src = `/api/screenshots/${encodeURIComponent(item.id)}`;
        card.appendChild(img);

        listEl.appendChild(card);
      }
    } catch (err) {
      listEl.textContent = `Unable to load screenshots: ${err.message}`;
    }
  }

  // ==================== Web Push Notifications ====================

  function showPushFallback(message) {
    const banner = $("push-fallback-banner");
    const text = $("push-fallback-text");
    if (text) text.textContent = message;
    if (banner) banner.classList.remove("hidden");
  }

  function updatePushUi() {
    const btnToggle = $("btn-push-toggle");
    const btnTest = $("btn-push-test");
    if (!btnToggle || !btnTest) return;

    if (state.pushSubscribed) {
      btnToggle.textContent = "Alerts Active";
      btnToggle.classList.remove("btn-secondary");
      btnToggle.classList.add("btn-emerald");
      btnTest.classList.remove("hidden");
    } else {
      btnToggle.textContent = "Enable Alerts";
      btnToggle.classList.add("btn-secondary");
      btnToggle.classList.remove("btn-emerald");
      btnTest.classList.add("hidden");
    }
  }

  async function initPushState() {
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      return;
    }
    try {
      const reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
      state.swRegistration = reg;
      const existing = await reg.pushManager.getSubscription();
      state.pushSubscribed = Boolean(existing);
      updatePushUi();
    } catch (_err) {
      // Service worker registration may fail on non-HTTPS non-localhost origins; handled on click
    }
  }

  async function handlePushToggle() {
    if (!("Notification" in window) || !("serviceWorker" in navigator) || !("PushManager" in window)) {
      showPushFallback(
        "Web Push requires a modern browser (or Add to Home Screen on iOS). In-tab live notifications remain active."
      );
      return;
    }

    if (!window.isSecureContext) {
      showPushFallback(
        "Web Push requires HTTPS (or localhost). In-tab live notifications remain active while open."
      );
      return;
    }

    const btn = $("btn-push-toggle");
    btn.disabled = true;

    try {
      const reg = state.swRegistration || (await navigator.serviceWorker.register("/sw.js", { scope: "/" }));
      state.swRegistration = reg;

      const existing = await reg.pushManager.getSubscription();
      if (existing && state.pushSubscribed) {
        await apiFetch("/api/push/unsubscribe", {
          method: "POST",
          body: { endpoint: existing.endpoint },
        });
        await existing.unsubscribe();
        state.pushSubscribed = false;
        updatePushUi();
        showToast("Browser Alerts Disabled", "Push subscription removed.", "info");
        return;
      }

      // Explicit user gesture permission request
      const permission = await Notification.requestPermission();
      if (permission !== "granted") {
        showPushFallback(
          "Notification permission was not granted. You can re-enable it in browser settings; in-tab alerts remain active."
        );
        return;
      }

      const keyResp = await apiFetch("/api/push/vapid-public-key");
      const vapidKey = keyResp.public_key || keyResp.vapid_public_key;
      if (!vapidKey) throw new Error("VAPID public key unavailable");

      const subscription = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(vapidKey),
      });

      const subJson = subscription.toJSON();
      await apiFetch("/api/push/subscribe", {
        method: "POST",
        body: {
          endpoint: subJson.endpoint,
          keys: subJson.keys || {},
        },
      });

      state.pushSubscribed = true;
      updatePushUi();
      $("push-fallback-banner").classList.add("hidden");
      showToast("Browser Alerts Enabled", "Zero-PII push notifications are active for this device.", "success");
    } catch (err) {
      showPushFallback(`Push setup unavailable (${err.message}). In-tab live notifications remain active.`);
    } finally {
      btn.disabled = false;
    }
  }

  async function handlePushTest() {
    try {
      const data = await apiFetch("/api/push/test", { method: "POST" });
      const res = (data && data.result) || {};
      if (res.sent > 0) {
        showToast("Test Push Sent", `Delivered to ${res.sent} device(s) (zero PII included).`, "success");
      } else if (res.total === 0) {
        showToast("No Push Subscriptions", "Click Enable Alerts first to register this browser.", "error");
      } else {
        showToast("Test Push Failed", `Delivery failed (${res.failed || 0} failed, ${res.expired_removed || 0} expired). Check server logs.`, "error");
      }
    } catch (err) {
      showToast("Test Push Failed", err.message, "error");
    }
  }

  // ==================== Auth Actions ====================

  async function handleLogout() {
    try {
      await apiFetch("/logout", { method: "POST" });
    } finally {
      window.location.assign("/login");
    }
  }

  async function handleLogoutAll() {
    const ok = await askConfirm(
      "Log Out All Devices?",
      "This immediately revokes all active sessions and disconnects live dashboards everywhere.",
      "Log Out All"
    );
    if (!ok) return;

    try {
      await apiFetch("/logout-all", { method: "POST" });
    } finally {
      window.location.assign("/login");
    }
  }

  // ==================== Live SSE Stream ====================

  function setSseStatus(mode, label) {
    const dot = $("sse-dot");
    const txt = $("sse-label");
    if (dot) {
      dot.classList.remove("dot-connected", "dot-connecting", "dot-disconnected");
      dot.classList.add(`dot-${mode}`);
    }
    if (txt) txt.textContent = label;
  }

  function connectSse() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }

    setSseStatus("connecting", "Connecting live feed…");
    const es = new EventSource("/api/events");
    state.eventSource = es;

    es.onopen = () => {
      state.sseReconnectMs = 1000;
      setSseStatus("connected", "Live feed connected");
    };

    const handleEventPayload = (eventType, rawData) => {
      let data = {};
      try {
        data = rawData ? JSON.parse(rawData) : {};
      } catch (_err) {
        return;
      }

      if (eventType === "logout_all") {
        es.close();
        window.location.assign("/login");
        return;
      }

      if (eventType === "ntp_status" || eventType === "ntp") {
        state.ntp = { ...state.ntp, ...data };
        renderNtpStatus();
        return;
      }

      if (eventType === "trip_tick") {
        // Update matching trip's status/phase smoothly if status changed
        if (data.trip_id && data.status) {
          const trip = state.trips.find((t) => t.id === data.trip_id);
          if (trip && trip.status !== data.status) {
            trip.status = data.status;
            renderTrips();
          }
        }
        return;
      }

      if (eventType === "trip_completed") {
        const tripLabel = (data.trip && data.trip.label) || data.label || "Trip";
        const positions = Array.isArray(data.positions) && data.positions.length
          ? ` Boarding: ${data.positions.join(", ")}`
          : "";
        if (data.status === "COMPLETED") {
          showToast("Check-In Complete", `${tripLabel} finished.${positions}`, "success");
        } else if (data.status === "PARTIAL") {
          showToast("Partial Check-In", `${tripLabel} completed partially.${positions}`, "warn");
        } else if (data.status === "FAILED") {
          showToast("Check-In Failed", `${tripLabel} failed — inspect details.`, "error");
        }
        loadTrips();
        return;
      }

      if (
        eventType === "trip_status" ||
        eventType === "trip_updated" ||
        eventType === "trip_update" ||
        eventType === "trip_created" ||
        eventType === "trip_deleted" ||
        eventType === "phase" ||
        eventType === "reservation_update" ||
        eventType === "attempt_result" ||
        eventType === "screenshot_saved" ||
        eventType === "data_purged"
      ) {
        loadTrips();
      }
    };

    for (const evt of [
      "connected",
      "trip_tick",
      "trip_status",
      "trip_updated",
      "trip_completed",
      "trip_deleted",
      "attempt_result",
      "screenshot_saved",
      "ntp_status",
      "data_purged",
      "logout_all",
    ]) {
      es.addEventListener(evt, (e) => handleEventPayload(evt, e.data));
    }

    es.onerror = () => {
      es.close();
      state.eventSource = null;
      setSseStatus("disconnected", "Reconnecting live feed…");
      const delay = state.sseReconnectMs;
      state.sseReconnectMs = Math.min(state.sseReconnectMs * 2, 15000);
      window.setTimeout(connectSse, delay);
    };
  }

  // ==================== Bootstrap ====================

  function init() {
    setupDialogCloseControls();

    // Button listeners
    $("btn-new-trip")?.addEventListener("click", openNewTripModal);
    $("btn-empty-new-trip")?.addEventListener("click", openNewTripModal);
    $("btn-dry-run")?.addEventListener("click", triggerDryRun);
    $("btn-empty-dry-run")?.addEventListener("click", triggerDryRun);
    $("btn-ntp-sync")?.addEventListener("click", syncNtp);
    $("btn-open-settings")?.addEventListener("click", openSettingsModal);
    $("btn-refresh-logs")?.addEventListener("click", refreshLogs);
    $("btn-add-passenger-row")?.addEventListener("click", () => {
      $("passenger-rows")?.appendChild(createPassengerInputRow());
    });
    $("btn-push-toggle")?.addEventListener("click", handlePushToggle);
    $("btn-push-test")?.addEventListener("click", handlePushTest);
    $("btn-dismiss-banner")?.addEventListener("click", () => {
      $("push-fallback-banner")?.classList.add("hidden");
    });
    $("btn-logout")?.addEventListener("click", handleLogout);
    $("btn-logout-all")?.addEventListener("click", handleLogoutAll);

    // Form listeners
    $("trip-form")?.addEventListener("submit", handleTripFormSubmit);
    $("passenger-form")?.addEventListener("submit", handlePassengerFormSubmit);
    $("settings-form")?.addEventListener("submit", handleSettingsSubmit);

    // Auto-scrub any revealed PNRs when tab loses visibility
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) hideAllRevealedPnrs();
    });

    // Smooth 100ms countdown ticker
    window.setInterval(updateCountdownClocks, 100);

    // Initial data load + SSE + Service Worker check
    Promise.all([loadSettings(), loadNtp(), loadTrips()]);
    initPushState();
    connectSse();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
