/* SPDX-License-Identifier: AGPL-3.0-or-later  Copyright (C) 2025-2026 TG11 */
(function () {
  const csrf = document.body.dataset.csrf;

  function boardSlug() {
    const b = document.getElementById('board');
    return b ? b.dataset.slug : null;
  }

  function swapBoard(html) {
    const board = document.getElementById('board');
    if (!board) return;
    board.outerHTML = html;
    htmx.process(document.getElementById('board'));
    init();
  }

  function postJSON(url, payload) {
    return fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'HX-Request': 'true', 'X-CSRF-Token': csrf },
      body: JSON.stringify(payload),
      credentials: 'same-origin',
    }).then((r) => r.text());
  }

  // --- drag & drop ------------------------------------------------------
  function initSortable() {
    if (typeof Sortable === 'undefined') return;
    document.querySelectorAll('.dcol').forEach(function (el) {
      if (el._sortable_init) return;
      el._sortable_init = true;
      new Sortable(el, {
        group: 'flowboard',
        animation: 150,
        onEnd: function (evt) {
          const ul = evt.to;
          const ctx = ul.closest('.col').dataset.context;
          const order = Array.from(ul.querySelectorAll('.cardwrap')).map((li) => li.dataset.task);
          postJSON('/boards/' + boardSlug() + '/tasks/reorder', { context: ctx, order: order }).then(swapBoard);
        },
      });
    });
  }

  // --- collapsible columns & expandable cards ---------------------------
  function storeKey(kind) { return 'fb:' + kind + ':' + boardSlug(); }
  function loadSet(kind) {
    try { return new Set(JSON.parse(localStorage.getItem(storeKey(kind)) || '[]')); } catch (e) { return new Set(); }
  }
  function saveSet(kind, set) {
    try { localStorage.setItem(storeKey(kind), JSON.stringify(Array.from(set))); } catch (e) {}
  }
  function isNarrow() {
    return window.matchMedia('(max-width: 700px)').matches;
  }

  function initCollapse() {
    const board = document.getElementById('board');
    if (!board || board._collapse_init) return;
    board._collapse_init = true;
    const collapsed = loadSet('cols');
    const expanded = loadSet('cards');
    const forceExpand = board.dataset.expand;
    if (forceExpand) { expanded.add(forceExpand); saveSet('cards', expanded); }
    // On a phone the board is one column per list, so start with only the first
    // list open.  Done once per board; after that the user's choice sticks.
    if (isNarrow()) {
      const flag = 'fb:mobileinit:' + boardSlug();
      let seen = true;
      try { seen = !!localStorage.getItem(flag); } catch (e) {}
      if (!seen) {
        Array.from(board.querySelectorAll('.col')).slice(1).forEach(function (col) { collapsed.add(col.dataset.context); });
        saveSet('cols', collapsed);
        try { localStorage.setItem(flag, '1'); } catch (e) {}
      }
    }
    // the card we were sent to may sit in a list that is closed
    const target = forceExpand && board.querySelector('.cardwrap[data-task="' + forceExpand + '"]');
    if (target) { collapsed.delete(target.closest('.col').dataset.context); saveSet('cols', collapsed); }
    board.querySelectorAll('.col').forEach(function (col) {
      const ctx = col.dataset.context;
      if (collapsed.has(ctx)) col.classList.add('collapsed');
      const head = col.querySelector('.colhead');
      function toggle() {
        col.classList.toggle('collapsed');
        if (col.classList.contains('collapsed')) collapsed.add(ctx); else collapsed.delete(ctx);
        saveSet('cols', collapsed);
      }
      head.addEventListener('click', toggle);
      head.addEventListener('keydown', function (e) { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } });
    });
    board.querySelectorAll('.cardwrap').forEach(function (li) {
      const id = li.dataset.task;
      if (expanded.has(id)) li.classList.add('open');
      const head = li.querySelector('.cardhead');
      if (!head) return;
      function toggle(e) {
        if (e && e.target.closest('a, button, form, input, select')) return;
        li.classList.toggle('open');
        if (li.classList.contains('open')) expanded.add(id); else expanded.delete(id);
        saveSet('cards', expanded);
      }
      head.addEventListener('click', toggle);
      head.addEventListener('keydown', function (e) { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } });
    });
    board.querySelectorAll('[data-cols]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        const collapse = btn.dataset.cols === 'collapse';
        board.querySelectorAll('.col').forEach(function (col) {
          col.classList.toggle('collapsed', collapse);
          if (collapse) collapsed.add(col.dataset.context); else collapsed.delete(col.dataset.context);
        });
        saveSet('cols', collapsed);
      });
    });
    if (target) {
      // arriving from search the card may be far down; otherwise move as little as possible
      const arrived = new URLSearchParams(window.location.search).has('task');
      // wait for the rest of init(): on a phone it folds the "Add task" form above
      setTimeout(function () { target.scrollIntoView({ block: arrived ? 'start' : 'nearest', behavior: 'smooth' }); }, 0);
    }
  }

  // --- reflection modal / nudge: Esc closes (= skip) ----------------------
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    const m = document.querySelector('.reflectmodal, .reflectnudge');
    if (m) { const skip = m.querySelector('button[name=skip]'); if (skip) skip.click(); }
  });
  function initFlashes() {
    document.querySelectorAll('.flash.autohide').forEach(function (f) {
      if (f._t) return; f._t = setTimeout(function () { f.remove(); }, 6000);
    });
  }

  // --- focus mode -------------------------------------------------------
  // When the timer stops we already know how long the task took, so we ask
  // "mark done?" right there and hand the elapsed minutes to the reflection
  // instead of asking the user to type a number into a prompt().
  let modal;
  function ensureModal() {
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = 'focus-modal';
    modal.className = 'focusmodal';
    modal.style.display = 'none';
    modal.innerHTML = '<div class="focuscard"><h3 id="focus-title"></h3><div id="focus-body"></div></div>';
    document.body.appendChild(modal);
    return modal;
  }
  function initFocus() {
    document.querySelectorAll('.focusbtn').forEach(function (btn) {
      if (btn._focus_init) return;
      btn._focus_init = true;
      btn.addEventListener('click', function () {
        const m = ensureModal();
        const est = parseInt(btn.dataset.est || '25', 10) * 60;
        const taskId = btn.dataset.id;
        const title = btn.dataset.title;
        const startTs = Date.now();
        const endTs = startTs + est * 1000;
        const body = m.querySelector('#focus-body');
        m.querySelector('#focus-title').textContent = title;
        m.style.display = 'flex';
        let timer = null;

        function elapsedMinutes() {
          return Math.max(1, Math.round((Date.now() - startTs) / 60000));
        }
        function close() {
          clearInterval(timer);
          m.style.display = 'none';
        }
        function askDone() {
          clearInterval(timer);
          const mins = elapsedMinutes();
          body.innerHTML =
            '<p>You focused for about <b>' + mins + ' min</b>.</p>' +
            '<p>Mark this task as done?</p>' +
            '<div class="row"><button id="focus-done" class="btn primary">Yes, mark done</button>' +
            '<button id="focus-close" class="btn">No, just close</button></div>';
          body.querySelector('#focus-close').onclick = close;
          body.querySelector('#focus-done').onclick = function () {
            close();
            // htmx (not fetch) so the out-of-band reflection slot is swapped too
            htmx.ajax('POST', '/boards/' + boardSlug() + '/tasks/' + taskId + '/done', {
              target: '#board', swap: 'outerHTML',
              values: { actual_min: mins },
              headers: { 'X-CSRF-Token': csrf },
            });
          };
        }
        function tick() {
          const s = Math.max(0, Math.floor((endTs - Date.now()) / 1000));
          const remain = body.querySelector('#focus-remaining');
          if (remain) remain.textContent = Math.floor(s / 60) + 'm ' + (s % 60) + 's';
          if (s <= 0) askDone();
        }
        body.innerHTML = '<p>Timer: <span id="focus-remaining"></span></p><div class="row"><button id="focus-stop" class="btn">Stop</button></div>';
        body.querySelector('#focus-stop').onclick = askDone;
        tick();
        timer = setInterval(tick, 1000);
      });
    });
  }

  // --- assistant --------------------------------------------------------
  function initAssistant() {
    const form = document.getElementById('ask-form');
    if (!form || form._init) return;
    form._init = true;
    const ta = form.querySelector('textarea[name=prompt]');
    form.querySelectorAll('.chip').forEach(function (chip) {
      chip.addEventListener('click', function () {
        ta.value = chip.dataset.prompt;
        ta.focus();
      });
    });
    // keep a short conversational history for follow-ups
    form.addEventListener('htmx:afterRequest', function () {
      const out = document.getElementById('assistant-out');
      const hist = [];
      Array.from(out.querySelectorAll('.changeset')).slice(0, 4).reverse().forEach(function (cs) {
        const q = cs.querySelector('.cs-q');
        const a = cs.querySelector('.cs-msg');
        if (q) hist.push({ role: 'user', content: q.textContent.replace(/^You:\s*/, '') });
        if (a) hist.push({ role: 'assistant', content: a.textContent });
      });
      document.getElementById('ai-history').value = JSON.stringify(hist);
      ta.value = '';
    });
    // model picker: grouped by provider/family, only configured providers
    const picker = document.getElementById('model-picker');
    if (picker) {
      const badge = document.getElementById('model-badge');
      const defaultRef = badge ? (badge.dataset.defaultRef || '') : '';
      const defaultSource = badge ? (badge.dataset.defaultSource || '') : '';
      const names = {};
      // the badge always names the model this request will actually use, so the
      // heading and the picker can never tell you two different things
      function showModel(ref) {
        if (!badge) return;
        badge.textContent = names[ref] || ref;
        badge.title = (ref === defaultRef ? 'Default source: ' + defaultSource + '. Model this request will use: ' : 'Model this request will use: ') + ref;
      }
      showModel(defaultRef);
      fetch('/api/ai/models', { credentials: 'same-origin' }).then((r) => r.json()).then(function (data) {
        (data.providers || []).forEach(function (p) {
          (p.groups || []).forEach(function (g) {
            const og = document.createElement('optgroup');
            og.label = p.provider_name + ' \u00b7 ' + g.family;
            g.models.forEach(function (m) {
              const o = document.createElement('option');
              o.value = m.ref;
              o.textContent = m.name + (m.tags && m.tags.length ? ' (' + m.tags.join(', ') + ')' : '');
              names[m.ref] = m.name;
              og.appendChild(o);
            });
            picker.appendChild(og);
          });
        });
        const manage = document.createElement('option');
        manage.value = '__manage';
        manage.textContent = '\u2699 Manage providers\u2026';
        picker.appendChild(manage);
        const def = picker.querySelector('option[value=""]');
        if (def && names[defaultRef]) def.textContent = 'Default (' + names[defaultRef] + (defaultSource ? ' · ' + defaultSource : '') + ')';
        // a fresh page starts on the default, whatever the browser restored
        picker.value = '';
        showModel(defaultRef);
        picker.addEventListener('change', function () {
          if (picker.value === '__manage') { window.location.href = '/settings/ai-providers'; return; }
          showModel(picker.value || defaultRef);
        });
      }).catch(function () {});
    }
  }

  // --- small screens ----------------------------------------------------
  function initMobile() {
    // the topbar's page links collapse behind a ☰ button
    const toggle = document.querySelector('.menutoggle');
    const extra = document.querySelector('.topextra');
    if (toggle && extra && !toggle._init) {
      toggle._init = true;
      toggle.addEventListener('click', function () {
        const open = extra.classList.toggle('open');
        toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
    }
    // the add-task form starts folded away on a phone
    const add = document.getElementById('addtask');
    if (add && !add._init) {
      add._init = true;
      if (isNarrow()) add.open = false;
    }
  }

  // Public policy and help pages are easier to reference when every section
  // heading has a stable fragment URL. Existing explicit IDs are preserved.
  function initHeadingLinks() {
    const headings = Array.from(document.querySelectorAll('.prose h2, .prose h3'));
    if (!headings.length) return;
    const used = new Set(Array.from(document.querySelectorAll('[id]')).map(function (el) { return el.id; }));
    headings.forEach(function (heading) {
      if (heading.dataset.headingLink) return;
      let id = heading.id;
      if (!id) {
        const base = (heading.textContent || '').toLowerCase().trim()
          .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'section';
        id = base;
        let suffix = 2;
        while (used.has(id)) id = base + '-' + suffix++;
        heading.id = id;
      }
      used.add(id);
      const anchor = document.createElement('a');
      anchor.className = 'heading-anchor';
      anchor.href = '#' + encodeURIComponent(id);
      anchor.title = 'Link to this section';
      anchor.setAttribute('aria-label', 'Link to ' + heading.textContent.trim());
      while (heading.firstChild) anchor.appendChild(heading.firstChild);
      heading.appendChild(anchor);
      heading.dataset.headingLink = 'true';
    });
    if (window.location.hash) {
      const target = document.getElementById(decodeURIComponent(window.location.hash.slice(1)));
      if (target) target.scrollIntoView();
    }
  }

  function init() {
    initSortable();
    initCollapse();
    initFocus();
    initAssistant();
    initFlashes();
    initMobile();
    initHeadingLinks();
  }
  document.addEventListener('DOMContentLoaded', init);
  document.body.addEventListener('htmx:afterSwap', function (e) {
    // once a plan has been computed the panel is a panel, not a hint
    const plan = document.getElementById('plan');
    if (plan && e.target === plan) plan.classList.remove('empty');
    init(e);
  });
  document.body.addEventListener('htmx:responseError', function (e) {
    const status = e.detail.xhr.status;
    if (status === 403) alert('Request rejected (403). Reload the page and try again.');
    if (status === 400) {  // the form keeps what was typed; say what is wrong with it
      try { alert(JSON.parse(e.detail.xhr.responseText).detail); } catch (err) {}
    }
  });
})();
