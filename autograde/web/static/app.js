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

  // "Set points" only lights up once the points differ from the current score
  document.addEventListener('input', (e) => {
    const inp = e.target.closest('form[data-post] input[name=points]');
    if (!inp) return;
    const btn = inp.form.querySelector('button[type=submit]');
    if (btn) btn.disabled = inp.value === '' || Number(inp.value) === Number(inp.defaultValue);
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
      case 'Enter': case 'NumpadEnter': return press('[data-suggested]');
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
    if (document.querySelector('dialog[open]')) return; // a modal owns the keyboard; Escape closes it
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
        case 'BracketLeft': return press('.dateswitch a[data-date-link][aria-label^="Previous"]');
        case 'BracketRight': return press('.dateswitch a[data-date-link][aria-label^="Next"]');
        default: break;
      }
      if (!card) {
        if (['KeyC', 'KeyW', 'KeyE', 'KeyP'].includes(e.code) && cards().length) {
          focusCard(null);
          return key(e);
        }
        return false;
      }
      switch (e.code) {
        case 'Enter': case 'NumpadEnter': return onCard ? press('[data-suggested]', card) : false;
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
    if (W.note) showFlash(W.note, 'bad');
    return { key, refresh, select, current: () => current };
  }
  if (page === 'students' && document.getElementById('ws-data')) WS = initWorkspace();

  // ---------------------------------------------------------------- regrade all / re-read PDF / course sync
  // One job runs at a time on the server: an exam re-read, or a course job (sync, date detection).
  // job-data: {key, mode: "exam" | "course", urls, state, max_mb, exam?, course?, session?}
  function initJobs() {
    const J = readJSON('job-data');
    if (!J) return;
    const onCourse = page === 'course';
    const bar = $('#jobbar');
    const msg = $('.jobbar-msg', bar);
    const prog = $('.jobbar-progress', bar);
    const reload = $('.jobbar-reload', bar);
    const closeBtn = $('.jobbar-close', bar);
    const dialog = $('#reread-dialog');
    const form = $('#reread-form');
    const errEl = form ? $('.dialog-error', form) : null;
    const upDialog = $('#upload-dialog');
    const upForm = $('#upload-form');
    const upErr = upForm ? $('.dialog-error', upForm) : null;
    const PHASE = { ingest: 'rendering pages', read: 'reading sheets with Claude', save: 'saving results' };
    const UNIT = { ingest: 'pages', read: 'sheets', save: 'sheets' };
    const dismissKey = 'ag-job-dismissed:' + J.key;
    let timer = null;
    let sawRunning = false;
    let last = null; // the job state shown last

    const num = (v) => (typeof v === 'number' ? v : 0);
    const plural = (k, one, many) => `${k} ${k === 1 ? one : (many || one + 's')}`;
    const cap = (s) => (s ? s[0].toUpperCase() + s.slice(1) : s);
    const isBusy = () => Boolean(last && (last.state === 'running' || last.busy));
    // data-uptodate: "Sync all" with nothing to do stays disabled whatever the job state
    const setDisabled = (on) => $$('[data-job], select[data-assign], [data-assign-pdf]').forEach((b) => {
      b.disabled = on || b.hasAttribute('data-uptodate');
    });

    function doneText(job) {
      if (job.kind === 'sync' || job.kind === 'detect') {
        const lines = (job.stats && job.stats.summary) || [];
        const what = job.kind === 'sync' ? (job.force ? 'Re-read finished' : 'Sync finished') : 'Dates checked';
        return `${what}: ${lines.join(' · ') || 'nothing to do.'}`;
      }
      const s = job.stats || {};
      let t = `Re-read ${plural(num(s.sheets), 'sheet')}: ${plural(num(s.carried), 'correction')} kept, `
        + `${num(s.reopened)} sent back to review, ${num(s.dropped)} dropped.`;
      if (num(s.unmatched)) t += ` ${plural(num(s.unmatched), 'sheet')} matched no student.`;
      return t;
    }

    function coursePhaseText(job) {
      const p = String(job.phase || '');
      if (!p || p === 'starting') return 'starting';
      return p.replace(/^detect\s+(.+)$/, 'finding the date of $1')
        .replace(/: ?ingest$/, ': rendering pages')
        .replace(/: ?read$/, ': reading sheets with Claude')
        .replace(/: ?save$/, ': saving results');
    }

    function runningText(job) {
      if (job.kind === 'sync' || job.kind === 'detect') {
        const count = job.total ? ` (${job.done}/${job.total})` : '';
        const what = job.kind === 'sync'
          ? `${job.force ? 'Re-reading' : 'Syncing'} ${job.course}${job.sessions && job.sessions.length ? ` (${job.sessions.join(', ')})` : ''}`
          : `Finding the dates of the PDFs in ${job.course}`;
        return `${what}: ${coursePhaseText(job)}${count}. This can take a few minutes.`;
      }
      const unit = UNIT[job.phase] || 'items';
      const count = job.total ? ` (${job.phase === 'read' ? 'read ' : ''}${job.done}/${job.total} ${unit})` : '';
      return `Re-reading the PDF: ${PHASE[job.phase] || 'working'}${count}. This takes a few minutes.`;
    }

    function reloadUrl() {
      // sheet ids may change in a re-read: keep a student selection, drop a sheet one
      const u = new URL(location.href);
      u.searchParams.delete('s');
      return u.toString();
    }

    function show(job) {
      last = job;
      const running = job.state === 'running';
      const other = !running && job.busy;
      setDisabled(running || Boolean(other));
      reload.hidden = true;
      closeBtn.hidden = true;
      prog.hidden = true;
      bar.className = 'jobbar';
      if (running) {
        sawRunning = true;
        msg.textContent = runningText(job);
        if (job.total) {
          prog.hidden = false;
          prog.firstElementChild.style.width = `${Math.min(100, (100 * job.done) / job.total)}%`;
        }
        bar.classList.add('jb-running');
        bar.hidden = false;
        return;
      }
      if (other) {
        msg.textContent = `${cap(job.busy)} is running. Regrade, re-read and sync are available when it finishes.`;
        bar.classList.add('jb-wait');
        bar.hidden = false;
        return;
      }
      const finished = job.finished ? Date.parse(job.finished) : 0;
      const recent = finished && Date.now() - finished < 6 * 3600 * 1000;
      if ((job.state === 'done' || job.state === 'failed') && recent
          && localStorage.getItem(dismissKey) !== job.started) {
        if (job.state === 'done') {
          msg.textContent = doneText(job);
          bar.classList.add('jb-done');
          if (sawRunning && !onCourse) { reload.href = reloadUrl(); reload.hidden = false; }
        } else {
          const what = { sync: job.force ? 'Re-read' : 'Sync', detect: 'Finding the dates' }[job.kind] || 'Re-read';
          msg.textContent = `${what} failed: ${job.error || 'unknown error'}`;
          bar.classList.add('jb-failed');
        }
        closeBtn.hidden = false;
        bar.hidden = false;
        return;
      }
      bar.hidden = true;
    }

    async function refreshBody() {
      const box = $('#course-body');
      if (!box || !J.urls.body) return;
      try {
        const j = await request(J.urls.body, { headers: { Accept: 'application/json' } });
        box.innerHTML = j.html;
        if (j.state) last = j.state;
        setDisabled(isBusy());
        document.dispatchEvent(new CustomEvent('ag:body')); // e.g. the gradebook re-applies its sort
      } catch (err) {
        showFlash(err.message, 'bad');
      }
    }

    async function poll() {
      clearTimeout(timer);
      let job;
      try {
        job = await request(J.urls.job, { headers: { Accept: 'application/json' } });
      } catch (_) {
        timer = setTimeout(poll, 10000); // server restarting or offline: keep trying, slower
        return;
      }
      const wasRunning = sawRunning && last && last.state === 'running';
      show(job);
      if (job.state === 'running' || job.busy) {
        timer = setTimeout(poll, 3000);
      } else if (wasRunning && onCourse) {
        refreshBody(); // the course table shows the new state in place
      } else if (wasRunning && job.state === 'done' && !WS) {
        location.href = reloadUrl(); // the overview has nothing to lose: refresh it once
      }
    }

    function started(job, text) {
      show(job);
      showFlash(text);
      clearTimeout(timer);
      timer = setTimeout(poll, 1500);
    }

    async function regrade(btn) {
      btn.setAttribute('aria-busy', 'true');
      try {
        const r = await post(J.urls.regrade);
        const text = `Regraded ${plural(r.regraded, 'answer')}: ${r.changed} changed`;
        if (WS && $('#ws-main .ws-detail')) {
          await WS.refresh({ sidebar: true });
          showFlash(text);
        } else {
          flashNext(text);
          location.reload();
        }
      } catch (err) {
        showFlash(err.message, 'bad');
      } finally {
        btn.removeAttribute('aria-busy');
      }
    }

    async function courseAction(btn, url, body, text) {
      btn.setAttribute('aria-busy', 'true');
      try {
        const r = await post(url, body);
        started(r.job, text);
      } catch (err) {
        showFlash(err.message, 'bad');
      } finally {
        if (btn.isConnected) btn.removeAttribute('aria-busy');
      }
    }

    async function assign(el, pdf, session) {
      el.setAttribute('aria-busy', 'true');
      try {
        await post(J.urls.assign, { pdf, session: session || null });
        showFlash(session ? `${pdf} is now ${session}. Press Sync to grade it.` : `${pdf} has no date now`);
        await refreshBody();
      } catch (err) {
        showFlash(err.message, 'bad');
        if (el.tagName === 'SELECT') el.value = el.querySelector('option[selected]') ? el.querySelector('option[selected]').value : '';
      } finally {
        if (el.isConnected) el.removeAttribute('aria-busy');
      }
    }

    function tooBig(file, errBox) {
      if (file && file.size > J.max_mb * 1024 * 1024) {
        errBox.textContent = `That file is larger than ${J.max_mb} MB.`;
        errBox.hidden = false;
        return true;
      }
      return false;
    }

    // course exams: "again" re-reads the same PDF (force); "replace" / "add" upload a file
    const modes = form && 'modes' in form.dataset;
    const syncMode = () => {
      if (!modes) return;
      const again = form.elements.mode.value === 'again';
      form.elements.pdf.disabled = again;
      $('[data-file-field]', form).classList.toggle('is-off', again);
    };
    if (form) {
      if (modes) $$('input[name=mode]', form).forEach((r) => r.addEventListener('change', syncMode));
      form.addEventListener('submit', async (e) => {
        e.preventDefault();
        const submit = $('button[type=submit]', form);
        const mode = modes ? form.elements.mode.value : '';
        const file = mode === 'again' ? null : form.elements.pdf.files[0];
        const fd = new FormData();
        if (modes && mode !== 'again' && !file) { errEl.textContent = 'Choose a PDF file.'; errEl.hidden = false; return; }
        if (tooBig(file, errEl)) return;
        if (file) fd.append('pdf', file);
        if (modes) {
          if (mode === 'again') fd.append('force', '1');
          else fd.append('replace', mode === 'replace' ? '1' : '0');
        } else if (form.elements.replace) fd.append('replace', form.elements.replace.value);
        errEl.hidden = true;
        const label = submit.textContent;
        submit.textContent = file ? 'Uploading…' : 'Starting…';
        submit.setAttribute('aria-busy', 'true');
        try {
          const r = await request(J.urls.reread, { method: 'POST', body: fd });
          dialog.close();
          started(r.job, J.mode === 'course' && r.saved ? `Saved ${r.saved}; re-read started` : 'Re-read started');
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
        } finally {
          submit.removeAttribute('aria-busy');
          submit.textContent = label;
        }
      });
      $('[data-close]', form).addEventListener('click', () => dialog.close());
    }

    if (upForm) {
      const syncReplace = () => {
        const dated = Boolean(upForm.elements.session.value);
        $$('input[name=replace]', upForm).forEach((r) => { r.disabled = !dated; });
        if (!dated) upForm.elements.replace.value = '0';
      };
      upForm.elements.session.addEventListener('change', syncReplace);
      upForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        const submit = $('button[type=submit]', upForm);
        const file = upForm.elements.pdf.files[0];
        if (!file) { upErr.textContent = 'Choose a PDF file.'; upErr.hidden = false; return; }
        if (tooBig(file, upErr)) return;
        const fd = new FormData();
        fd.append('pdf', file);
        fd.append('session', upForm.elements.session.value);
        fd.append('replace', upForm.elements.replace.value || '0');
        fd.append('sync', upForm.elements.sync.checked ? '1' : '0');
        upErr.hidden = true;
        const label = submit.textContent;
        submit.textContent = 'Uploading…';
        submit.setAttribute('aria-busy', 'true');
        try {
          const r = await request(J.urls.upload, { method: 'POST', body: fd });
          upDialog.close();
          const where = r.session ? ` for ${r.session}` : '';
          if (r.job) started(r.job, `Saved ${r.saved}${where}; sync started`);
          else showFlash(`Saved ${r.saved}${where} into pdf/. Press Sync to grade it.`);
          await refreshBody();
        } catch (err) {
          upErr.textContent = err.message;
          upErr.hidden = false;
        } finally {
          submit.removeAttribute('aria-busy');
          submit.textContent = label;
        }
      });
      $('[data-close]', upForm).addEventListener('click', () => upDialog.close());
      upForm._sync = syncReplace;
    }

    closeBtn.addEventListener('click', () => {
      if (last && last.started) localStorage.setItem(dismissKey, last.started);
      bar.hidden = true;
    });
    document.addEventListener('click', (e) => {
      const a = e.target.closest('button[data-assign-pdf]');
      if (a && !a.disabled) { assign(a, a.dataset.assignPdf, a.dataset.assignSession); return; }
      const b = e.target.closest('button[data-job]');
      if (!b || b.disabled) return;
      const kind = b.dataset.job;
      if (kind === 'regrade') {
        regrade(b);
      } else if (kind === 'reread' && dialog) {
        errEl.hidden = true;
        form.reset();
        syncMode();
        dialog.showModal();
      } else if (kind === 'sync') {
        const day = b.dataset.courseSync;
        const what = day ? `${b.textContent.trim().replace(/^⟳\s*/, '')} (${day})` : 'Sync';
        courseAction(b, J.urls.sync, day ? { sessions: [day] } : {}, `${what} started`);
      } else if (kind === 'detect') {
        courseAction(b, J.urls.detect, {}, 'Finding the dates of the PDFs');
      } else if (kind === 'upload' && upDialog) {
        upErr.hidden = true;
        upForm.reset();
        upForm._sync();
        upDialog.showModal();
      }
    });
    document.addEventListener('change', (e) => {
      const sel = e.target.closest('select[data-assign]');
      if (sel && !sel.disabled) assign(sel, sel.dataset.assign, sel.value);
    });

    show(J.state);
    if (J.state.state === 'running' || J.state.busy) timer = setTimeout(poll, 3000);
  }

  // ---------------------------------------------------------------- date switcher (course exams)
  // Moves to the same student on another quiz date of the course.
  function dateUrl(href) {
    const u = new URL(href, location.href);
    const cur = WS ? WS.current() : '';
    if (cur && cur.startsWith('st:')) u.searchParams.set('sid', cur.slice(3));
    const showP = new URLSearchParams(location.search).get('show');
    if (showP) u.searchParams.set('show', showP);
    return u.toString();
  }
  document.addEventListener('click', (e) => {
    const a = e.target.closest('a[data-date-link]');
    if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    location.href = dateUrl(a.getAttribute('href'));
  });
  const dateSel = $('#date-select');
  if (dateSel) dateSel.addEventListener('change', () => { location.href = dateUrl(dateSel.value); });
  initJobs();

  // ---------------------------------------------------------------- course gradebook (Students tab)
  // Sorting, search and the open/missing filter run here; their state is kept in the URL hash
  // (#sort=total&dir=desc&q=kim&show=open) so a reload keeps it. The table may be re-rendered in
  // place after a sync (event "ag:body"): everything is looked up again on each apply.
  function initGradebook() {
    const coll = new Intl.Collator('ko', { numeric: true, sensitivity: 'base' });
    const st = { sort: '', dir: 'asc', q: '', show: '' };
    const fromHash = () => {
      const p = new URLSearchParams(location.hash.slice(1));
      st.sort = p.get('sort') || '';
      st.dir = p.get('dir') === 'desc' ? 'desc' : 'asc';
      st.q = p.get('q') || '';
      st.show = ['open', 'missing'].includes(p.get('show')) ? p.get('show') : '';
    };
    const toHash = () => {
      const p = new URLSearchParams();
      if (st.sort) { p.set('sort', st.sort); p.set('dir', st.dir); }
      if (st.q) p.set('q', st.q);
      if (st.show) p.set('show', st.show);
      const h = p.toString();
      history.replaceState(history.state, '', location.pathname + location.search + (h ? '#' + h : ''));
    };
    const val = (row, k) => {
      const el = row.querySelector(`[data-k="${k}"]`);
      return el ? el.dataset.v : '';
    };

    function apply() {
      const table = $('#gradebook');
      if (!table) return;
      const body = table.tBodies[0];
      const rows = $$('tr.gb-row', body);
      // sort: empty values (no sheet) always last; ties keep the list order
      const btn = st.sort ? $(`[data-gb-sort="${st.sort}"]`, table) : null;
      const numeric = btn && 'gbNum' in btn.dataset;
      const sign = st.dir === 'desc' ? -1 : 1;
      rows.sort((a, b) => {
        if (btn) {
          const va = val(a, st.sort);
          const vb = val(b, st.sort);
          if (va === '' && vb !== '') return 1;
          if (vb === '' && va !== '') return -1;
          if (va !== '' && vb !== '') {
            const c = numeric ? parseFloat(va) - parseFloat(vb) : coll.compare(va, vb);
            if (c) return sign * c;
          }
        }
        return parseInt(a.dataset.i, 10) - parseInt(b.dataset.i, 10);
      });
      rows.forEach((r) => body.appendChild(r));
      $$('th[aria-sort]', table).forEach((th) => th.removeAttribute('aria-sort'));
      $$('[data-gb-sort]', table).forEach((b) => { b.dataset.dir = b === btn ? st.dir : ''; });
      if (btn) btn.closest('th').setAttribute('aria-sort', st.dir === 'desc' ? 'descending' : 'ascending');
      // filter
      const q = st.q.trim().toLowerCase();
      let n = 0;
      rows.forEach((r) => {
        const ok = (!q || r.dataset.search.includes(q))
          && (st.show !== 'open' || parseInt(r.dataset.open, 10) > 0)
          && (st.show !== 'missing' || parseInt(r.dataset.missing, 10) > 0);
        r.hidden = !ok;
        n += ok ? 1 : 0;
      });
      const search = $('#gb-search');
      if (search && search.value !== st.q) search.value = st.q;
      $$('[data-gb-show]').forEach((c) => c.setAttribute('aria-pressed', String(c.dataset.gbShow === st.show)));
      const count = $('#gb-count');
      if (count) count.textContent = n === rows.length ? `${n} students` : `${n} of ${rows.length} students`;
      const none = $('#gb-none');
      if (none) none.hidden = n > 0 || !rows.length;
    }

    document.addEventListener('click', (e) => {
      const b = e.target.closest('[data-gb-sort]');
      if (b) {
        const k = b.dataset.gbSort;
        if (st.sort === k) st.dir = st.dir === 'asc' ? 'desc' : 'asc';
        else { st.sort = k; st.dir = 'gbNum' in b.dataset ? 'desc' : 'asc'; } // scores: high first
        toHash();
        apply();
        return;
      }
      const c = e.target.closest('[data-gb-show]');
      if (c) { st.show = c.dataset.gbShow; toHash(); apply(); }
    });
    document.addEventListener('input', (e) => {
      if (e.target.id !== 'gb-search') return;
      st.q = e.target.value;
      toHash();
      apply();
    });
    document.addEventListener('keydown', (e) => {
      if (e.code === 'Slash' && !e.isComposing && !(e.target.matches && e.target.matches('input, textarea, select'))) {
        const s = $('#gb-search');
        if (s) { s.focus(); s.select(); e.preventDefault(); }
      }
    });
    window.addEventListener('hashchange', () => { fromHash(); apply(); });
    document.addEventListener('ag:body', apply);
    fromHash();
    apply();
  }
  if (page === 'course') initGradebook();

  // ---------------------------------------------------------------- course PDF pages tab
  // Tiles carry everything the viewer shows (data-*). The viewer steps through the tiles of one
  // PDF (section[data-pp-pdf]) in page order; #p=<exam>:<pdf>:<page> opens it at that page.
  function initPdfPages() {
    let tiles = [];
    let at = -1;
    let pdfKey = '';
    const dlg = () => $('#pp-viewer');
    const v = (name) => $(`[data-v="${name}"]`, dlg());

    function show(i) {
      if (i < 0 || i >= tiles.length) return;
      at = i;
      const b = tiles[i];
      const d = b.dataset;
      const pdf = pdfKey.split(':').slice(1).join(':');
      v('pdf').textContent = pdf;
      v('page').textContent = d.ppPage;
      v('count').textContent = $$('[data-pp-page]', b.closest('[data-pp-pdf]')).slice(-1)[0].dataset.ppPage;
      const badge = v('badge');
      badge.textContent = d.statusText || '';
      badge.className = 'pp-badge' + (d.status && d.status !== 'ok' ? ` pp-b-${d.status}` : '');
      v('who').textContent = d.who || (d.status === 'ok' ? '' : (d.header ? `read: “${d.header}”` : ''));
      v('why').textContent = d.reasons ? `${d.statusText}: ${d.reasons}` : '';
      v('open').href = d.sheetUrl;
      v('open').textContent = d.status === 'nostudent' ? 'Assign student' : 'Open sheet';
      const img = v('img');
      img.src = `${d.src}?w=1400`;
      img.alt = `Page ${d.ppPage} of ${pdf}`;
      $$('[data-pp-step]', dlg()).forEach((s) => { s.disabled = !tiles[i + parseInt(s.dataset.ppStep, 10)]; });
      // nearby pages, so a page can be read in its place in the PDF
      const strip = $('.pp-v-strip', dlg());
      strip.textContent = '';
      for (let k = Math.max(0, i - 3); k <= Math.min(tiles.length - 1, i + 3); k++) {
        const t = tiles[k].dataset;
        const li = document.createElement('li');
        li.className = `pp-st-${t.status}`;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.dataset.ppGo = String(k);
        if (k === i) btn.setAttribute('aria-current', 'true');
        btn.title = `Page ${t.ppPage}${t.statusText ? ' · ' + t.statusText : ''}${t.who ? ' · ' + t.who : ''}`;
        const im = document.createElement('img');
        im.src = `${t.src}?w=120`;
        im.alt = '';
        const cap = document.createElement('span');
        cap.textContent = `p. ${t.ppPage}`;
        btn.append(im, cap);
        li.append(btn);
        strip.append(li);
      }
      history.replaceState(history.state, '', `${location.pathname}${location.search}#p=${encodeURIComponent(pdfKey)}:${d.ppPage}`);
    }

    function open(key, page) {
      const sec = $$('[data-pp-pdf]').find((s) => s.dataset.ppPdf === key);
      if (!sec || !dlg()) return false;
      pdfKey = key;
      tiles = $$('[data-pp-page]', sec);
      const i = tiles.findIndex((t) => t.dataset.ppPage === String(page));
      if (i < 0) return false;
      if (!dlg().open) dlg().showModal();
      show(i);
      return true;
    }

    document.addEventListener('click', (e) => {
      const t = e.target.closest('[data-pp-page]');
      if (t) { open(t.closest('[data-pp-pdf]').dataset.ppPdf, t.dataset.ppPage); return; }
      const o = e.target.closest('[data-pp-open]');
      if (o) {
        const parts = o.dataset.ppOpen.split(':');
        open(parts.slice(0, -1).join(':'), parts[parts.length - 1]);
        return;
      }
      const s = e.target.closest('[data-pp-step]');
      if (s) { show(at + parseInt(s.dataset.ppStep, 10)); return; }
      const g = e.target.closest('[data-pp-go]');
      if (g) { show(parseInt(g.dataset.ppGo, 10)); return; }
      if (e.target.closest('#pp-viewer [data-close]')) { dlg().close(); return; }
      if (e.target === dlg()) dlg().close(); // backdrop click
      const c = e.target.closest('[data-pp-show]');
      if (c) {
        $$('[data-pp-show]').forEach((x) => x.setAttribute('aria-pressed', String(x === c)));
        const body = $('#course-body');
        if (body) body.classList.toggle('pp-only-issues', c.dataset.ppShow === 'issues');
      }
    });
    document.addEventListener('keydown', (e) => {
      const d = dlg();
      if (!d || !d.open) return;
      if (e.key === 'ArrowLeft') { show(at - 1); e.preventDefault(); }
      else if (e.key === 'ArrowRight') { show(at + 1); e.preventDefault(); }
    });
    document.addEventListener('close', (e) => {
      if (e.target === dlg()) history.replaceState(history.state, '', location.pathname + location.search);
    }, true);
    const fromHash = () => {
      const m = /^#p=(.+):(\d+)$/.exec(location.hash);
      if (m) open(decodeURIComponent(m[1]), m[2]);
    };
    window.addEventListener('hashchange', fromHash);
    fromHash();
  }
  if (page === 'course') initPdfPages();

  // ---------------------------------------------------------------- course Answers tab
  // Group buttons mark every answer of a group, or add its text to the key; then the tab is
  // re-rendered in place (scroll kept). The filter (#show=notcorrect|close) survives that.
  function initAnswers() {
    let show = '';
    const applyShow = () => {
      const body = $('#course-body');
      if (!body) return;
      body.classList.toggle('ab-show-notcorrect', show === 'notcorrect');
      body.classList.toggle('ab-show-close', show === 'close');
      $$('[data-ab-show]').forEach((c) => c.setAttribute('aria-pressed', String(c.dataset.abShow === show)));
    };
    const m = /(?:^#|&)show=(notcorrect|close)\b/.exec(location.hash);
    if (m) show = m[1];

    async function refresh() {
      const box = $('#course-body');
      const list = $('.ab-list');
      if (!box || !list) { location.reload(); return; }
      const url = `${location.pathname.replace(/\/answers$/, '')}/body?tab=answers&date=${encodeURIComponent(list.dataset.date)}`;
      const y = window.scrollY;
      const open = $$('details.ab-hw[open]').map((d) => d.closest('tr').querySelector('[data-ids], [data-ab-addkey]'))
        .filter(Boolean).map((b) => b.dataset.ids || b.dataset.abAddkey);
      const j = await request(url, { headers: { Accept: 'application/json' } });
      box.innerHTML = j.html;
      applyShow();
      $$('.ab-g').forEach((tr) => {
        const b = tr.querySelector('[data-ids], [data-ab-addkey]');
        if (b && open.includes(b.dataset.ids || b.dataset.abAddkey)) { const d = tr.querySelector('details'); if (d) d.open = true; }
      });
      window.scrollTo(0, y);
    }

    document.addEventListener('click', async (e) => {
      const c = e.target.closest('[data-ab-show]');
      if (c) {
        show = c.dataset.abShow;
        history.replaceState(history.state, '', location.pathname + location.search + (show ? `#show=${show}` : ''));
        applyShow();
        return;
      }
      const mk = e.target.closest('[data-ab-mark]');
      const ak = e.target.closest('[data-ab-addkey]');
      if (!mk && !ak) return;
      const btn = mk || ak;
      btn.disabled = true;
      try {
        if (mk) {
          const ids = JSON.parse(mk.dataset.ids);
          const res = await post('/api/answers/mark', { ids, status: mk.dataset.abMark });
          showFlash(`Marked ${res.marked} answer${res.marked === 1 ? '' : 's'} ${res.status}`, 'ok');
        } else {
          const q = ak.dataset.q;
          if (!confirm(`Accept “${ak.dataset.text}” for Q${q}?\n\nIt is added to this date's key (in the dashboard, not answer-key.md) and every answer to Q${q} is regraded. Points set by hand stay.`)) {
            btn.disabled = false;
            return;
          }
          const res = await post(`/api/answer/${ak.dataset.abAddkey}/add-to-key`, {});
          showFlash(describe('/add-to-key', res), 'ok');
        }
        await refresh();
      } catch (err) {
        btn.disabled = false;
        showFlash(err.message, 'bad');
      }
    });
    applyShow();
  }
  if (page === 'course') initAnswers();
})();
