// Agent portal — small client helpers (no build step).

// Client-side tabs (ui.tabs): event delegation so HTMX-swapped content works.
const activeTabs = {}; // key -> active tab id, for ui.tabs(key=...)
function activateTab(btn) {
  const root = btn.closest(".ui-tabs");
  const id = btn.dataset.tab;
  root.querySelectorAll(":scope > .ui-tab-bar > .ui-tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
  root.querySelectorAll(":scope > .ui-tab-panels > .ui-tab-panel").forEach((p) => p.classList.toggle("active", p.dataset.panel === id));
  if (root.dataset.tabsKey) activeTabs[root.dataset.tabsKey] = id;
}
document.addEventListener("click", (ev) => {
  const btn = ev.target.closest(".ui-tab-btn");
  if (btn) activateTab(btn);
});
document.addEventListener("htmx:afterSwap", (ev) => {
  ev.target.querySelectorAll(".ui-tabs[data-tabs-key]").forEach((root) => {
    const id = activeTabs[root.dataset.tabsKey];
    const btn = id && root.querySelector(`:scope > .ui-tab-bar > .ui-tab-btn[data-tab="${id}"]`);
    if (btn) activateTab(btn);
  });
});

// Keep <details> open-state across HTMX re-renders when they carry a stable id.
document.addEventListener("toggle", (ev) => {
  const d = ev.target;
  if (d.tagName === "DETAILS" && d.id) sessionStorage.setItem("open:" + d.id, d.open ? "1" : "0");
}, true);
document.addEventListener("htmx:afterSwap", (ev) => {
  ev.target.querySelectorAll("details[id]").forEach((d) => {
    const v = sessionStorage.getItem("open:" + d.id);
    if (v !== null) d.open = v === "1";
  });
});

// Confirm dialogs: hx-confirm is native HTMX; data-confirm for plain forms.
document.addEventListener("submit", (ev) => {
  const f = ev.target;
  if (f.dataset && f.dataset.confirm && !confirm(f.dataset.confirm)) ev.preventDefault();
}, true);

// Chunked uploads (ui.chunk_form): proxies cap request bodies, so files are sent
// in 16MB pieces first; the form is then submitted with a manifest of upload ids.
(function () {
  const CHUNK = 16 * 1024 * 1024, RETRIES = 3;
  const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
  async function sendChunk(id, offset, blob) {
    for (let attempt = 1; ; attempt++) {
      let res = null;
      try { res = await fetch(`upload/chunk?id=${id}&offset=${offset}`, { method: "POST", body: blob }); } catch (e) { /* network error: retry */ }
      if (res && res.ok) return;
      if ((res && res.status === 400) || attempt >= RETRIES) throw new Error(res ? await res.text() : "network error");
      await new Promise((r) => setTimeout(r, 1000 * attempt));
    }
  }
  async function sendFile(file, onProgress) {
    const id = newId();
    let offset = 0;
    do {
      const blob = file.slice(offset, offset + CHUNK);
      await sendChunk(id, offset, blob);
      offset += blob.size;
      onProgress(file.size ? Math.round((offset / file.size) * 100) : 100);
    } while (offset < file.size);
    return { id, name: file.name, size: file.size };
  }
  document.addEventListener("submit", async (ev) => {
    const form = ev.target;
    if (!form.dataset || !form.dataset.chunkForm) return;
    ev.preventDefault();
    if (form.dataset.busy) return;
    form.dataset.busy = "1";
    const status = form.querySelector(".upload-progress");
    const buttons = form.querySelectorAll('button[type="submit"]');
    buttons.forEach((b) => { b.disabled = true; });
    try {
      for (const input of form.querySelectorAll("input[data-chunk-name]")) {
        const done = [];
        for (const file of input.files) done.push(await sendFile(file, (pct) => { status.textContent = `Uploading ${file.name}… ${pct}%`; }));
        input.parentElement.querySelector('input[type="hidden"]').value = done.length ? JSON.stringify(done) : "";
      }
      status.textContent = "";
      htmx.trigger(form, "chunks-ready");
      form.querySelectorAll("input[data-chunk-name]").forEach((i) => { i.value = ""; });
    } catch (e) {
      status.textContent = "Upload failed: " + e.message;
    } finally {
      delete form.dataset.busy;
      buttons.forEach((b) => { b.disabled = false; });
    }
  });
})();

// Don't let the periodic refreshers clobber a field the user is typing into.
document.addEventListener("htmx:beforeRequest", (ev) => {
  const el = ev.detail.elt;
  if (el && el.classList && el.classList.contains("ui-fragment")) {
    const a = document.activeElement;
    if (a && el.contains(a) && (a.tagName === "INPUT" || a.tagName === "TEXTAREA" || a.tagName === "SELECT")) ev.preventDefault();
  }
});

// ── Shell: drawer (Chat / Quick Glance), mobile nav, active nav item ──────
(function () {
  const root = document.documentElement;
  function setPane(name) {
    root.dataset.pane = name;
    localStorage.setItem("portal.pane", name);
    document.querySelectorAll(".drawer-pane").forEach((p) => p.classList.toggle("active", p.dataset.pane === name));
    document.querySelectorAll(".drawer-tab").forEach((b) => b.classList.toggle("active", b.dataset.pane === name));
    syncTopbar();
  }
  function setDrawer(state) {
    root.dataset.drawer = state;
    localStorage.setItem("portal.drawer", state);
    syncTopbar();
  }
  function syncTopbar() {
    const open = root.dataset.drawer === "open";
    document.querySelectorAll('.topbar [data-action="drawer"]').forEach((b) =>
      b.classList.toggle("active", open && b.dataset.pane === root.dataset.pane));
  }
  document.addEventListener("click", (ev) => {
    const el = ev.target.closest("[data-action]");
    if (!el) {
      // tap outside the off-canvas sidebar closes it (mobile)
      if (root.dataset.nav === "open" && !ev.target.closest("#sidebar")) root.dataset.nav = "closed";
      return;
    }
    const a = el.dataset.action;
    if (a === "drawer") {
      const pane = el.dataset.pane || "chat";
      if (root.dataset.drawer === "open" && root.dataset.pane === pane) setDrawer("closed");
      else { setPane(pane); setDrawer("open"); }
    } else if (a === "drawer-pane") setPane(el.dataset.pane);
    else if (a === "drawer-close") setDrawer("closed");
    else if (a === "nav") root.dataset.nav = root.dataset.nav === "open" ? "closed" : "open";
  });
  // Keep sidebar highlight in sync with HTMX navigation (sidebar isn't re-rendered)
  document.addEventListener("htmx:afterSwap", (ev) => {
    const main = document.getElementById("main-area");
    if (!main || !ev.target.contains(main) && ev.target !== main) return;
    const slug = main.dataset.active;
    document.querySelectorAll(".nav-item").forEach((n) => n.classList.toggle("active", n.dataset.slug === slug));
    root.dataset.nav = "closed";
    window.scrollTo({ top: 0 });
  });
  // Ask-AI style hand-offs swap #section-chat out-of-band → reveal the chat
  document.addEventListener("htmx:oobAfterSwap", (ev) => {
    if (ev.detail && ev.detail.target && ev.detail.target.id === "section-chat") { setPane("chat"); setDrawer("open"); }
  });
  document.addEventListener("DOMContentLoaded", () => setPane(root.dataset.pane || "chat"));
})();

// ── Charts (ApexCharts) — see ui.chart() ─────────────────────────────────
(function () {
  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim() || name;
  const dur = (s) => {
    s = Number(s) || 0;
    if (s < 60) return Math.round(s) + "s";
    if (s < 3600) return Math.floor(s / 60) + "m " + Math.round(s % 60) + "s";
    if (s < 86400) return Math.floor(s / 3600) + "h " + Math.round((s % 3600) / 60) + "m";
    return (s / 86400).toFixed(1) + "d";
  };
  const num = (v, d) => (v == null || isNaN(v) ? "—" : Number(v).toLocaleString(undefined, { maximumFractionDigits: d }));
  const FMT = {
    int: (v) => num(v, 0),
    num1: (v) => num(v, 1),
    pct: (v) => (v == null ? "—" : num(v, 1) + "%"),
    pct0: (v) => (v == null ? "—" : num(v, 0) + "%"),
    k: (v) => (Math.abs(v) >= 1e6 ? num(v / 1e6, 1) + "M" : Math.abs(v) >= 1e3 ? num(v / 1e3, 1) + "k" : num(v, 0)),
    bytes: (v) => { const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0; v = Number(v) || 0; while (v >= 1024 && i < 4) { v /= 1024; i++; } return num(v, 1) + " " + u[i]; },
    ms: (v) => (v >= 1000 ? dur(v / 1000) : num(v, 0) + "ms"),
    secs: dur,
    mins: (v) => dur((Number(v) || 0) * 60),
    hours: (v) => (v == null ? "—" : num(v, 1) + "h"),
    date: (v) => new Date(v).toLocaleDateString(undefined, { month: "short", day: "numeric" }),
    datetime: (v) => new Date(v).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }),
    usd: (v) => "$" + num(v, 2),
    // per-point tooltip text: data points may carry {label: "..."} (e.g. a calendar date)
    point: (v, o) => {
      try { const p = o.w.config.series[o.seriesIndex].data[o.dataPointIndex]; if (p && p.label) return p.label + " — " + num(v, 0); } catch (e) {}
      return num(v, 0);
    },
  };
  function resolve(o) {
    if (typeof o === "string") {
      if (/^--[a-z0-9-]+$/i.test(o)) return css(o);
      if (o.startsWith("fmt:") && FMT[o.slice(4)]) return FMT[o.slice(4)];
      return o;
    }
    if (Array.isArray(o)) return o.map(resolve);
    if (o && typeof o === "object") { const r = {}; for (const k in o) r[k] = resolve(o[k]); return r; }
    return o;
  }
  function defaults() {
    return {
      chart: { background: "transparent", foreColor: css("--muted"), fontFamily: css("--font"),
        toolbar: { show: false }, zoom: { enabled: false }, animations: { enabled: true, speed: 300, dynamicAnimation: { enabled: false } },
        parentHeightOffset: 0 },
      theme: { mode: css("--theme-mode") },
      colors: ["--primary", "--info", "--success", "--warning", "--accent", "--danger", "--muted"].map(css),
      grid: { borderColor: css("--border"), strokeDashArray: 3, padding: { left: 6, right: 6 } },
      dataLabels: { enabled: false },
      stroke: { width: 2, curve: "smooth" },
      fill: { opacity: 0.9 },
      legend: { labels: { colors: css("--text-2") }, fontSize: "12px", itemMargin: { horizontal: 8 } },
      tooltip: { theme: css("--theme-mode") },
      markers: { size: 0, hover: { size: 4 } },
      plotOptions: { bar: { borderRadius: 3, columnWidth: "60%" }, pie: { donut: { size: "68%" } },
        radialBar: { hollow: { size: "58%" }, track: { background: css("--surface-3") },
          dataLabels: { name: { color: css("--muted"), fontSize: "12px" }, value: { color: css("--text"), fontSize: "20px", fontWeight: 600 } } } },
      xaxis: { axisBorder: { color: css("--border") }, axisTicks: { color: css("--border") } },
      noData: { text: "No data yet." },
    };
  }
  let observer = null;
  function draw(el) {
    if (el._chart || !window.ApexCharts) return;
    try {
      el._chart = new ApexCharts(el, resolve(JSON.parse(el.dataset.opts)));
      el._chart.render().then(() => { el.style.minHeight = ""; });
    } catch (e) { el.textContent = "Chart failed to render: " + e.message; el.classList.add("chart-error"); console.error(e); }
  }
  function scan(root) {
    if (!window.ApexCharts) return;
    if (!window.Apex || !window.Apex._portal) { window.Apex = Object.assign(defaults(), { _portal: true }); }
    if (!observer) observer = new IntersectionObserver((entries) => entries.forEach((e) => {
      if (e.isIntersecting) { observer.unobserve(e.target); draw(e.target); }
    }), { rootMargin: "200px" });
    (root || document).querySelectorAll(".apex-chart:not([data-observed])").forEach((el) => { el.dataset.observed = "1"; observer.observe(el); });
  }
  document.addEventListener("DOMContentLoaded", () => scan(document));
  document.addEventListener("htmx:load", (ev) => scan(ev.target));
  // free chart instances (and their resize listeners) when HTMX removes them
  document.addEventListener("htmx:beforeCleanupElement", (ev) => {
    const el = ev.target;
    if (el._chart) { el._chart.destroy(); el._chart = null; }
  });
  // charts that became visible via tabs/expanders re-measure their width
  document.addEventListener("click", (ev) => { if (ev.target.closest(".ui-tab-btn, summary")) setTimeout(() => window.dispatchEvent(new Event("resize")), 30); });
})();

/* Show why a request was refused; htmx itself ignores error responses. */
document.addEventListener("htmx:responseError", (e) => {
  if (e.detail.xhr.status === 403) alert(e.detail.xhr.responseText);
});
