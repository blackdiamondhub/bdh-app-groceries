/* Shopping List page: tabs, add bar with autocomplete, category cards, Crossed off. */
(function () {
  'use strict';
  var root = document.getElementById('gl');
  if (!root) return;

  var ICON = {
    check: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5" stroke="currentColor" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>',
    plus: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" fill="none"/></svg>',
    undo: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 7L4.5 11.5 9 16M5 11.5h9a5 5 0 0 1 0 10h-2" stroke="currentColor" stroke-width="2.2" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    link: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1" stroke="currentColor" stroke-width="2.2" fill="none" stroke-linecap="round"/></svg>',
    move: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 12h13M13 7l5 5-5 5" stroke="currentColor" stroke-width="2.2" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    trash: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 7h14M10 7V5h4v2M7 7l1 12h8l1-12" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    info: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="2" fill="none"/><path d="M12 11v6M12 7.5v.5" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/></svg>',
    cloud: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 18h10a4 4 0 0 0 .6-7.95A6 6 0 0 0 6.2 10.3 3.9 3.9 0 0 0 7 18z" stroke="currentColor" stroke-width="2" fill="none" stroke-linejoin="round"/><path d="M4 4l16 16" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>'
  };
  var SETTINGS = '<a data-bdh-nav="hub_settings_app" data-bdh-args=\'["groceries"]\'>Shopping List settings ›</a>';
  var T = window.GL_TIMING || {};  // tests shorten the timers
  var AUTH_MS = T.auth || 120000;  // a screen left with a menu or the keyboard open still re-checks who's signed in
  var REFRESH_MS = T.refresh || 30000, SNACK_MS = 6000, FRESH_MS = 4000, MORE = 24, MAX_CROSSED = 100, HOLD_MS = 500;

  var $ = function (id) { return document.getElementById(id); };
  var tabsEl = $('gl-tabs'), input = $('gl-input'), addBtn = $('gl-addbtn'), sugEl = $('gl-sug'), addBar = $('gl-addbar');
  var catsEl = $('gl-cats'), xEl = $('gl-x'), notesEl = $('gl-notes'), staleEl = $('gl-stale');
  var dimEl = $('gl-dim'), popEl = $('gl-pop'), snackEl = $('gl-snack');
  var csrf = (root.querySelector('input[name=csrfmiddlewaretoken]') || {}).value || '';

  // S.list is the list asked for; S.data.list is the one on screen. Every change
  // goes to the list on screen (cur()), and nothing can be changed while a
  // switch is loading.
  var S = {data: null, list: null, extra: 0, stale: false, fresh: {}, newIds: {}, sug: [], hl: 0, seq: 0, timer: null,
    lastFresh: Date.now(), dataAt: Date.now(), lastType: 0};
  function cur() { return S.data && S.data.list ? S.data.list.id : null; }
  function switching() { return root.classList.contains('switching'); }
  function locked() { return !!S.stale || switching() || !cur(); }

  function esc(t) {
    return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function size() { var w = window.innerWidth; return w >= 1600 ? 'wall' : (w >= 900 ? 'laptop' : 'phone'); }
  function baseCap() { return {wall: 12, laptop: 9, phone: 8}[size()]; }
  function cap() { return Math.min(MAX_CROSSED, baseCap() + S.extra); }
  function isWall() { return size() === 'wall' && (navigator.maxTouchPoints || 0) > 0; }
  function fmtN(n) { return Number(n).toLocaleString('en-US'); }
  function clock(epoch) {
    return new Date(epoch * 1000).toLocaleTimeString('en-US', {hour: 'numeric', minute: '2-digit'});
  }

  // ------------------------------------------------------------ network
  function getJSON(url) {
    return fetch(url, {credentials: 'same-origin', headers: {'Accept': 'application/json'}}).then(answer);
  }
  function act(body) {
    return fetch(root.dataset.actUrl, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf}, body: JSON.stringify(body)}).then(answer);
  }
  function answer(r) {
    return r.json().catch(function () { return {}; }).then(function (d) {
      if (!r.ok) { var e = new Error(d.message || 'failed'); e.code = d.error || 'cant_reach'; e.status = r.status; throw e; }
      return d;
    });
  }

  // ------------------------------------------------------------ state
  function load(opts) {
    opts = opts || {};
    var seq = ++S.seq;
    var skel = opts.skeleton ? setTimeout(skeleton, 250) : null;
    var q = '?limit=' + cap() + (S.list ? '&list=' + encodeURIComponent(S.list) : '');
    return getJSON(root.dataset.stateUrl + q).then(function (d) {
      if (seq !== S.seq) return;
      S.data = d;
      S.list = d.list ? d.list.id : null;
      // The server's stale_since is epoch seconds: keep it, it's shown as "the list as of <time>".
      S.stale = typeof d.stale === 'number' && d.stale > 0 ? d.stale : (d.stale ? S.dataAt / 1000 : false);
      S.lastFresh = Date.now();  // the hub answered (sign-in checked)
      if (!S.stale) S.dataAt = Date.now();  // and OurGroceries did too
      setSwitching(false);
      clearNote('state');
      render();
    }).catch(function (e) {
      if (seq !== S.seq) return;
      if (e.code === 'signed_out') { location.reload(); return; }
      setSwitching(false);
      S.list = cur() || S.list;
      if (S.data && S.data.list && e.code === 'cant_reach') {
        // Couldn't reach the hub app either: the list is as of the last fresh answer.
        S.stale = S.stale || S.dataAt / 1000;
        render();
        return;
      }
      showState(e.code);
    }).then(function () { if (skel) clearTimeout(skel); });
  }

  function setSwitching(on) {
    root.classList.toggle('switching', on);
    root.setAttribute('aria-busy', on ? 'true' : 'false');
    if (on) {
      // Anything opened for the old list is now about the wrong one.
      clearTimeout(sugTimer);
      sugSeq++;
      closeSug();
      closePop();
      hideSnack();
      input.disabled = true;
      addBtn.disabled = true;
    } else if (!S.stale && S.data && S.data.lists && S.data.lists.length) {
      input.disabled = false;
      addBtn.disabled = false;
    }
  }

  function showState(code) {
    S.data = null;
    tabsEl.innerHTML = '';
    catsEl.innerHTML = '';
    xEl.hidden = true;
    staleEl.hidden = true;
    paused(true);
    // Not set up or signed out of OurGroceries isn't an outage: no add bar at all, just the note.
    addBar.hidden = code === 'not_set_up' || code === 'login_refused';
    var html = {
      not_set_up: 'Shopping List isn\'t connected to OurGroceries yet. Enter your OurGroceries email and password on the ' + SETTINGS,
      login_refused: 'OurGroceries didn\'t accept the saved email or password. Check them on the ' + SETTINGS,
      cant_reach: 'Can\'t reach OurGroceries right now. The list will show when it\'s back.'
    }[code] || 'Can\'t reach OurGroceries right now. The list will show when it\'s back.';
    note('state', code === 'login_refused' ? 'red' : '', code === 'cant_reach' ? ICON.cloud : ICON.info, html, true);
  }

  function skeleton() {
    if (S.data) return;
    var card = '<div class="gl-cat gl-skel"><span class="bar" style="width:40%"></span><span class="bar"></span><span class="bar" style="width:70%"></span></div>';
    catsEl.innerHTML = card + card + card;
  }

  // ------------------------------------------------------------ render
  function render() {
    var d = S.data;
    renderTabs(d);
    if (!d.lists.length) {
      catsEl.innerHTML = '';
      xEl.hidden = true;
      paused(true);
      addBar.hidden = true;
      note('state', '', ICON.info, 'No lists are shown on this hub. Choose them on the ' + SETTINGS, true);
      return;
    }
    addBar.hidden = false;
    var stale = S.stale;
    staleEl.hidden = !stale;
    paused(!!stale);
    if (stale) {
      note('stale', '', ICON.cloud, 'Can\'t reach OurGroceries right now. This is the list as of ' + esc(clock(stale)) +
        '. Adding and changes work again when it\'s back.', true);
    } else {
      clearNote('stale');
    }
    renderCats(d.list);
    renderCrossed(d.list);
  }

  function renderTabs(d) {
    tabsEl.innerHTML = d.lists.map(function (l) {
      return '<button type="button" class="gl-tab' + (l.id === S.list ? ' on' : '') + '" data-list="' + esc(l.id) + '"' +
        (l.id === S.list ? ' aria-current="true"' : '') + '>' + esc(l.name) + (l.count == null ? '' : '<span class="n">' + fmtN(l.count) + '</span>') + '</button>';
    }).join('');
    fadeTabs();
  }
  function fadeTabs() {
    tabsEl.classList.toggle('end', tabsEl.scrollLeft + tabsEl.clientWidth >= tabsEl.scrollWidth - 4);
  }

  function itemText(it) {
    if (it.url) {
      return '<span class="lnk">' + ICON.link + '</span><span class="host">' + esc(it.host) + '</span>' +
        (it.slug ? ' · ' + esc(it.slug) : '');
    }
    return esc(it.text);
  }

  function row(it, done) {
    var cls = 'gl-item' + (done ? ' done' : '') + (S.fresh[it.id] ? ' fresh' : '') + (S.newIds[it.id] ? ' new' : '');
    var label = (done ? 'Put back ' : 'Cross off ') + it.text;
    return '<div class="' + cls + '" data-id="' + esc(it.id) + '">' +
      '<button type="button" class="hit" aria-label="' + esc(label) + '" data-check="1"><span class="box">' + (done ? ICON.check : '') + '</span></button>' +
      '<span class="t" data-menu="1">' + itemText(it) + '</span>' +
      (S.newIds[it.id] ? '<span class="meta">Just added</span>' : '') + '</div>';
  }

  function renderCats(l) {
    if (!l.sections.length) {
      catsEl.innerHTML = '';
      catsEl.style.columns = '1';
      catsEl.innerHTML = '<div class="gl-empty"><b>Nothing on ' + esc(l.name) + '</b>Type above to add something' +
        (l.crossed_total ? ', or tap a checkbox below to put it back.' : '.') + '</div>';
      return;
    }
    catsEl.style.columns = '';
    var cols = getComputedStyle(root).getPropertyValue('--cols').trim() || '4';
    // Few cards: don't spread them over more columns than there are.
    catsEl.style.columns = String(Math.min(parseInt(cols, 10) || 1, Math.max(1, l.sections.length)));
    if (l.sections.length < (parseInt(cols, 10) || 1)) catsEl.style.width = (l.sections.length / parseInt(cols, 10) * 100) + '%';
    else catsEl.style.width = '';
    catsEl.innerHTML = l.sections.map(function (s) {
      var head = s.name ? '<h2>' + esc(s.name) + '<span class="c">' + s.items.length + '</span></h2>' : '';
      return '<div class="gl-cat' + (s.name ? '' : ' nohead') + '">' + head + s.items.map(function (it) { return row(it, false); }).join('') + '</div>';
    }).join('');
  }

  function renderCrossed(l) {
    var total = l.crossed_total;
    xEl.hidden = false;
    var rows = l.crossed.map(function (it) { return row(it, true); }).join('');
    var left = total - l.crossed.length;
    var more = '';
    if (left > 0 && l.crossed.length < MAX_CROSSED) {
      more = '<div class="gl-more"><button type="button" id="gl-more">Show more</button><span class="hint">' + fmtN(left) + ' older</span></div>';
    } else if (left > 0) {
      more = '<div class="gl-more"><span class="hint">Older items are in the OurGroceries app.</span></div>';
    }
    xEl.innerHTML = '<h2>Crossed off<span class="c">' + fmtN(total) + '</span>' +
      (total ? '<span class="tip">Tap to put back</span>' : '') + '</h2>' +
      (total ? '<div class="gl-xg">' + rows + '</div>' : '<div class="gl-empty" style="padding:10px 0 4px">Nothing crossed off yet.</div>') + more;
  }

  function paused(on) {
    root.classList.toggle('paused', on);
    input.disabled = on || switching();
    addBtn.disabled = on || switching();
    addBar.classList.toggle('off', on);
    input.placeholder = on ? 'Adding is paused' : 'Add an item…';
    if (on) closeSug();
  }

  // ------------------------------------------------------------ notes and snackbar
  function note(key, tone, icon, html, isHtml, extra) {
    clearNote(key);
    var el = document.createElement('div');
    el.className = 'gl-note' + (tone ? ' ' + tone : '');
    el.dataset.key = key;
    el.innerHTML = icon + '<div>' + (isHtml ? html : esc(html)) + (extra || '') + '</div>';
    notesEl.appendChild(el);
    // An action's result must be seen: on a phone the row tapped can be far below the notes.
    if ((key === 'act' || key === 'move') && el.getBoundingClientRect().top < 0) {
      el.scrollIntoView({block: 'start', behavior: 'smooth'});
    }
    return el;
  }
  function clearNote(key) {
    Array.prototype.forEach.call(notesEl.querySelectorAll('[data-key="' + key + '"]'), function (n) { n.remove(); });
  }
  function clearActionNotes() { ['act', 'move'].forEach(clearNote); }

  var snackTimer = null;
  function snack(text, undo) {
    clearTimeout(snackTimer);
    snackEl.innerHTML = '<span class="ok">' + ICON.check + '</span><span class="msg">' + esc(text) + '</span>' +
      (undo ? '<button type="button">Undo</button>' : '');
    snackEl.hidden = false;
    root.classList.add('snacking');
    var btn = snackEl.querySelector('button');
    if (btn) btn.onclick = function () { hideSnack(); undo(); };
    snackTimer = setTimeout(hideSnack, SNACK_MS);
  }
  function hideSnack() { clearTimeout(snackTimer); snackEl.hidden = true; snackEl.innerHTML = ''; root.classList.remove('snacking'); }

  function failed(e, what) {
    // what: the sentence start for a failed change, e.g. 'Not added'
    if (e.code === 'signed_out') { location.reload(); return; }
    if (e.code === 'unknown') {
      note('act', 'amber', ICON.info, what.unknown);
    } else if (e.code === 'rejected') {
      note('act', 'red', ICON.info, what.rejected || what.fail);
    } else if (e.code === 'not_found') {
      note('act', '', ICON.info, 'That item changed in OurGroceries meanwhile. The list is up to date now.');
    } else {
      note('act', 'red', ICON.info, what.fail);
    }
    load();
  }

  function mark(map, id) {
    if (!id) return;
    map[id] = true;
    setTimeout(function () { delete map[id]; var el = root.querySelector('.gl-item[data-id="' + cssId(id) + '"]');
      if (el) { el.classList.remove('fresh', 'new'); var m = el.querySelector('.meta'); if (m) m.remove(); } }, FRESH_MS);
  }
  function cssId(id) { return String(id).replace(/["\\]/g, '\\$&'); }
  function flash(id) {
    var el = catsEl.querySelector('.gl-item[data-id="' + cssId(id) + '"]');
    if (!el) return;
    el.classList.add('flash');
    el.scrollIntoView({block: 'nearest', behavior: 'smooth'});
    setTimeout(function () { el.classList.remove('flash'); }, 1600);
  }

  // ------------------------------------------------------------ local edits (shown at once, then confirmed)
  function findItem(id) {
    var l = S.data && S.data.list;
    if (!l) return null;
    for (var i = 0; i < l.sections.length; i++) {
      for (var j = 0; j < l.sections[i].items.length; j++) {
        if (l.sections[i].items[j].id === id) return {it: l.sections[i].items[j], done: false, sec: l.sections[i]};
      }
    }
    for (var k = 0; k < l.crossed.length; k++) if (l.crossed[k].id === id) return {it: l.crossed[k], done: true};
    return null;
  }
  function tabCount(delta, listId) {
    (S.data.lists || []).forEach(function (t) {
      if (t.id === (listId || cur()) && t.count != null) t.count = Math.max(0, t.count + delta);
    });
  }
  function localCross(id) {
    var l = S.data.list, f = findItem(id);
    if (!f || f.done) return null;
    f.sec.items = f.sec.items.filter(function (x) { return x.id !== id; });
    l.sections = l.sections.filter(function (s) { return s.items.length; });
    l.crossed.unshift(f.it);
    l.crossed_total += 1;
    l.count -= 1;
    tabCount(-1);
    return f.it;
  }
  function localUncross(id) {
    var l = S.data.list, f = findItem(id);
    if (!f || !f.done) return null;
    l.crossed = l.crossed.filter(function (x) { return x.id !== id; });
    l.crossed_total -= 1;
    l.count += 1;
    tabCount(1);
    return f.it;
  }

  function cross(id) {
    if (locked()) return;
    var list = cur();
    var it = localCross(id);
    if (!it) return;
    mark(S.fresh, id);
    render();
    act({op: 'cross', list: list, item: id}).then(function () {
      snack('Crossed off ' + it.text, function () { putBack(id, list, true); });
      load();
    }).catch(function (e) { failed(e, {fail: 'Not crossed off: can\'t reach OurGroceries. Try again in a minute.',
      unknown: it.text + ' may not have been crossed off. Check the list in a minute.'}); });
  }

  function putBack(id, list, quiet) {
    if (S.stale || switching()) return;
    var it = list === cur() ? localUncross(id) : null;
    if (it) render();
    act({op: 'uncross', list: list, item: id}).then(function () {
      if (!quiet) snack('Put back ' + (it ? it.text : ''), function () { crossAgain(id, list); });
      mark(S.newIds, id);
      load();
    }).catch(function (e) { failed(e, {fail: 'Not put back: can\'t reach OurGroceries. Try again in a minute.',
      unknown: 'That item may not have been put back. Check the list in a minute.'}); });
  }
  function crossAgain(id, list) {
    act({op: 'cross', list: list, item: id}).then(function () { load(); })
      .catch(function (e) { failed(e, {fail: 'Undo didn\'t work: can\'t reach OurGroceries.', unknown: 'Undo may not have saved.'}); });
  }

  // ------------------------------------------------------------ add + autocomplete
  function catName(id) {
    var l = S.data && S.data.list;
    if (!l || !id) return '';
    for (var i = 0; i < l.sections.length; i++) if (l.sections[i].id === id) return l.sections[i].name;
    return '';
  }

  function add(value, cat) {
    value = (value || '').trim();
    if (!value || locked()) return;
    // A suggestion lookup still pending from the typing must not reopen over the result.
    clearTimeout(sugTimer);
    sugSeq++;
    closeSug();
    clearActionNotes();
    var list = cur();
    addBtn.disabled = true;
    act({op: 'add', list: list, value: value, cat: cat || null}).then(function (r) {
      input.value = '';
      input.focus();
      var it = r.item || {};
      if (r.result === 'already') {
        flash(it.id);
        snack(it.text + ' is already on the list');
        return;
      }
      if (r.result === 'put_back') {
        mark(S.newIds, it.id);
        snack('Put back ' + it.text, function () { crossAgain(it.id, list); });
      } else {
        mark(S.newIds, it.id);
        var where = it.cat ? catName(it.cat) : '';
        snack(where ? 'Added to ' + where : 'Added ' + it.text, it.id ? function () { removeQuiet(it.id, list); } : null);
      }
      return load().then(function () {
        if (r.result === 'added' && !snackEl.hidden && it.cat) {
          var name = catName(it.cat);
          var msg = snackEl.querySelector('.msg');
          if (name && msg) msg.textContent = 'Added to ' + name;
        }
      });
    }).catch(function (e) {
      if (e.code === 'invalid') { note('act', '', ICON.info, e.message); return; }
      failed(e, {fail: 'Not added: can\'t reach OurGroceries. “' + value + '” is still in the box; try again in a minute.',
        unknown: value + ' may not have saved. Check the list in a minute before adding it again.'});
    }).then(function () { addBtn.disabled = locked(); });
  }

  function removeQuiet(id, list) {
    act({op: 'remove', list: list, item: id}).then(function () { load(); })
      .catch(function (e) { failed(e, {fail: 'Undo didn\'t work: can\'t reach OurGroceries.', unknown: 'Undo may not have saved.'}); });
  }

  var sugTimer = null, sugSeq = 0;
  function onType() {
    clearTimeout(sugTimer);
    S.lastType = Date.now();
    var q = input.value.trim();
    if (!q || locked()) { closeSug(); return; }
    var list = cur();
    sugTimer = setTimeout(function () {
      var seq = ++sugSeq;
      getJSON(root.dataset.suggestUrl + '?list=' + encodeURIComponent(list) + '&q=' + encodeURIComponent(q)).then(function (d) {
        // Answers for another list, or for text that's since changed, are dropped.
        if (seq !== sugSeq || input.value.trim() !== q || list !== cur() || switching()) return;
        showSug(q, d.rows || [], list);
      }).catch(function () { if (seq === sugSeq && list === cur() && !switching()) showSug(q, [], list); });
    }, 90);
  }

  function bold(text, q) {
    var i = text.toLowerCase().indexOf(q.toLowerCase());
    var re = new RegExp('(^|[^\\w])' + q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');
    var m = re.exec(text);
    if (m) i = m.index + m[1].length;
    if (i < 0) return esc(text);
    return esc(text.slice(0, i)) + '<b>' + esc(text.slice(i, i + q.length)) + '</b>' + esc(text.slice(i + q.length));
  }

  function showSug(q, rows, list) {
    S.sugList = list;
    S.sug = rows.concat([{kind: 'typed', text: q, value: q}]);
    S.hl = -1;
    sugEl.innerHTML = S.sug.map(function (r, i) {
      var cls = 'r' + (i === S.hl ? ' hl' : '') + (r.kind === 'typed' ? ' typed' : '');
      var body;
      if (r.kind === 'typed') {
        body = ICON.plus + '<span class="txt">Add “' + esc(q) + '”</span>';
      } else {
        var right = r.kind === 'crossed' ? '<span class="tag x">Crossed off</span>'
          : r.kind === 'on' ? '<span class="tag">On the list</span>'
          : '<span class="cat">' + esc(r.cat_name || '') + '</span>';
        body = '<span class="sx">' + (r.kind === 'crossed' ? ICON.undo : '') + '</span><span class="txt">' + bold(r.text, q) + '</span>' + right;
      }
      return '<div class="' + cls + '" role="option" data-i="' + i + '">' + body + '</div>';
    }).join('');
    sugEl.hidden = false;
    input.setAttribute('aria-expanded', 'true');
  }
  function closeSug() { sugEl.hidden = true; sugEl.innerHTML = ''; S.sug = []; input.setAttribute('aria-expanded', 'false'); }
  function highlight(i) {
    S.hl = (i + S.sug.length) % S.sug.length;
    Array.prototype.forEach.call(sugEl.children, function (el, k) { el.classList.toggle('hl', k === S.hl); });
  }

  function pick(r) {
    if (!r) return;
    if (S.sugList !== cur() || locked()) { closeSug(); return; }
    if (r.kind === 'crossed') {
      closeSug();
      input.value = '';
      putBack(r.id, cur());
    } else if (r.kind === 'on') {
      closeSug();
      input.value = '';
      flash(r.id);
    } else if (r.kind === 'master') {
      add(r.value, r.cat);
    } else {
      add(r.value);
    }
  }

  input.addEventListener('input', onType);
  input.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowDown' && S.sug.length) { e.preventDefault(); highlight(S.hl + 1); }
    else if (e.key === 'ArrowUp' && S.sug.length) { e.preventDefault(); highlight(S.hl <= 0 ? S.sug.length - 1 : S.hl - 1); }
    else if (e.key === 'Escape') { closeSug(); }
    else if (e.key === 'Enter') {
      e.preventDefault();
      // Enter adds what was typed unless a suggestion was chosen with the arrows.
      if (S.sug.length && S.hl >= 0) pick(S.sug[S.hl]);
      else add(input.value);
    }
  });
  sugEl.addEventListener('pointerdown', function (e) { e.preventDefault(); });
  sugEl.addEventListener('click', function (e) {
    var el = e.target.closest('.r');
    if (el) pick(S.sug[+el.dataset.i]);
  });
  addBtn.addEventListener('click', function () { add(input.value); });
  document.addEventListener('click', function (e) { if (!addBar.contains(e.target)) closeSug(); });

  // ------------------------------------------------------------ item menu, move, remove
  function openPop(html) {
    popEl.innerHTML = html;
    popEl.hidden = false;
    dimEl.hidden = false;
    // Focus the dialog, not its first option: a tap shouldn't leave a ring on "Put back" or a list.
    popEl.focus({preventScroll: true});
  }
  function closePop() {
    popEl.hidden = true;
    dimEl.hidden = true;
    popEl.innerHTML = '';
    Array.prototype.forEach.call(root.querySelectorAll('.gl-item.pressed'), function (el) { el.classList.remove('pressed'); });
  }
  dimEl.addEventListener('click', closePop);
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !popEl.hidden) closePop(); });

  function menu(id) {
    if (switching()) return;
    var f = findItem(id);
    if (!f) return;
    var it = f.it, list = cur();
    var el = root.querySelector('.gl-item[data-id="' + cssId(id) + '"]');
    if (el) el.classList.add('pressed');
    var html = '<div class="hd">' + esc(it.url || it.text) + '</div>';
    if (f.done) html += '<button type="button" class="mi" data-do="back">' + ICON.undo + 'Put back on the list</button>';
    if (it.url && !isWall()) html += '<a class="mi" href="' + esc(it.url) + '" target="_blank" rel="noopener noreferrer" data-do="open">' + ICON.link + 'Open link</a>';
    if ((S.data.lists || []).length > 1) html += '<button type="button" class="mi" data-do="move">' + ICON.move + 'Move to…</button>';
    html += '<button type="button" class="mi red" data-do="remove">' + ICON.trash + 'Remove from list</button>';
    openPop(html);
    popEl.onclick = function (e) {
      var b = e.target.closest('[data-do]');
      if (!b) return;
      var what = b.dataset.do;
      if (what === 'open') { closePop(); return; }
      closePop();
      if (list !== cur() || switching()) return;  // the list changed under the menu
      if (what === 'back') putBack(id, list);
      else if (what === 'move') mover(id);
      else if (what === 'remove') remove(id);
    };
  }

  function mover(id) {
    var f = findItem(id);
    if (!f) return;
    var list = cur();
    var others = S.data.lists.filter(function (l) { return l.id !== list; });
    var html = '<div class="hd"><span class="k">Move to another list</span>' + esc(f.it.text) + '</div>' +
      others.map(function (l) {
        return '<button type="button" class="mi" data-to="' + esc(l.id) + '">' + esc(l.name) +
          '<span class="cnt">' + (l.count == null ? '' : l.count ? fmtN(l.count) : 'empty') + '</span></button>';
      }).join('') + '<button type="button" class="mi cancel" data-cancel="1">Cancel</button>';
    openPop(html);
    popEl.onclick = function (e) {
      var b = e.target.closest('[data-to], [data-cancel]');
      if (!b) return;
      closePop();
      if (list !== cur() || switching()) return;
      if (b.dataset.to) move(id, list, b.dataset.to, f.it);
    };
  }

  function listName(id) {
    var l = (S.data.lists || []).filter(function (x) { return x.id === id; })[0];
    return l ? l.name : 'the other list';
  }

  function removeFrom(r) {
    // Retry only the delete from the source; the target already has the item.
    act({op: 'remove', list: r.from.id, item: r.item.id}).then(function () { clearNote('move'); load(); })
      .catch(function (e) {
        if (e.code === 'not_found') { clearNote('move'); load(); return; }  // it's already gone
        failed(e, {fail: 'Still on ' + r.from.name + ': can\'t reach OurGroceries. Try again in a minute.',
          rejected: 'Still on ' + r.from.name + ': OurGroceries didn\'t take that. Try again in a minute.',
          unknown: 'That may not have saved. Check ' + r.from.name + ' in a minute.'});
      });
  }

  function move(id, from, to, it) {
    if (S.stale || switching()) return;
    clearActionNotes();
    act({op: 'move', list: from, item: id, to: to}).then(function (r) {
      if (r.result === 'partial' || r.result === 'unsure') {
        var text = r.result === 'partial'
          ? '“' + it.text + '” is now on ' + r.to.name + ', but OurGroceries didn\'t take it off ' + r.from.name + ', so it\'s on both lists.'
          : '“' + it.text + '” is now on ' + r.to.name + '. OurGroceries didn\'t answer about taking it off ' + r.from.name + '; check ' + r.from.name + '.';
        var n = note('move', 'amber', ICON.info, text, false,
          '<br><button type="button" class="act">Remove from ' + esc(r.from.name) + '</button>');
        n.querySelector('.act').onclick = function () { removeFrom(r); };
      } else {
        // Undo only when the move says how to put things back exactly.
        snack('Moved to ' + r.to.name, r.undo ? function () { unmove(r); } : null);
      }
      load();
    }).catch(function (e) {
      failed(e, {fail: 'Not moved: can\'t reach OurGroceries. ' + it.text + ' is still on ' + listName(from) + '.',
        rejected: 'Not moved: OurGroceries didn\'t take it. ' + it.text + ' is still on ' + listName(from) + '.',
        unknown: 'OurGroceries didn\'t answer, so it isn\'t clear whether ' + it.text + ' was added to ' + listName(to) +
          '. It\'s still on ' + listName(from) + '; check ' + listName(to) + ' in a minute.'});
    });
  }

  function unmove(r) {
    clearActionNotes();
    act({op: 'unmove', list: r.from.id, undo: r.undo}).then(function (u) {
      if (u.result === 'partial') {
        note('move', 'amber', ICON.info, 'Back on ' + r.from.name + ', but OurGroceries didn\'t take it off ' + r.to.name + '. Check ' + r.to.name + '.');
      } else {
        snack('Moved back to ' + r.from.name);
      }
      load();
    }).catch(function (e) { failed(e, {fail: 'Undo didn\'t work: can\'t reach OurGroceries.', unknown: 'Undo may not have saved. Check both lists in a minute.'}); });
  }

  function remove(id) {
    if (locked()) return;
    var f = findItem(id);
    if (!f) return;
    var list = cur();
    clearActionNotes();
    act({op: 'remove', list: list, item: id}).then(function (r) {
      var it = r.item || f.it;
      snack('Removed ' + it.text, function () {
        act({op: 'restore', list: list, value: it.value, cat: it.cat, crossed: it.crossed_at != null})
          .then(function () { load(); })
          .catch(function (e) { failed(e, {fail: 'Undo didn\'t work: can\'t reach OurGroceries.', unknown: 'Undo may not have saved.'}); });
      });
      load();
    }).catch(function (e) { failed(e, {fail: 'Not removed: can\'t reach OurGroceries. Try again in a minute.',
      unknown: f.it.text + ' may not have been removed. Check the list in a minute.'}); });
  }

  // ------------------------------------------------------------ taps and long-press
  var hold = null;
  root.addEventListener('pointerdown', function (e) {
    var rowEl = e.target.closest('.gl-item');
    if (!rowEl || e.target.closest('[data-check]')) return;
    var id = rowEl.dataset.id, x = e.clientX, y = e.clientY;
    hold = {id: id, x: x, y: y, fired: false, t: setTimeout(function () { hold.fired = true; menu(id); }, HOLD_MS)};
  });
  root.addEventListener('pointermove', function (e) {
    if (hold && Math.abs(e.clientX - hold.x) + Math.abs(e.clientY - hold.y) > 12) { clearTimeout(hold.t); hold = null; }
  });
  ['pointerup', 'pointercancel'].forEach(function (ev) {
    root.addEventListener(ev, function () { if (hold && !hold.fired) { clearTimeout(hold.t); hold = null; } });
  });
  root.addEventListener('contextmenu', function (e) { if (e.target.closest('.gl-item')) e.preventDefault(); });

  root.addEventListener('click', function (e) {
    if (popEl.contains(e.target) || snackEl.contains(e.target)) return;
    var tab = e.target.closest('.gl-tab');
    if (tab) {
      if (tab.dataset.list !== S.list) {
        S.list = tab.dataset.list;
        S.extra = 0;
        Array.prototype.forEach.call(tabsEl.children, function (t) { t.classList.toggle('on', t === tab); });
        setSwitching(true);
        clearActionNotes();
        load({skeleton: true});
      }
      return;
    }
    if (switching()) return;
    if (e.target.id === 'gl-more') { S.extra += MORE; load(); return; }
    var rowEl = e.target.closest('.gl-item');
    if (!rowEl) return;
    var id = rowEl.dataset.id;
    if (hold && hold.fired) { hold = null; return; }
    hold = null;
    if (e.target.closest('[data-check]')) {
      if (locked()) return;
      if (rowEl.classList.contains('done')) putBack(id, cur()); else cross(id);
    } else if (e.target.closest('[data-menu]')) {
      menu(id);
    }
  });
  tabsEl.addEventListener('scroll', fadeTabs, {passive: true});

  // ------------------------------------------------------------ refresh
  function tick() {
    clearTimeout(S.timer);
    S.timer = setTimeout(function () {
      if (document.hidden) { tick(); return; }
      var busy = !popEl.hidden || document.activeElement === input;
      // A menu or the keyboard left open on a shared screen mustn't keep showing the
      // list after the admin signs out: after AUTH_MS without a refresh (and no typing), close them and check.
      if (busy && Date.now() - S.lastFresh >= AUTH_MS && Date.now() - S.lastType >= AUTH_MS) {
        closePop();
        closeSug();
        input.blur();
        busy = false;
      }
      if (!busy) load().then(tick, tick); else tick();
    }, REFRESH_MS);
  }
  document.addEventListener('visibilitychange', function () { if (!document.hidden) load(); });
  window.addEventListener('resize', function () { if (S.data) render(); });

  if (root.dataset.configured === '1') load({skeleton: true}).then(tick);
  else showState('not_set_up');
})();
