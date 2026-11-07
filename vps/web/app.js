// Small comforts on top of pages that work without it: a date picker for «дд.мм» fields,
// past events greyed out, actions without a full reload, closing «⋯» menus, «/» to start
// typing a new task.
// Served from our own origin only (CSP script-src 'self'); builds DOM with textContent.
"use strict";

(() => {
  const MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"];
  const DOW = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"];

  const today = () => { const d = new Date(); d.setHours(0, 0, 0, 0); return d; };
  const pad = (n) => String(n).padStart(2, "0");
  const addDays = (d, n) => { const r = new Date(d); r.setDate(r.getDate() + n); return r; };
  const same = (a, b) => a && b && a.getTime() === b.getTime();
  // The same rule as the server: this year for the current month and later, else next year.
  const guessYear = (month) => {
    const t = today();
    return month >= t.getMonth() ? t.getFullYear() : t.getFullYear() + 1;
  };
  const show = (d) => d.getFullYear() === guessYear(d.getMonth())
    ? `${pad(d.getDate())}.${pad(d.getMonth() + 1)}`
    : `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.${d.getFullYear()}`;

  function read(value) {
    const v = value.trim();
    let m = v.match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (m) return new Date(+m[1], +m[2] - 1, +m[3]);
    m = v.match(/^(\d{1,2})[./\-\s](\d{1,2})(?:[./\-\s](\d{2}|\d{4}))?$/);
    if (!m) return null;
    const month = +m[2] - 1;
    let year = m[3] ? +m[3] : guessYear(month);
    if (m[3] && m[3].length === 2) year += 2000;
    const d = new Date(year, month, +m[1]);
    return d.getMonth() === month ? d : null;
  }

  // The next Monday after today: «пн» in the picker means the coming week.
  const nextMonday = (t) => addDays(t, ((8 - t.getDay()) % 7) || 7);
  window.vbDates = { read, show, guessYear, nextMonday };  // for the tests in test_web.py

  // --- past events, by this device's clock ---------------------------------------------------
  // The server writes when each event ends (data-end); whether that has passed is the device's
  // call, so a phone in another zone or a page left open since the morning is still right.
  // A whole-day event ends with the next date, i.e. at local midnight.
  function endOf(value) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value || "");
    return m ? new Date(+m[1], +m[2] - 1, +m[3]).getTime() : Date.parse(value);
  }
  const isPast = (value, now) => endOf(value) <= now;  // NaN (unreadable) is never past
  function markPast(now = Date.now()) {
    document.querySelectorAll("[data-end]").forEach((e) => {
      e.classList.toggle("past", isPast(e.getAttribute("data-end"), now));
    });
  }
  window.vbEvents = { endOf, isPast, markPast };
  markPast();
  setInterval(() => markPast(), 60 * 1000);
  // Phones pause timers in the background: look again when the page is back on screen.
  document.addEventListener("visibilitychange", () => { if (!document.hidden) markPast(); });

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  // --- date picker ------------------------------------------------------------------------
  let picker = null;
  let target = null;
  let view = null;

  function close() {
    if (picker) picker.remove();
    picker = target = view = null;
  }

  function pick(d) {
    target.value = d ? show(d) : "";
    target.dispatchEvent(new Event("input", { bubbles: true }));
    const input = target;
    close();
    input.focus();
  }

  function draw() {
    const chosen = read(target.value);
    const t = today();
    picker.replaceChildren();
    const head = el("div", "ph");
    const prev = el("button", "", "‹");
    const next = el("button", "", "›");
    prev.type = next.type = "button";
    prev.setAttribute("aria-label", "Прошлый месяц");
    next.setAttribute("aria-label", "Следующий месяц");
    prev.onclick = () => { view = new Date(view.getFullYear(), view.getMonth() - 1, 1); draw(); };
    next.onclick = () => { view = new Date(view.getFullYear(), view.getMonth() + 1, 1); draw(); };
    head.append(prev, el("b", "", `${MONTHS[view.getMonth()]} ${view.getFullYear()}`), next);

    const grid = el("div", "pg");
    DOW.forEach((d) => grid.append(el("span", "pd", d)));
    const lead = (view.getDay() + 6) % 7;
    for (let i = 0; i < lead; i++) grid.append(el("span"));
    const days = new Date(view.getFullYear(), view.getMonth() + 1, 0).getDate();
    for (let n = 1; n <= days; n++) {
      const d = new Date(view.getFullYear(), view.getMonth(), n);
      const b = el("button", "", String(n));
      b.type = "button";
      if (same(d, t)) b.classList.add("cur");
      if (same(d, chosen)) b.classList.add("sel");
      if (d < t) b.classList.add("past");
      b.onclick = () => pick(d);
      grid.append(b);
    }

    const quick = el("div", "pq");
    const monday = nextMonday(t);
    [["сегодня", t], ["завтра", addDays(t, 1)], ["пн", monday], ["без срока", null]].forEach(([label, d]) => {
      const b = el("button", "", label);
      b.type = "button";
      b.onclick = () => pick(d);
      quick.append(b);
    });
    picker.append(head, grid, quick);
  }

  function open(input) {
    if (target === input) return;
    close();
    target = input;
    const chosen = read(input.value) || today();
    view = new Date(chosen.getFullYear(), chosen.getMonth(), 1);
    picker = el("div", "picker");
    picker.setAttribute("role", "dialog");
    picker.setAttribute("aria-label", "Выбор даты");
    picker.addEventListener("mousedown", (e) => e.preventDefault()); // keep the input focused
    document.body.append(picker);
    draw();
    const r = input.getBoundingClientRect();
    const room = window.scrollX + document.documentElement.clientWidth - picker.offsetWidth - 8;
    picker.style.left = `${Math.max(8, Math.min(r.left + window.scrollX, room))}px`;
    picker.style.top = `${r.bottom + window.scrollY + 8}px`;
  }

  document.addEventListener("focusin", (e) => {
    if (e.target.matches && e.target.matches("input.due")) open(e.target);
    else if (picker && !picker.contains(e.target)) close();
  });
  document.addEventListener("click", (e) => {
    if (e.target.matches && e.target.matches("input.due")) open(e.target);
    else if (picker && !picker.contains(e.target)) close();
    // one «⋯» menu at a time, closed by a click elsewhere
    document.querySelectorAll("details.more[open]").forEach((d) => {
      if (!d.contains(e.target)) d.removeAttribute("open");
    });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      close();
      document.querySelectorAll("details.more[open]").forEach((d) => d.removeAttribute("open"));
      return;
    }
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
    if (e.key === "/" && !typing) {
      const title = document.querySelector(".add .title");
      if (title) { e.preventDefault(); title.focus(); }
    }
  });
  window.addEventListener("resize", close);

  // --- actions without a full reload ---------------------------------------------------------
  function plainSubmit(form, submitter) {
    if (submitter && submitter.name) {  // form.submit() would drop the pressed button's value
      const keep = el("input");
      keep.type = "hidden";
      keep.name = submitter.name;
      keep.value = submitter.value;
      form.append(keep);
    }
    HTMLFormElement.prototype.submit.call(form);
  }

  document.addEventListener("submit", async (e) => {
    const form = e.target;
    if (!form.classList.contains("js") || !window.fetch) return;
    e.preventDefault();
    close();
    const wasAdd = form.classList.contains("add");
    const data = new FormData(form, e.submitter);
    form.classList.add("busy");
    try {
      const resp = await fetch(form.action, { method: "POST", body: data, credentials: "same-origin" });
      if (!resp.ok) throw new Error(String(resp.status));
      const doc = new DOMParser().parseFromString(await resp.text(), "text/html");
      const fresh = doc.querySelector("main");
      if (!fresh) throw new Error("no main");
      document.querySelector("main").replaceWith(fresh);
      markPast();
      if (resp.url && resp.url !== location.href) history.replaceState(null, "", resp.url);
      if (wasAdd && !fresh.querySelector(".error")) {
        const title = fresh.querySelector(".add .title");
        if (title) title.focus();
      }
    } catch {
      form.classList.remove("busy");
      plainSubmit(form, e.submitter);
    }
  });
})();
