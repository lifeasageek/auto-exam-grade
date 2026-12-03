// Review dashboard behaviour. No dependencies; works offline.
(() => {
  'use strict';
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const page = document.body.dataset.page;
  const readJSON = (id) => { const el = document.getElementById(id); return el ? JSON.parse(el.textContent) : null; };
  const R = readJSON('review-data');
  const S = readJSON('sheet-data');
  let WS = null; // students workspace controller, set below

  // ---------------------------------------------------------------- flash messages
  const flashEl = $('#flash');
  function showFlash(msg, kind = 'ok') {
    flashEl.textContent = msg;
    flashEl.className = 'flash-' + kind;
    flashEl.hidden = false;
    clearTimeout(showFlash.t);
    showFlash.t = setTimeout(() => { flashEl.hidden = true; }, kind === 'bad' ? 9000 : 3500);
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
  async function request(url, opts) {
    const r = await fetch(url, opts);
    let j = {};
    try { j = await r.json(); } catch (_) { /* not JSON */ }
    if (r.status === 401 || r.redirected) { location.reload(); throw new Error('Please log in again'); }
    if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : `Request failed (${r.status})`);
    return j;
  }
  const post = (url, body) => request(url, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}),
  });

  const pts = (v) => (Math.round(v * 100) / 100).toString();
  function describe(url, res) {
    const a = res.answer;
    if (url.endsWith('/add-to-key')) {
      return res.added
        ? `Added “${res.text}” to the Q${res.question} key. Regraded ${res.regraded} answers, ${res.changed} changed.`
        : `“${res.text}” is already accepted for Q${res.question}.`;
    }
    if (url.endsWith('/accept')) return res.changed ? `Accepted: ${pts(a.points)} / ${pts(a.max_points)}` : 'Already checked';
    if (url.endsWith('/text')) return `Regraded “${a.final_text || '(blank)'}”: ${pts(a.points)} / ${pts(a.max_points)}`;
    if (url.endsWith('/mark') || url.endsWith('/points')) return `Saved: ${pts(a.points)} / ${pts(a.max_points)}`;
    if (url.endsWith('/reset')) return 'Reset to the auto-grade';
    if (url.endsWith('/assign')) return res.student_id ? `Assigned to ${res.student_id}` : 'Sheet unassigned';
    if (url.endsWith('/confirm-match')) return 'Student match confirmed';
    if (url.endsWith('/reviewed')) return res.reviewed ? 'Sheet marked reviewed' : 'Sheet marked not reviewed';
    if (url.endsWith('/rotate')) return 'Page rotated';
    return 'Saved';
  }

  let busy = false;
  async function run(el, body) {
    if (busy) return;
    if (el.dataset.confirm && !window.confirm(el.dataset.confirm)) return;
    const url = el.dataset.post;
    const inWs = WS && el.closest('#ws-main');
    const card = el.closest('.card');
    busy = true;
    el.setAttribute('aria-busy', 'true');
    try {
      const res = await post(url, body);
      const msg = describe(url, res);
      const next = el.dataset.next;
      if (inWs) {
        await WS.refresh({ sidebar: 'sidebar' in el.dataset, afterCard: card ? card.dataset.aid : null });
        showFlash(msg);
      } else if (next && R && R[next]) {
        flashNext(msg);
        location.href = R[next];
        return;
      } else if ('reload' in el.dataset) {
        flashNext(msg);
        location.reload();
        return;
      } else {
        showFlash(msg);
      }
    } catch (err) {
      showFlash(err.message, 'bad');
    } finally {
      busy = false;
      if (el.isConnected) el.removeAttribute('aria-busy');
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

  // ---------------------------------------------------------------- keyboard helpers
  function press(sel, root = document) {
    const b = $(sel, root);
    if (b && !b.disabled) { b.click(); return true; }
    return false;
  }
  function focusField(sel, root = document) {
    const f = $(sel, root);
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
        const card = t.closest('.card');
        if (card) card.focus(); else t.blur();
        e.preventDefault();
      }
      return;
    }
    if ((e.code === 'Enter' || e.code === 'NumpadEnter') && t.matches && t.matches('button, a, summary')) return;
    let handled = false;
    if (page === 'review' && R) handled = reviewKey(e);
    else if (page === 'sheet') handled = sheetKey(e);
    else if (WS) handled = WS.key(e);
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

  // ---------------------------------------------------------------- sheet: link rows and regions
  function linkRegions(root, itemSel, onPick) {
    const regionsFor = (aid) => $$(`.region[data-aid="${aid}"]`, root);
    $$(itemSel, root).forEach((it) => {
      const on = () => regionsFor(it.dataset.aid).forEach((r) => r.classList.add('hl'));
      const off = () => regionsFor(it.dataset.aid).forEach((r) => r.classList.remove('hl'));
      it.addEventListener('mouseenter', on);
      it.addEventListener('mouseleave', off);
      it.addEventListener('focusin', on);
      it.addEventListener('focusout', off);
    });
    $$('.region', root).forEach((r) => r.addEventListener('click', (e) => {
      e.preventDefault();
      const it = $(`${itemSel}[data-aid="${r.dataset.aid}"]`, root);
      if (it) onPick(it);
    }));
  }
  if (page === 'sheet') {
    linkRegions(document, 'tr[data-aid]', (tr) => {
      tr.scrollIntoView({ block: 'center', behavior: 'smooth' });
      const input = tr.querySelector('input[name=text]');
      if (input) input.focus({ preventScroll: true });
    });
  }

  // ---------------------------------------------------------------- students workspace
  function initWorkspace() {
    const W = readJSON('ws-data');
    const list = $('#ws-list');
    const main = $('#ws-main');
    const search = $('#ws-search');
    const sortSel = $('#ws-sort');
    const count = $('#ws-count');
    const chips = $$('.chip[data-show]');
    let show = W.show || '';
    let current = W.key;
    let currentQuery = W.query;
    let loadSeq = 0;

    const rows = () => $$('.ws-row', list);
    const visible = () => rows().filter((r) => !r.hidden);
    const cards = () => $$('.card', main);
    const coll = new Intl.Collator('ko', { numeric: true, sensitivity: 'base' });

    function urlFor(query) {
      const p = new URLSearchParams(query || '');
      if (show) p.set('show', show);
      const qs = p.toString();
      return W.base + (qs ? '?' + qs : '');
    }

    function applyFilter() {
      const v = search.value.trim().toLowerCase();
      let n = 0;
      for (const r of rows()) {
        const ok = (!v || r.dataset.search.includes(v))
          && (!show || (show === 'typo' ? parseInt(r.dataset.typos, 10) > 0 : r.dataset.status === show));
        r.hidden = !ok;
        n += ok ? 1 : 0;
      }
      const grp = $('#ws-unmatched', list);
      if (grp) grp.hidden = !$$('.ws-row', grp).some((r) => !r.hidden);
      chips.forEach((c) => c.setAttribute('aria-pressed', String(c.dataset.show === show)));
      count.textContent = n === rows().length ? `${n} shown` : `${n} of ${rows().length} shown`;
    }

    function applySort() {
      const box = $('#ws-roster', list);
      if (!box) return;
      const by = sortSel.value;
      const rank = { check: 0, done: 1, missing: 2 };
      const items = $$('.ws-row', box);
      items.sort((a, b) => {
        if (by === 'name') return coll.compare(a.dataset.name, b.dataset.name);
        if (by === 'ident') return coll.compare(a.dataset.ident, b.dataset.ident);
        if (by === 'score') return parseFloat(b.dataset.score) - parseFloat(a.dataset.score);
        return (rank[a.dataset.status] - rank[b.dataset.status])
          || (parseInt(b.dataset.checks, 10) - parseInt(a.dataset.checks, 10))
          || coll.compare(a.dataset.ident, b.dataset.ident);
      });
      items.forEach((r) => box.appendChild(r));
    }

    function markSelected(scroll) {
      rows().forEach((r) => {
        const on = r.dataset.sel === current;
        if (on) r.setAttribute('aria-current', 'true'); else r.removeAttribute('aria-current');
        if (on && scroll) r.scrollIntoView({ block: 'nearest' });
      });
    }

    function setCounts(c) {
      if (!c) return;
      for (const [k, v] of Object.entries(c)) {
        const el = $(`[data-count="${k}"]`);
        if (el) el.textContent = v;
      }
    }

    function replaceRow(key, html) {
      if (!html) return;
      const old = rows().find((r) => r.dataset.sel === key);
      if (!old) return;
      const tmp = document.createElement('div');
      tmp.innerHTML = html.trim();
      const fresh = tmp.firstElementChild;
      fresh.hidden = old.hidden;
      old.replaceWith(fresh);
    }

    function focusCard(aid, preferOpenAfter) {
      const cs = cards();
      if (!cs.length) return;
      let target = null;
      if (aid != null) {
        const idx = cs.findIndex((c) => c.dataset.aid === String(aid));
        if (preferOpenAfter && idx >= 0) {
          target = cs.slice(idx + 1).find((c) => c.dataset.open === '1')
            || cs.find((c) => c.dataset.open === '1');
        }
        if (!target && idx >= 0) target = cs[idx];
      }
      if (!target) target = cs.find((c) => c.dataset.open === '1') || cs[0];
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: 'nearest' });
    }

    function wire() {
      linkRegions(main, '.card[data-aid]', (card) => {
        card.focus({ preventScroll: true });
        card.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      });
    }

    async function fetchWs(query, sidebar) {
      return request(`${W.ws}?${query}${sidebar ? '&sidebar=1' : ''}`, { headers: { Accept: 'application/json' } });
    }

    function render(j, { push, afterCard, keepScroll }) {
      const scrollTop = main.scrollTop;
      main.innerHTML = j.main;
      if (j.sidebar !== undefined) {
        const st = list.scrollTop;
        list.innerHTML = j.sidebar;
        applySort();
        applyFilter();
        list.scrollTop = st;
      } else {
        replaceRow(j.key, j.row);
      }
      current = j.key;
      currentQuery = j.query;
      setCounts(j.counts);
      markSelected(!keepScroll);
      document.title = j.title;
      const url = urlFor(j.query);
      if (push === true) history.pushState({ q: j.query }, '', url);
      else if (push === false) history.replaceState({ q: j.query }, '', url);
      wire();
      if (keepScroll) main.scrollTop = scrollTop;
      else main.scrollTop = 0;
      focusCard(afterCard, afterCard != null);
    }

    async function select(query, push = true) {
      const seq = ++loadSeq;
      main.setAttribute('aria-busy', 'true');
      try {
        const j = await fetchWs(query, false);
        if (seq !== loadSeq) return; // a newer selection won
        render(j, { push });
      } catch (err) {
        showFlash(err.message, 'bad');
      } finally {
        if (seq === loadSeq) main.removeAttribute('aria-busy');
      }
    }

    async function refresh({ sidebar = false, afterCard = null } = {}) {
      // a sheet stays the anchor (its student may change on assign); else the student
      const det = $('.ws-detail', main);
      const query = det && det.dataset.sub ? `s=${det.dataset.sub}` : currentQuery;
      const j = await fetchWs(query, sidebar);
      render(j, { push: sidebar ? false : null, afterCard, keepScroll: true });
    }

    function step(delta) {
      const vis = visible();
      if (!vis.length) return false;
      const idx = vis.findIndex((r) => r.dataset.sel === current);
      const next = idx < 0 ? vis[0] : vis[Math.min(vis.length - 1, Math.max(0, idx + delta))];
      if (next && next.dataset.sel !== current) select(next.dataset.query);
      return true;
    }

    function nextOpen() {
      const all = rows().filter((r) => parseInt(r.dataset.checks, 10) > 0);
      if (!all.length) { showFlash('No student has open checks'); return true; }
      const order = rows();
      const idx = order.findIndex((r) => r.dataset.sel === current);
      const next = order.slice(idx + 1).find((r) => parseInt(r.dataset.checks, 10) > 0) || all[0];
      if (next.hidden) { show = ''; search.value = ''; applyFilter(); }
      select(next.dataset.query);
      return true;
    }

    function activeCard() {
      const el = document.activeElement;
      return (el && el.closest && el.closest('#ws-main .card')) || null;
    }

    function moveCard(delta) {
      const cs = cards();
      if (!cs.length) return false;
      const cur = activeCard();
      const idx = cur ? cs.indexOf(cur) : -1;
      const target = cs[Math.min(cs.length - 1, Math.max(0, idx + delta))] || cs[0];
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      return true;
    }

    function key(e) {
      const card = activeCard();
      const onCard = card && document.activeElement === card;
      switch (e.code) {
        case 'KeyJ': case 'ArrowDown': return step(1);
        case 'KeyK': case 'ArrowUp': return step(-1);
        case 'KeyN': return nextOpen();
        case 'ArrowRight': return moveCard(1);
        case 'ArrowLeft': return moveCard(-1);
        case 'Tab': return onCard ? moveCard(e.shiftKey ? -1 : 1) : false;
        case 'Slash': search.focus(); search.select(); return true;
        case 'KeyM': return press('.ws-head [data-key=reviewed]', main);
        default: break;
      }
      if (!card) {
        if (['KeyA', 'KeyC', 'KeyW', 'KeyE', 'KeyP'].includes(e.code) && cards().length) {
          focusCard(null);
          return key(e);
        }
        return false;
      }
      switch (e.code) {
        case 'KeyA': case 'Enter': case 'NumpadEnter': return onCard ? press('[data-key=accept]', card) : false;
        case 'KeyC': return press('[data-key=correct]', card);
        case 'KeyW': return press('[data-key=wrong]', card);
        case 'Equal': case 'NumpadAdd': return press('[data-key=addkey]', card);
        case 'KeyR': return press('[data-key=reset]', card);
        case 'KeyE': return focusField('[data-field=text]', card);
        case 'KeyP': return focusField('[data-field=points]', card);
        default: return false;
      }
    }

    // sidebar clicks load in place (modified clicks still open a new tab)
    list.addEventListener('click', (e) => {
      const a = e.target.closest('.ws-row');
      if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault();
      select(a.dataset.query);
    });
    main.addEventListener('click', (e) => {
      const a = e.target.closest('a[data-ws-query]');
      if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault();
      select(a.dataset.wsQuery);
    });
    chips.forEach((c) => c.addEventListener('click', () => {
      show = c.dataset.show;
      applyFilter();
      history.replaceState({ q: currentQuery }, '', urlFor(currentQuery));
    }));
    search.addEventListener('input', applyFilter);
    search.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        const first = visible()[0];
        if (first) { select(first.dataset.query); search.blur(); }
        e.preventDefault();
      }
    });
    sortSel.addEventListener('change', applySort);
    window.addEventListener('popstate', (e) => {
      const p = new URLSearchParams(location.search);
      show = p.get('show') || '';
      p.delete('show');
      applyFilter();
      const q = (e.state && e.state.q) || p.toString();
      if (q) select(q, null);
    });

    history.replaceState({ q: currentQuery }, '', urlFor(currentQuery));
    applyFilter();
    markSelected(true);
    wire();
    focusCard(null);
    return { key, refresh, select };
  }
  if (page === 'students' && document.getElementById('ws-data')) WS = initWorkspace();
})();
