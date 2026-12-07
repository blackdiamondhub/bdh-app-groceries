/* Lists on this hub: a Show toggle and a Primary radio per list, saved by list id. */
(function () {
  'use strict';
  var form = document.getElementById('gl-set');
  var dataEl = document.getElementById('gl-settings');
  if (!form || !dataEl) return;
  var st = JSON.parse(dataEl.textContent);
  var rowsEl = document.getElementById('gl-rows'), findEl = document.getElementById('gl-find');
  var bar = document.getElementById('gl-bar'), sum = document.getElementById('gl-sum');
  var saveBtn = document.getElementById('gl-save'), cancelBtn = document.getElementById('gl-cancel');
  var chipShown = document.getElementById('gl-chip-shown'), chipAll = document.getElementById('gl-chip-all');
  var csrf = (form.querySelector('input[name=csrfmiddlewaretoken]') || {}).value || '';

  var byId = {};
  st.lists.forEach(function (l) { byId[l.id] = l; });
  var saved = {shown: st.shown.slice(), primary: st.primary};
  var cur = {shown: st.shown.slice(), primary: st.primary};
  var filter = 'all';

  function esc(t) {
    return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function count(n) {
    // null: the list couldn't be read, so the count is unknown (never "empty").
    if (n == null) return '';
    return n ? n.toLocaleString('en-US') + (n === 1 ? ' item' : ' items') : 'empty';
  }
  function isShown(id) { return cur.shown.indexOf(id) >= 0; }
  function byName(a, b) { return a.name.localeCompare(b.name, undefined, {sensitivity: 'base'}); }
  function name(id) { return byId[id] ? byId[id].name : ''; }

  function order() {
    // Primary, then shown, then hidden; each by name. Uses the saved choice so rows don't jump while editing.
    var p = st.lists.filter(function (l) { return l.id === saved.primary; });
    var s = st.lists.filter(function (l) { return l.id !== saved.primary && saved.shown.indexOf(l.id) >= 0; }).sort(byName);
    var h = st.lists.filter(function (l) { return l.id !== saved.primary && saved.shown.indexOf(l.id) < 0; }).sort(byName);
    return p.concat(s, h);
  }

  function render() {
    var q = findEl.value.trim().toLowerCase();
    var rows = order().filter(function (l) {
      if (filter === 'shown' && !isShown(l.id)) return false;
      return !q || l.name.toLowerCase().indexOf(q) >= 0;
    });
    rowsEl.innerHTML = rows.map(function (l) {
      var shown = isShown(l.id), prim = cur.primary === l.id;
      return '<div class="gl-row' + (shown ? '' : ' hid') + '" data-id="' + esc(l.id) + '">' +
        // On phones the badge moves into the second line ("PRIMARY · 24 items") so the row stays two lines.
        '<div class="nm"><b>' + esc(l.name) + (prim ? '<span class="badge">PRIMARY</span>' : '') + '</b>' +
        '<small>' + (prim ? '<span class="badge2">PRIMARY<span class="sep"> · </span></span>' : '') + count(l.count) + '</small></div>' +
        '<div class="c"><label class="hst-tog"><input type="checkbox" data-show="1"' + (shown ? ' checked' : '') + (prim ? ' disabled' : '') +
        ' aria-label="Show ' + esc(l.name) + '"><span></span></label></div>' +
        '<div class="c"><label class="gl-rad"><input type="radio" name="gl-primary" data-primary="1"' + (prim ? ' checked' : '') +
        (shown ? '' : ' disabled') + ' aria-label="Make ' + esc(l.name) + ' the primary list"></label></div></div>';
    }).join('');
    document.getElementById('gl-none').hidden = rows.length > 0;
    chipShown.textContent = 'Shown · ' + cur.shown.length;
    chipAll.textContent = 'All · ' + st.lists.length;
    chipShown.classList.toggle('on', filter === 'shown');
    chipAll.classList.toggle('on', filter === 'all');
    summary();
  }

  function words(names) {
    if (names.length <= 1) return names.join('');
    return names.slice(0, -1).join(', ') + ' and ' + names[names.length - 1];
  }

  function summary() {
    var add = cur.shown.filter(function (i) { return saved.shown.indexOf(i) < 0; }).map(name).sort();
    var drop = saved.shown.filter(function (i) { return cur.shown.indexOf(i) < 0; }).map(name).sort();
    var primChanged = cur.primary !== saved.primary;
    if (!add.length && !drop.length && !primChanged) { bar.hidden = true; return; }
    var parts = [];
    if (add.length) parts.push('Show ' + words(add) + '.');
    if (drop.length) parts.push('Hide ' + words(drop) + '.');
    if (cur.primary) parts.push(name(cur.primary) + (primChanged ? ' becomes primary.' : ' stays primary.'));
    sum.textContent = parts.join(' ');
    sum.classList.remove('bad');
    saveBtn.disabled = false;
    bar.hidden = false;
  }

  rowsEl.addEventListener('change', function (e) {
    var row = e.target.closest('.gl-row');
    if (!row) return;
    var id = row.dataset.id;
    if (e.target.dataset.show) {
      if (e.target.checked) { if (!isShown(id)) cur.shown.push(id); }
      else cur.shown = cur.shown.filter(function (x) { return x !== id; });
    } else if (e.target.dataset.primary) {
      cur.primary = id;
      if (!isShown(id)) cur.shown.push(id);
    }
    render();
  });
  form.addEventListener('submit', function (e) { e.preventDefault(); });
  findEl.addEventListener('input', render);
  [chipShown, chipAll].forEach(function (c) {
    c.addEventListener('click', function () { filter = c.dataset.filter; render(); });
  });
  cancelBtn.addEventListener('click', function () {
    cur = {shown: saved.shown.slice(), primary: saved.primary};
    render();
  });
  saveBtn.addEventListener('click', function () {
    saveBtn.disabled = true;
    fetch(form.dataset.saveUrl, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
      body: JSON.stringify({shown: cur.shown, primary: cur.primary})})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (d) { if (!r.ok) throw d; return d; }); })
      .then(function (d) {
        saved = {shown: d.shown, primary: d.primary};
        cur = {shown: d.shown.slice(), primary: d.primary};
        var miss = document.getElementById('gl-missing');
        if (miss && d.primary) miss.remove();
        render();
      })
      .catch(function (d) {
        sum.textContent = (d && d.message) ? 'Not saved: ' + d.message : 'Not saved: can\'t reach the hub. Try again.';
        sum.classList.add('bad');
        saveBtn.disabled = false;
      });
  });
  render();
})();
