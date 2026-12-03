// Review dashboard behaviour. No dependencies; works offline.
(() => {
  'use strict';
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const page = document.body.dataset.page;
  const readJSON = (id) => { const el = document.getElementById(id); return el ? JSON.parse(el.textContent) : null; };
  const R = readJSON('review-data');
  const S = readJSON('sheet-data');

  // ---------------------------------------------------------------- flash messages
  const flashEl = $('#flash');
  function showFlash(msg, kind = 'ok') {
    flashEl.textContent = msg;
    flashEl.className = 'flash-' + kind;
    flashEl.hidden = false;
    clearTimeout(showFlash.t);
    showFlash.t = setTimeout(() => { flashEl.hidden = true; }, kind === 'bad' ? 9000 : 4000);
  }
  function flashNext(msg, kind = 'ok') {
    sessionStorage.setItem('ag-flash', JSON.stringify({ msg, kind }));
  }
  const pending = sessionStorage.getItem('ag-flash');
  if (pending) {
    sessionStorage.removeItem('ag-flash');
    try { const f = JSON.parse(pending); showFlash(f.msg, f.kind); } catch (_) { /* ignore */ }
  }

  // ---------------------------------------------------------------- posting actions
  async function post(url, body) {
    const r = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    let j = {};
    try { j = await r.json(); } catch (_) { /* not JSON */ }
    if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : `Request failed (${r.status})`);
    return j;
  }

  const pts = (v) => (Math.round(v * 100) / 100).toString();
  function describe(url, res) {
    const a = res.answer;
    if (url.endsWith('/add-to-key')) {
      return res.added
        ? `Added “${res.text}” to the Q${res.question} key. Regraded ${res.regraded} answers, ${res.changed} changed.`
        : `“${res.text}” is already accepted for Q${res.question}.`;
    }
    if (url.endsWith('/accept')) return res.changed ? `Accepted: ${pts(a.points)} / ${pts(a.max_points)}` : 'Kept as is';
    if (url.endsWith('/text')) return `Regraded “${a.final_text || '(blank)'}”: ${pts(a.points)} / ${pts(a.max_points)}`;
    if (url.endsWith('/mark') || url.endsWith('/points')) return `Saved: ${pts(a.points)} / ${pts(a.max_points)}`;
    if (url.endsWith('/reset')) return 'Reset to the auto-grade';
    if (url.endsWith('/assign')) return res.student_id ? `Assigned to ${res.student_id}` : 'Sheet unassigned';
    if (url.endsWith('/reviewed')) return res.reviewed ? 'Sheet marked reviewed' : 'Sheet marked not reviewed';
    if (url.endsWith('/rotate')) return 'Page rotated';
    return 'Saved';
  }

  let busy = false;
  async function run(el, body) {
    if (busy) return;
    if (el.dataset.confirm && !window.confirm(el.dataset.confirm)) return;
    const url = el.dataset.post;
    busy = true;
    el.setAttribute('aria-busy', 'true');
    try {
      const res = await post(url, body);
      const msg = describe(url, res);
      const next = el.dataset.next;
      if (next && R && R[next]) {
        flashNext(msg);
        location.href = R[next];
      } else if ('reload' in el.dataset) {
        flashNext(msg);
        location.reload();
      } else {
        showFlash(msg);
        busy = false;
        el.removeAttribute('aria-busy');
      }
    } catch (err) {
      showFlash(err.message, 'bad');
      busy = false;
      el.removeAttribute('aria-busy');
    }
  }

  document.addEventListener('click', (e) => {
    const el = e.target.closest('button[data-post], a[data-post]');
    if (!el || el.disabled) return;
    e.preventDefault();
    run(el, el.dataset.body ? JSON.parse(el.dataset.body) : {});
  });

  document.addEventListener('submit', (e) => {
    const form = e.target.closest('form[data-post]');
    if (!form) return;
    e.preventDefault();
    run(form, Object.fromEntries(new FormData(form).entries()));
  });

  // ---------------------------------------------------------------- keyboard
  function press(sel) {
    const b = $(sel);
    if (b && !b.disabled) { b.click(); return true; }
    return false;
  }
  function focusField(sel) {
    const f = $(sel);
    if (!f) return false;
    f.focus();
    if (f.select) f.select();
    return true;
  }
  function go(sel) {
    const a = $(sel);
    if (a) { location.href = a.href; return true; }
    return false;
  }

  function reviewKey(e) {
    // e.code, not e.key: shortcuts keep working while a Korean IME is active
    switch (e.code) {
      case 'KeyA': case 'Enter': case 'NumpadEnter': return press('[data-key=accept]');
      case 'KeyC': return press('[data-key=correct]');
      case 'KeyW': return press('[data-key=wrong]');
      case 'Equal': case 'NumpadAdd': return press('[data-key=addkey]');
      case 'KeyR': return press('[data-key=reset]');
      case 'KeyE': return focusField('#text-input');
      case 'KeyP': return focusField('#points-input');
      case 'KeyJ': case 'ArrowRight': return go('#next');
      case 'KeyK': case 'ArrowLeft': return go('#prev');
      case 'KeyF': return toggleFull();
      case 'KeyQ': { const d = $('#prompt'); if (d) { d.open = !d.open; return true; } return false; }
      case 'KeyO': location.href = R.sheet; return true;
      default: return false;
    }
  }

  function sheetKey(e) {
    switch (e.code) {
      case 'KeyJ': if (S && S.next) { location.href = S.next; return true; } return false;
      case 'KeyK': if (S && S.prev) { location.href = S.prev; return true; } return false;
      case 'KeyM': return press('[data-key=reviewed]');
      default: return false;
    }
  }

  document.addEventListener('keydown', (e) => {
    if (e.isComposing || e.metaKey || e.ctrlKey || e.altKey) return;
    const t = e.target;
    if (t.matches && t.matches('input, textarea, select, [contenteditable]')) {
      if (e.key === 'Escape') {
        if ('defaultValue' in t) t.value = t.defaultValue;
        t.blur();
        e.preventDefault();
      }
      return;
    }
    if ((e.code === 'Enter' || e.code === 'NumpadEnter') && t.matches && t.matches('button, a, summary')) return;
    if (e.code === 'Slash' && page === 'students') { focusField('#st-filter'); e.preventDefault(); return; }
    let handled = false;
    if (page === 'review' && R) handled = reviewKey(e);
    else if (page === 'sheet') handled = sheetKey(e);
    if (handled) e.preventDefault();
  });

  // ---------------------------------------------------------------- review: full page toggle
  function toggleFull() {
    const p = $('#paper');
    const btn = $('#toggle-full');
    if (!p) return false;
    const full = p.dataset.full !== '1';
    p.dataset.full = full ? '1' : '0';
    if (btn) btn.setAttribute('aria-pressed', String(full));
    sessionStorage.setItem('ag-full', full ? '1' : '0');
    return true;
  }
  if (page === 'review') {
    const btn = $('#toggle-full');
    if (btn) btn.addEventListener('click', toggleFull);
    if (sessionStorage.getItem('ag-full') === '1' && $('#paper')) toggleFull();
  }

  // ---------------------------------------------------------------- students: filter and sort
  function initStudents() {
    const table = $('#roster');
    if (!table) return;
    const tbody = table.tBodies[0];
    const rows = [...tbody.rows];
    const q = $('#st-filter');
    const chips = $$('.chip[data-show]');
    const count = $('#st-count');
    let show = new URLSearchParams(location.search).get('show') || '';
    function apply() {
      const v = q.value.trim().toLowerCase();
      let n = 0;
      for (const r of rows) {
        const ok = (!v || r.dataset.search.toLowerCase().includes(v)) && (!show || r.dataset.status === show);
        r.hidden = !ok;
        n += ok ? 1 : 0;
      }
      chips.forEach((c) => c.setAttribute('aria-pressed', String(c.dataset.show === show)));
      count.textContent = `${n} of ${rows.length} shown`;
    }
    chips.forEach((c) => c.addEventListener('click', () => {
      show = c.dataset.show;
      const u = new URL(location.href);
      u.search = show ? `?show=${encodeURIComponent(show)}` : '';
      history.replaceState(null, '', u);
      apply();
    }));
    q.addEventListener('input', apply);
    apply();
    const coll = new Intl.Collator('ko', { numeric: true, sensitivity: 'base' });
    $$('th[data-sort] button', table).forEach((btn) => btn.addEventListener('click', () => {
      const th = btn.parentElement;
      const idx = th.cellIndex;
      const num = th.dataset.sort === 'num';
      const dir = th.getAttribute('aria-sort') === 'ascending' ? -1 : 1;
      $$('th', table).forEach((h) => h.removeAttribute('aria-sort'));
      th.setAttribute('aria-sort', dir === 1 ? 'ascending' : 'descending');
      rows.sort((a, b) => {
        const x = a.cells[idx].dataset.v || '';
        const y = b.cells[idx].dataset.v || '';
        return dir * (num ? (parseFloat(x) - parseFloat(y)) : coll.compare(x, y));
      });
      rows.forEach((r) => tbody.appendChild(r));
    }));
  }
  if (page === 'students') initStudents();

  // ---------------------------------------------------------------- sheet: link rows and regions
  if (page === 'sheet') {
    const regionFor = (aid) => $$(`.region[data-aid="${aid}"]`);
    $$('tr[data-aid]').forEach((tr) => {
      const on = () => regionFor(tr.dataset.aid).forEach((r) => r.classList.add('hl'));
      const off = () => regionFor(tr.dataset.aid).forEach((r) => r.classList.remove('hl'));
      tr.addEventListener('mouseenter', on);
      tr.addEventListener('mouseleave', off);
      tr.addEventListener('focusin', on);
      tr.addEventListener('focusout', off);
    });
    $$('.region').forEach((r) => r.addEventListener('click', (e) => {
      e.preventDefault();
      const tr = $(`tr[data-aid="${r.dataset.aid}"]`);
      if (!tr) return;
      tr.scrollIntoView({ block: 'center', behavior: 'smooth' });
      const input = tr.querySelector('input[name=text]');
      if (input) input.focus({ preventScroll: true });
    }));
  }
})();
