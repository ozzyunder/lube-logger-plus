/* Fuelwise card for LubeLogger "Custom Widgets".
   Usage (Settings > Custom Widgets in LubeLogger):
     <div id="fuelwise-widget" data-base="https://FUELWISE_HOST"></div>
     <script src="https://FUELWISE_HOST/widget.js" defer></script>
   The script finds its own URL to know where the API lives. Uses LubeLogger's Bootstrap classes. */
(function () {
  var me = document.currentScript || document.querySelector('script[src*="widget.js"]');
  var holder = document.getElementById('fuelwise-widget');
  // data-base wins: pages that inject HTML with jQuery run scripts without currentScript
  var base = (holder && holder.getAttribute('data-base')) || (me ? me.src.replace(/\/widget\.js.*$/, '') : '');
  base = base.replace(/\/$/, '');
  var esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); };
  function target() {
    var el = document.getElementById('fuelwise-widget');
    if (!el) { el = document.createElement('div'); el.id = 'fuelwise-widget'; (me && me.parentNode || document.body).appendChild(el); }
    return el;
  }
  function render(list) {
    var el = target();
    if (!list.length) { el.innerHTML = ''; return; }
    el.innerHTML = list.map(function (v) {
      if (!v.ok) return '<div class="card mb-2"><div class="card-body">Fuelwise: ' + esc(v.error) + '</div></div>';
      var pct = Math.max(0, Math.min(100, v.level_pct));
      var badge = v.action === 'fill' ? '<span class="badge text-bg-success">Fill today</span>' : '<span class="badge text-bg-secondary">Wait</span>';
      var cheap = (v.cheapest_now || []).map(function (c) {
        return '<li>' + esc(c.station) + ' <span class="text-muted">' + c.price.toFixed(1) + '</span> → <b>' + c.effective_cpl + '</b> c/L</li>'; }).join('');
      var warn = (v.warnings || []).slice(0, 2).map(function (w) { return '<div class="text-warning small">⚠ ' + esc(w) + '</div>'; }).join('');
      return '<div class="card mb-2"><div class="card-body">' +
        '<div class="d-flex justify-content-between align-items-center"><h6 class="mb-1">⛽ ' + esc(v.vehicle) + '</h6>' + badge + '</div>' +
        '<div class="fw-semibold mb-2">' + esc(v.headline) + '</div>' +
        '<div class="progress mb-1" style="height:8px"><div class="progress-bar" style="width:' + pct + '%"></div></div>' +
        '<div class="small text-muted mb-2">~' + v.level_litres + ' L (' + pct + '%) · ' + v.range_km + ' km above reserve' +
        (v.estimated_saving > 0 ? ' · plan saves ~$' + v.estimated_saving.toFixed(0) : '') + '</div>' +
        (cheap ? '<ul class="small mb-1 ps-3">' + cheap + '</ul>' : '') + warn +
        '<a class="small" href="' + esc(base) + '/" target="_blank" rel="noopener">Open Fuelwise →</a>' +
        '</div></div>';
    }).join('');
  }
  var tz = ''; try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (e) {}
  fetch(base + '/api/summary' + (tz ? '?tz=' + encodeURIComponent(tz) : '')).then(function (r) { return r.json(); }).then(render).catch(function (e) {
    target().innerHTML = '<div class="small text-muted">Fuelwise unavailable (' + esc(e.message) + ')</div>'; });
})();
