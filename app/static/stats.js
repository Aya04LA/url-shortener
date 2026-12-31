(() => {
  const { Spring, animate, fmt, segmented, toast } = UI;
  const $ = (s) => document.querySelector(s);
  let code = location.pathname.split("/").pop();
  try { code = decodeURIComponent(code); } catch {} // not a real code: the server will say so
  const M = { top: 8, right: 4, bottom: 24, left: 36 }; // plot margins; bottom holds the x-axis labels
  const PLOT_H = 180;
  const SVGNS = "http://www.w3.org/2000/svg";

  UI.stickyNav();
  let data = null, range = "60m", active = -1, loaded = false;
  const total = new Spring(0, { damping: 1, response: 0.6 });
  let bars = []; // one spring per bar height, so updates grow from where they are

  segmented($("#range"), (value) => { range = value; active = -1; draw(true); });

  // ---------- Data ----------
  const views = ["loading", "failed", "missing", "view"];
  const show = (name) => views.forEach((v) => ($(`#${v}`).hidden = v !== name));
  function setLive(text, stale) { const el = $("#live"); if (el.textContent !== text) el.textContent = text; el.classList.toggle("stale", stale); }

  async function load() {
    const { ok, status, body, error } = await UI.api(`/api/links/${encodeURIComponent(code)}/stats`);
    if (status === 404) { show("missing"); document.title = "Link Not Found · Snip"; return; }
    if (!ok) {
      if (loaded) setLive("Not updating. Trying again…", true);
      else { $("#why").textContent = error; show("failed"); }
      return;
    }
    data = body;
    setLive("Live", false);
    show("view");
    if (!loaded) dispatchEvent(new Event("resize")); // the range switch can only be measured once visible
    const short = data.short_url.replace(/^https?:\/\//, "");
    $("#short").textContent = short;
    $("#dest").textContent = data.url;
    $("#dest").href = data.url;
    $("#open").href = data.short_url;
    document.title = `${short} · Snip`;

    // Count up to the new total, but not on first paint: motion should mean "this changed".
    total.target = data.total;
    if (!loaded) total.jump(data.total);
    animate("total", [total], () => ($("#total").textContent = fmt(Math.round(total.x))));

    rank($("#referrers"), data.referrers, (v) => (v === "direct" ? "Direct or unknown" : v));
    rank($("#devices"), data.devices, (v) => v[0].toUpperCase() + v.slice(1));
    draw(!loaded);
    loaded = true;
  }

  $("#copy").addEventListener("click", async () => {
    const said = await UI.copy(data.short_url, $("#short"));
    toast(said.startsWith("Copied") ? "Link copied" : `The link is selected. ${said}.`);
  });

  // ---------- Breakdown lists ----------
  function rank(ul, items, label) {
    ul.textContent = "";
    if (!items.length) {
      const p = document.createElement("li");
      p.className = "none";
      p.textContent = "No clicks yet";
      ul.appendChild(p);
      return;
    }
    const max = items[0].count;
    for (const item of items) {
      const li = document.createElement("li");
      const line = document.createElement("div");
      line.className = "line";
      const name = document.createElement("span");
      name.className = "name";
      name.textContent = label(item.value); // untrusted text: textContent, never innerHTML
      const count = document.createElement("span");
      count.className = "count";
      count.textContent = fmt(item.count);
      line.append(name, count);
      const bar = document.createElement("div");
      bar.className = "bar";
      bar.style.width = `${(item.count / max) * 100}%`;
      li.append(line, bar);
      ul.appendChild(li);
    }
  }

  // ---------- Chart ----------
  const series = () => (range === "60m" ? data.last_60m : data.last_24h);

  function niceStep(max) {
    const raw = max / 3, mag = 10 ** Math.floor(Math.log10(raw));
    return [1, 2, 5, 10].map((m) => m * mag).find((s) => s >= raw);
  }

  function slotLabel(i, n) {
    const now = new Date();
    const t = (offsetMin) => new Date(now.getTime() - offsetMin * 60000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (n === 60) return t(59 - i);
    const end = (23 - i) * 60, start = end + 59;
    return `${t(start)}–${t(end)}`;
  }

  function draw(reset) {
    if (!data) return;
    const values = series(), n = values.length;
    const svg = $("#svg"), width = svg.clientWidth || 600;
    const height = PLOT_H + M.top + M.bottom;
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.setAttribute("height", height);
    svg.setAttribute("aria-label", `Bar chart of clicks ${range === "60m" ? "per minute over the last hour" : "per hour over the last 24 hours"}`);
    $("#chart-h").textContent = range === "60m" ? "Clicks per minute" : "Clicks per hour";
    $("#th-time").textContent = range === "60m" ? "Minute" : "Hour";
    $("#range-total").textContent = `${fmt(values.reduce((a, b) => a + b, 0))} in this range`;

    const peak = Math.max(...values);
    const step = niceStep(Math.max(peak, 3));
    const top = Math.ceil(Math.max(peak, 1) / step) * step;
    const plotW = width - M.left - M.right, base = M.top + PLOT_H;
    const y = (v) => base - (v / top) * PLOT_H;
    const slot = plotW / n, barW = Math.max(1, Math.min(24, slot - 2)); // 2px surface gap, 24px cap

    svg.textContent = "";
    const g = (cls) => { const el = document.createElementNS(SVGNS, "g"); if (cls) el.setAttribute("class", cls); svg.appendChild(el); return el; };
    const el = (tag, attrs, parent) => { const e = document.createElementNS(SVGNS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); parent.appendChild(e); return e; };

    const grid = g("grid");
    for (let v = 0; v <= top; v += step) {
      el("line", { x1: M.left, x2: width - M.right, y1: Math.round(y(v)) + 0.5, y2: Math.round(y(v)) + 0.5 }, grid);
      const t = el("text", { x: M.left - 8, y: y(v) + 4, "text-anchor": "end", class: "tick" }, grid);
      t.textContent = fmt(v);
    }
    const xl = g();
    const marks = n === 60 ? [[0, "60 min ago"], [30, "30 min ago"], [59, "Now"]] : [[0, "24 h ago"], [12, "12 h ago"], [23, "Now"]];
    for (const [i, text] of marks) {
      const anchor = i === 0 ? "start" : i === n - 1 ? "end" : "middle";
      const x = i === 0 ? M.left + (slot - barW) / 2 : i === n - 1 ? M.left + (i + 1) * slot - (slot - barW) / 2 : M.left + (i + 0.5) * slot;
      el("text", { x, y: height - 6, "text-anchor": anchor, class: "tick" }, xl).textContent = text;
    }

    const cols = g(), barG = g();
    if (reset || bars.length !== n) bars = values.map(() => new Spring(0, { damping: 1, response: 0.45 }));
    const paths = values.map((v, i) => {
      el("rect", { x: M.left + i * slot, y: M.top, width: slot, height: PLOT_H, class: "col" + (i === active ? " active" : ""), "data-i": i }, cols);
      bars[i].target = v;
      return el("path", { class: "bar" }, barG);
    });
    const shape = () => paths.forEach((p, i) => {
      const h = base - y(bars[i].x);
      if (h < 0.5) { p.setAttribute("d", ""); return; }
      const x = M.left + i * slot + (slot - barW) / 2, r = Math.min(4, barW / 2, h);
      // 4px rounded data end, square at the baseline.
      p.setAttribute("d", `M${x},${base}V${base - h + r}A${r},${r} 0 0 1 ${x + r},${base - h}H${x + barW - r}A${r},${r} 0 0 1 ${x + barW},${base - h + r}V${base}Z`);
    });
    animate("bars", bars, shape);

    const rows = $("#rows");
    rows.textContent = "";
    values.forEach((v, i) => {
      const tr = document.createElement("tr");
      const a = document.createElement("td"); a.textContent = slotLabel(i, n);
      const b = document.createElement("td"); b.textContent = fmt(v);
      tr.append(a, b);
      rows.prepend(tr); // newest first
    });
    if (active >= 0) showTip(active);
  }

  // Bars are the hit target: each column (wider than its bar) carries the tooltip.
  function showTip(i) {
    const values = series(), n = values.length, svg = $("#svg"), tip = $("#tip");
    active = i;
    svg.querySelectorAll(".col").forEach((c) => c.classList.toggle("active", +c.dataset.i === i));
    tip.textContent = "";
    const b = document.createElement("b");
    b.textContent = `${fmt(values[i])} ${values[i] === 1 ? "click" : "clicks"}`;
    const s = document.createElement("span");
    s.textContent = slotLabel(i, n);
    tip.append(b, s);
    const width = svg.clientWidth, slot = (width - M.left - M.right) / n;
    const cx = M.left + (i + 0.5) * slot, tw = tip.offsetWidth;
    tip.style.transform = `translate(${Math.min(Math.max(cx - tw / 2, 0), width - tw)}px, ${-tip.offsetHeight - 6}px)`;
    tip.classList.add("show");
    $("#announce").textContent = `${b.textContent}, ${s.textContent}`;
  }
  function hideTip() {
    active = -1;
    $("#tip").classList.remove("show");
    $("#svg").querySelectorAll(".col.active").forEach((c) => c.classList.remove("active"));
  }

  const svg = $("#svg");
  svg.addEventListener("pointermove", (e) => {
    const col = e.target.closest?.(".col");
    if (col) showTip(+col.dataset.i);
  });
  svg.addEventListener("pointerleave", hideTip);
  svg.addEventListener("blur", hideTip);
  svg.addEventListener("keydown", (e) => {
    const n = series().length;
    const next = { ArrowRight: active + 1, ArrowLeft: active - 1, Home: 0, End: n - 1 }[e.key];
    if (next === undefined) return;
    e.preventDefault();
    showTip(Math.max(0, Math.min(n - 1, active < 0 ? n - 1 : next)));
  });
  addEventListener("resize", () => draw(false));

  $("#retry").addEventListener("click", () => { show("loading"); load(); });
  UI.poll(5000, load, () => setLive("Paused", true));
})();
