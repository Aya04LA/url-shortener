(() => {
  const { Spring, animate, project, rubberband, toast, api, fmt, ago } = UI;
  const $ = (s, root = document) => root.querySelector(s);
  const STORE_KEY = "snip.links";
  const REVEAL = 88; // px the delete button needs

  UI.stickyNav();
  $("#origin").textContent = location.origin;
  $("#alias-prefix").textContent = `${location.host}/`;
  $("#list-hint").textContent = matchMedia("(hover: hover)").matches ? "Drag a row left, or hover to delete" : "Swipe or tap × to delete";

  // ---------- Local list ----------
  // Holds the only copy of each link's delete token, so it's treated with care:
  //  - every change starts from what is stored now, because another tab may have added a link;
  //  - a deleted link is only marked, and leaves the list once the server confirmed it.
  const isLink = (l) => l && [l.code, l.short_url, l.url, l.token].every((v) => typeof v === "string") && /^https?:/i.test(l.short_url);
  function read() {
    try {
      const stored = JSON.parse(localStorage.getItem(STORE_KEY));
      return Array.isArray(stored) ? stored.filter(isLink) : [];
    } catch { return null; } // storage is blocked or unreadable
  }
  let all = read() || [];
  let links = all.filter((l) => !l.deleting);
  function change(edit) {
    all = edit(read() || all);
    links = all.filter((l) => !l.deleting);
    try { localStorage.setItem(STORE_KEY, JSON.stringify(all)); } catch {}
  }
  const mark = (link, deleting) => change((list) => list.map((l) => (l.code === link.code ? { ...l, deleting } : l)));
  const drop = (link) => change((list) => list.filter((l) => l.code !== link.code));
  addEventListener("storage", (e) => {
    if (e.key !== STORE_KEY && e.key !== null) return;
    all = read() || [];
    links = all.filter((l) => !l.deleting);
    renderList();
  });
  const counts = new Map();

  // ---------- Create ----------
  const form = $("#create"), urlInput = $("#url"), aliasInput = $("#alias");
  const aliasToggle = $("#alias-toggle"), aliasRow = $("#alias-row");
  let busy = false;

  function setError(field, message) {
    const input = field === "alias" ? aliasInput : urlInput;
    $(`#${field}-error`).textContent = message || "";
    $(`#${field}-field`).classList.toggle("invalid", !!message);
    input.setAttribute("aria-invalid", message ? "true" : "false");
    if (message && field === "alias" && aliasRow.hidden) toggleAlias(true);
  }
  // Errors clear the moment the input changes: validate inline, not only on submit.
  urlInput.addEventListener("input", () => setError("url", ""));
  aliasInput.addEventListener("input", () => {
    const v = aliasInput.value.trim();
    setError("alias", v && !/^[A-Za-z0-9_-]*$/.test(v) ? "Only letters, numbers, - and _." : "");
  });

  function toggleAlias(open = aliasRow.hidden) {
    aliasRow.hidden = !open;
    aliasToggle.setAttribute("aria-expanded", String(open));
    aliasToggle.textContent = open ? "No custom alias" : "Custom alias";
    if (open) aliasInput.focus(); else { aliasInput.value = ""; setError("alias", ""); }
  }
  aliasToggle.addEventListener("click", () => toggleAlias());

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (busy) return;
    const url = urlInput.value.trim();
    if (!url) { setError("url", "Paste a link to shorten."); urlInput.focus(); return; }
    busy = true;
    $("#submit").textContent = "Shortening…";
    const { ok, body, error } = await api("/api/links", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, alias: aliasRow.hidden ? null : aliasInput.value.trim() || null }),
    });
    busy = false;
    $("#submit").textContent = "Shorten";
    if (!ok) { setError(body.field === "alias" ? "alias" : "url", error); return; }
    change((list) => [{ code: body.code, short_url: body.short_url, url: body.url, token: body.manage_token, created_at: body.created_at }, ...list]);
    showResult(body);
    renderList(body.code);
    urlInput.value = "";
    if (!aliasRow.hidden) { toggleAlias(false); urlInput.focus(); }
  });

  // The result materialises out of the form: scale, blur and opacity move together on one spring.
  const resultSpring = new Spring(0, { damping: 1, response: 0.4 });
  function showResult(link) {
    const el = $("#result");
    $("#short").textContent = link.short_url.replace(/^https?:\/\//, "");
    $("#short").href = link.short_url;
    $("#dest").textContent = `→ ${link.url}`;
    $("#stats-link").href = `/s/${link.code}`;
    $("#copy").dataset.url = link.short_url;
    $("#copy").textContent = "Copy";
    el.hidden = false;
    resultSpring.jump(0);
    resultSpring.target = 1;
    animate(el, [resultSpring], () => {
      const p = resultSpring.x;
      el.style.opacity = String(p);
      el.style.transform = `translateY(${(1 - p) * -8}px) scale(${0.96 + 0.04 * p})`;
      el.style.filter = p > 0.995 ? "none" : `blur(${(1 - p) * 8}px)`;
    });
  }

  let copyTimer;
  $("#copy").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.textContent = await UI.copy(btn.dataset.url, $("#short"));
    clearTimeout(copyTimer);
    copyTimer = setTimeout(() => (btn.textContent = "Copy"), 2500);
  });

  // ---------- Your links ----------
  // "example.com/page", and never an error: a stored link can be anything.
  function pretty(url) {
    try { const u = new URL(url); return u.host + u.pathname.replace(/\/$/, ""); } catch { return url; }
  }
  const clicks = (n) => (n === 1 ? "click" : "clicks");

  const list = $("#list");

  function renderList(enteringCode) {
    list.textContent = "";
    for (const link of links) list.appendChild(makeRow(link));
    $("#empty").hidden = links.length > 0;
    if (enteringCode) {
      const li = list.querySelector(`[data-code="${CSS.escape(enteringCode)}"]`);
      if (li) enter(li, "top");
    }
    refreshCounts();
  }

  function makeRow(link) {
    const li = document.createElement("li");
    li.className = "row";
    li.dataset.code = link.code;
    const short = link.short_url.replace(/^https?:\/\//, "");
    li.innerHTML = `
      <div class="row-action"><button type="button" tabindex="-1" aria-hidden="true">Delete</button></div>
      <div class="row-content">
        <div class="row-main">
          <a class="row-short" target="_blank" rel="noopener" draggable="false"></a>
          <span class="small row-dest"></span>
        </div>
        <a class="row-clicks" draggable="false"><b>${counts.has(link.code) ? fmt(counts.get(link.code)) : "–"}</b> <span class="small unit">${clicks(counts.get(link.code))}</span></a>
        <button type="button" class="plain row-delete"><span class="word">Delete</span><span class="x" aria-hidden="true">×</span></button>
      </div>`;
    const a = li.querySelector(".row-short");
    a.textContent = short;
    a.href = link.short_url;
    li.querySelector(".row-dest").textContent = pretty(link.url);
    li.querySelector(".row-clicks").href = `/s/${link.code}`;
    li.querySelector(".row-clicks").setAttribute("aria-label", `Stats for ${short}`);
    li.querySelector(".row-delete").setAttribute("aria-label", `Delete ${short}`);
    attachSwipe(li, link);
    return li;
  }

  // Rows enter along the path they'll leave by: new ones drop in from the form above,
  // restored ones slide back in from the left edge they were swiped off.
  function enter(li, from) {
    const p = new Spring(0, { damping: 1, response: 0.4 });
    p.target = 1;
    const content = $(".row-content", li);
    const height = li.offsetHeight;
    animate(li, [p], () => {
      li.style.height = p.x >= 1 ? "" : `${height * p.x}px`;
      li.style.opacity = String(p.x);
      content.style.transform = from === "top" ? `translateY(${(1 - p.x) * -12}px)` : `translateX(${(1 - p.x) * -li.offsetWidth}px)`;
    }, () => { content.style.transform = ""; li._x?.jump(0); });
  }

  let openRow = null;
  function attachSwipe(li, link) {
    const content = $(".row-content", li), action = $(".row-action button", li);
    const x = new Spring(0);
    li._x = x;
    const render = () => {
      content.style.transform = `translateX(${x.x}px)`;
      li.classList.toggle("moved", x.x < 0);
      // The red action grows with the drag, so the motion telegraphs "keep going to delete".
      action.style.width = `${Math.max(REVEAL, -x.x)}px`;
    };
    const settle = (target, velocity = 0, then) => {
      // A release that carried momentum earns a little bounce; programmatic moves don't.
      x.configure({ damping: velocity ? 0.85 : 1, response: 0.32 });
      x.v = velocity;
      x.target = target;
      animate(li, [x], render, then);
    };
    li._close = () => { if (x.target !== 0) settle(0); };

    let state = "idle", startX = 0, startY = 0, base = 0, width = 0, history = [], swallowClick = false;

    content.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      state = "pending";
      startX = e.clientX; startY = e.clientY;
      width = li.offsetWidth;
      // Grab it wherever it is right now, even mid-animation (interruptible).
      animate(li, [], () => {});
      base = x.x;
      history = [{ t: e.timeStamp, x: base }];
    });

    content.addEventListener("pointermove", (e) => {
      if (state === "idle") return;
      const dx = e.clientX - startX, dy = e.clientY - startY;
      if (state === "pending") {
        if (Math.abs(dy) > 10 && Math.abs(dy) > Math.abs(dx)) { state = "idle"; return; } // a scroll
        if (Math.abs(dx) < 10) return; // hysteresis before committing to a drag
        state = "drag";
        try { content.setPointerCapture(e.pointerId); } catch {} // pointer may already be gone
        li.classList.add("dragging");
        if (openRow && openRow !== li) openRow._close();
        startX = e.clientX; // start tracking from here so the row doesn't jump 10px
      }
      let pos = base + (e.clientX - startX);
      if (pos > 0) pos = rubberband(pos, width);
      else if (pos < -width) pos = -width - rubberband(-width - pos, width);
      x.jump(pos);
      render();
      history.push({ t: e.timeStamp, x: pos });
      while (history.length > 2 && e.timeStamp - history[0].t > 100) history.shift();
    });

    const release = () => {
      if (state === "drag") {
        swallowClick = true;
        const first = history[0], last = history[history.length - 1];
        const velocity = last.t > first.t ? (last.x - first.x) / ((last.t - first.t) / 1000) : 0;
        const projected = x.x + project(velocity); // where the flick would come to rest
        if (projected < -width * 0.6) {
          settle(-width, velocity);
          removeRow(li, link);
        } else if (projected < -REVEAL / 2) {
          openRow = li;
          settle(-REVEAL, velocity);
        } else {
          if (openRow === li) openRow = null;
          settle(0, velocity);
        }
      } else if (state === "pending" && x.x < -1) {
        swallowClick = true; // a tap on an open row closes it instead of following the link
        if (openRow === li) openRow = null;
        settle(0);
      }
      state = "idle";
      li.classList.remove("dragging");
    };
    content.addEventListener("pointerup", release);
    content.addEventListener("pointercancel", () => { if (state === "drag") release(); state = "idle"; });
    content.addEventListener("click", (e) => {
      if (swallowClick) { e.preventDefault(); e.stopPropagation(); swallowClick = false; }
    }, true);

    // The row slides off while Undo already appears.
    const deleteNow = () => {
      const keyboard = li.contains(document.activeElement) && document.activeElement.matches(":focus-visible");
      settle(-li.offsetWidth);
      removeRow(li, link, keyboard);
    };
    action.addEventListener("click", deleteNow);
    $(".row-delete", li).addEventListener("click", deleteNow);
  }

  // ---------- Delete with undo ----------
  // No "are you sure?" dialog: the row goes immediately and Undo is offered for
  // 5 seconds (10 with a keyboard). The server delete is only sent once that window
  // closes. Until the server confirms it, the link stays stored, marked as deleting.
  const undoable = new Map();
  const UNDO = 30_000; // a mark older than this was left behind by a closed tab

  async function removeRow(li, link, keyboard = false) {
    if (openRow === li) openRow = null;
    if (!links.some((l) => l.code === link.code)) return;
    mark(link, Date.now());
    const p = new Spring(1, { damping: 1, response: 0.3 });
    p.target = 0;
    const height = li.offsetHeight;
    animate(`${link.code}-height`, [p], () => { li.style.height = `${height * p.x}px`; }, () => {
      li.remove();
      $("#empty").hidden = links.length > 0;
    });

    undoable.set(link.code, link);
    const short = link.short_url.replace(/^https?:\/\//, "");
    const result = await toast(`Deleted ${short}`, { action: "Undo", focus: keyboard, duration: keyboard ? 10_000 : 5000 });
    if (!undoable.delete(link.code)) return;
    if (result === "action") {
      putBack(link, keyboard);
    } else {
      if (keyboard) $("#yours-h").focus();
      const error = await sendDelete(link);
      if (error) { putBack(link); toast(`${short} wasn't deleted. ${error}`); }
    }
  }

  function putBack(link, focus = false) {
    mark(link, undefined);
    renderList();
    const row = list.querySelector(`[data-code="${CSS.escape(link.code)}"]`);
    if (!row) return;
    enter(row, "left");
    if (focus) $(".row-delete", row).focus();
  }

  // Returns what went wrong, or nothing.
  async function sendDelete(link) {
    const { ok, status, error } = await api(`/api/links/${encodeURIComponent(link.code)}`, {
      method: "DELETE", headers: { Authorization: `Bearer ${link.token}` },
    });
    if (!ok && status !== 404) return error;
    drop(link);
  }
  // Leaving during the undo window still deletes: the user already decided. There's no
  // time to see the answer, so the next visit asks once more.
  addEventListener("pagehide", () => {
    for (const link of undoable.values()) {
      fetch(`/api/links/${encodeURIComponent(link.code)}`, {
        method: "DELETE", headers: { Authorization: `Bearer ${link.token}` }, keepalive: true,
      }).catch(() => {});
    }
    undoable.clear();
  });
  for (const link of all) if (link.deleting && Date.now() - link.deleting > UNDO) sendDelete(link);

  // ---------- Live data ----------
  async function refreshCounts() {
    await Promise.all(links.slice(0, 12).map(async (link) => {
      const { ok, body } = await api(`/api/links/${encodeURIComponent(link.code)}/stats`);
      if (!ok) return;
      counts.set(link.code, body.total);
      const row = list.querySelector(`[data-code="${CSS.escape(link.code)}"]`);
      if (!row) return;
      $(".row-clicks b", row).textContent = fmt(body.total);
      $(".unit", row).textContent = clicks(body.total);
      $(".row-clicks", row).setAttribute("aria-label", `${fmt(body.total)} ${clicks(body.total)}. Stats for ${$(".row-short", row).textContent}`);
    }));
  }

  const live = $("#sys-live");
  function setLive(text, stale) { if (live.textContent !== text) live.textContent = text; live.classList.toggle("stale", stale); }

  async function refreshSystem() {
    const { ok, status, body: s } = await api("/api/system");
    if (!ok) { setLive(status === 503 ? "Redis isn't answering. Links still work" : "Not updating. Trying again…", true); return; }
    setLive("Live", false);
    $("#t-hit").textContent = s.cache_hit_rate == null ? "–" : `${Math.round(s.cache_hit_rate * 100)}%`;
    $("#t-lookups").textContent = fmt(s.lookups);
    $("#t-queue").textContent = fmt(s.queue_backlog);
    $("#t-counted").textContent = fmt(s.events_processed);
    $("#t-worker").textContent = s.worker_last_seen == null ? "the worker hasn't started yet"
      : s.worker_last_seen < 60 ? "by the background worker, now running" : `the worker was last seen ${ago(s.worker_last_seen)}`;
    $("#expiry").hidden = !s.link_days;
    $("#expiry").textContent = s.link_days ? `Links made here stop working after ${s.link_days} days.` : "";
    const meta = $("#sys-meta");
    meta.textContent = "";
    for (const [k, v] of [["Cache", s.cache], ["Database", s.database], ["Instance", s.instance]]) {
      const b = document.createElement("b");
      b.textContent = v;
      meta.append(`${meta.childNodes.length ? " · " : ""}${k} `, b);
    }
  }

  renderList();
  UI.poll(5000, refreshSystem, () => setLive("Paused. Move the mouse or tap to go on", true));
  UI.poll(10_000, refreshCounts);
})();
