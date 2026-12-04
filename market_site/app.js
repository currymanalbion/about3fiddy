'use strict';
/* Desync market page. Data from /api/items (everything buyable, prices already include the tab's sale), /api/me (balance),
 * /api/orders. Buying: Buy -> confirm -> POST /api/buy {key, qty, unit (the price shown), pay}. The server re-checks the
 * price, what's left and the balance. No inline styles or scripts (the site's CSP forbids them). */
(function () {
  const $ = id => document.getElementById(id);
  const QN = ['', 'Normal', 'Good', 'Outstanding', 'Excellent', 'Masterpiece'];
  const PAGE = 120;
  const S = { items: [], me: null, holdHours: 24, f: { q: '', type: 'All', sub: new Set(), tier: new Set(), ench: new Set(), qual: new Set(), tab: new Set(), sale: false, sort: 'pa' }, shown: PAGE };

  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const k = n => (n >= 1e6 ? (n / 1e6).toFixed(2).replace(/\.?0+$/, '') + 'm' : n >= 1000 ? (n / 1000).toFixed(n % 1000 ? 1 : 0).replace(/\.0$/, '') + 'k' : String(n));
  const full = n => Math.round(n).toLocaleString('en-US');
  const pic = it => `https://render.albiononline.com/v1/item/${encodeURIComponent(it.uniqueName)}.png?quality=${it.quality || 1}&size=128`;
  const stack = it => it.qty > 10;

  async function api(path, body) {
    const r = await fetch(path, body ? { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Market': '1' }, body: JSON.stringify(body) } : {});
    if (r.status === 401) { location.href = '/'; throw new Error('signed out'); }
    const j = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(j.error || `Something went wrong (HTTP ${r.status})`); e.data = j; e.status = r.status; throw e; }
    return j;
  }

  let toastTimer;
  function toast(msg) {
    const t = $('toast');
    t.textContent = msg; t.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, 5000);
  }

  function balance() {
    const b = S.me.balance;
    $('b-pay').textContent = full(b.payable);
    $('b-pen').textContent = full(b.pve + b.pvp);
    $('who').textContent = S.me.user.display;
  }

  /* ---- filters */
  function chips(el, vals, label, on, toggle) {
    el.innerHTML = vals.map((v, i) => `<button class="chip${on(v) ? ' on' : ''}" data-i="${i}">${esc(label(v))}</button>`).join('');
    el.onclick = e => { const b = e.target.closest('[data-i]'); if (b) { toggle(vals[+b.dataset.i]); S.shown = PAGE; render(); } };
  }
  const tg = (set, v) => (set.has(v) ? set.delete(v) : set.add(v));
  const noQuality = t => ['Potions', 'Food', 'Materials', 'Artifacts', 'Farming', 'Furniture', 'Other'].includes(t);

  function hay(it) {
    return `${it.name} ${it.tier}.${it.enchant} t${it.tier} ${it.type} ${it.sub} ${QN[it.quality] || ''} ${it.tabName}`.toLowerCase();
  }

  function filtered() {
    const f = S.f, words = f.q.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const r = S.items.filter(it => (!words.length || words.every(w => it._h.includes(w)))
      && (f.type === 'All' || it.type === f.type) && (!f.sub.size || f.sub.has(it.sub))
      && (!f.tier.size || f.tier.has(it.tier)) && (!f.ench.size || f.ench.has(it.enchant))
      && (!f.qual.size || f.qual.has(it.quality)) && (!f.tab.size || f.tab.has(it.tabName)) && (!f.sale || it.salePct > 0));
    const by = { pa: (a, b) => a.unit - b.unit, pd: (a, b) => b.unit - a.unit, t: (a, b) => (b.tier + b.enchant / 10) - (a.tier + a.enchant / 10) || b.unit - a.unit,
      n: (a, b) => a.name.localeCompare(b.name), s: (a, b) => b.salePct - a.salePct || a.unit - b.unit }[f.sort];
    return r.sort(by);
  }

  function renderFilters() {
    const f = S.f, types = [...new Set(S.items.map(i => i.type))].sort();
    chips($('f-type'), ['All', ...types, ...(S.items.some(i => i.salePct) ? ['On sale'] : [])],
      v => v, v => (v === 'On sale' ? f.sale : f.type === v),
      v => { if (v === 'On sale') { f.sale = !f.sale; return; } f.type = v; f.sub.clear(); if (noQuality(v)) f.qual.clear(); });
    const subs = [...new Set(S.items.filter(i => i.type === f.type).map(i => i.sub))].sort();
    $('f-subrow').hidden = f.type === 'All' || subs.length < 2;
    chips($('f-sub'), subs, v => v, v => f.sub.has(v), v => tg(f.sub, v));
    const tiers = [...new Set(S.items.map(i => i.tier).filter(Boolean))].sort((a, b) => a - b);
    chips($('f-tier'), tiers, v => 'T' + v, v => f.tier.has(v), v => tg(f.tier, v));
    chips($('f-ench'), [0, 1, 2, 3, 4], v => '.' + v, v => f.ench.has(v), v => tg(f.ench, v));
    $('f-qrow').hidden = noQuality(f.type);
    chips($('f-qual'), [1, 2, 3, 4, 5], v => QN[v], v => f.qual.has(v), v => tg(f.qual, v));
    const tabs = [...new Set(S.items.map(i => i.tabName))].sort();
    chips($('f-tab'), tabs, v => v, v => f.tab.has(v), v => tg(f.tab, v));
  }

  /* ---- cards */
  function card(it) {
    const qtyCtl = stack(it)
      ? `<input class="qty" type="number" min="1" max="${it.qty}" step="1" value="1" aria-label="Quantity"><button class="max small" type="button">Max</button>`
      : `<select class="qty" aria-label="Quantity">${Array.from({ length: it.qty }, (_, j) => `<option>${j + 1}</option>`).join('')}</select>`;
    return `<article class="card" data-key="${esc(it.key)}">
      <div class="pic q${it.quality}"><img loading="lazy" alt="" src="${pic(it)}">
        ${it.tier ? `<span class="tier e${it.enchant}">${it.tier}.${it.enchant}</span>` : ''}
        ${it.qty > 1 ? `<span class="stack">${it.qty}</span>` : ''}
        ${it.salePct ? `<span class="off">-${it.salePct}%</span>` : ''}</div>
      <h3>${esc(it.name)}</h3>
      <p class="meta">${esc(it.sub)}${it.quality ? ' · ' + QN[it.quality] : ''}</p>
      <p class="meta">${esc(it.tabName)}${it.qty > 1 ? ` · ${k(it.unit)} each` : ''}${it.saleEnds ? ` · sale ends ${esc(it.saleEnds)}` : ''}</p>
      <p class="price">${it.salePct ? `<s>${k(it.full)}</s> ` : ''}<b class="tot">${k(it.unit)}</b></p>
      <div class="row buyrow">${qtyCtl}<button class="buy primary" type="button">Buy</button></div>
      <p class="err" role="alert"></p>
    </article>`;
  }

  function render() {
    renderFilters();
    const list = filtered();
    $('count').textContent = `${list.length} of ${S.items.length} items`;
    $('empty').hidden = list.length > 0;
    $('grid').innerHTML = list.slice(0, S.shown).map(card).join('');
    $('more-wrap').hidden = list.length <= S.shown;
  }

  function qtyOf(el, it) {
    const v = Number(el.querySelector('.qty').value);
    return Number.isInteger(v) && v >= 1 && v <= it.qty ? v : null;
  }

  function item(key) { return S.items.find(i => i.key === key); }

  $('grid').addEventListener('input', e => {
    const c = e.target.closest('.card'); if (!c || !e.target.classList.contains('qty')) return;
    const it = item(c.dataset.key), n = qtyOf(c, it), err = c.querySelector('.err');
    if (n == null) { err.textContent = `Enter 1 to ${it.qty}`; return; }
    err.textContent = '';
    c.querySelector('.tot').textContent = k(it.unit * n);
  });
  $('grid').addEventListener('change', e => { if (e.target.classList.contains('qty')) e.target.dispatchEvent(new Event('input', { bubbles: true })); });

  $('grid').addEventListener('click', async e => {
    const c = e.target.closest('.card'); if (!c) return;
    const it = item(c.dataset.key); if (!it) return;
    const err = c.querySelector('.err'), row = c.querySelector('.buyrow');
    if (e.target.classList.contains('max')) { c.querySelector('.qty').value = it.qty; c.querySelector('.qty').dispatchEvent(new Event('input', { bubbles: true })); return; }
    if (e.target.classList.contains('buy')) {
      const n = qtyOf(c, it);
      if (n == null) { err.textContent = `Enter 1 to ${it.qty}`; return; }
      const total = it.unit * n, have = S.me.balance.balance;
      c.dataset.qty = n;
      row.hidden = true;
      const box = document.createElement('div');
      box.className = 'confirm';
      box.innerHTML = have >= total
        ? `<p>Buy ${n} × ${esc(it.name)} for <b>${full(total)}</b>? Taken from payable first, then pending.</p>
           <div class="row"><button class="primary go" data-pay="balance">Confirm</button><button class="no">Cancel</button></div>`
        : `<p>Your balance (${full(have)}) doesn't cover <b>${full(total)}</b>. Pay ${full(total)} silver to an officer in game instead: the item is held for you for ${S.holdHours} hours.</p>
           <div class="row"><button class="primary go" data-pay="silver">Pay with silver</button><button class="no">Cancel</button></div>`;
      c.insertBefore(box, err);
      return;
    }
    if (e.target.classList.contains('no')) { c.querySelector('.confirm').remove(); row.hidden = false; err.textContent = ''; return; }
    if (e.target.classList.contains('go')) {
      e.target.disabled = true;
      try {
        const r = await api('/api/buy', { key: it.key, qty: Number(c.dataset.qty), unit: it.unit, pay: e.target.dataset.pay });
        const o = r.order;
        const box = c.querySelector('.confirm');
        box.className = 'done';   // no longer "confirming": the next refresh may redraw the shop
        box.innerHTML =`<p class="ok">${o.pay === 'silver' ? `Held for you · order #${o.id}. Pay ${full(o.total)} silver to an officer in game.` : `Bought · order #${o.id}. An officer will hand it to you in game.`}</p>`;
        toast(`Order #${o.id} sent to the officers.`);
        it.qty -= o.qty;
        refreshSoon();
      } catch (ex) {
        e.target.disabled = false;
        err.textContent = ex.message;
        if (ex.status === 409 || ex.status === 402) refreshSoon();
      }
    }
  });

  let refreshTimer;
  function refreshSoon() { clearTimeout(refreshTimer); refreshTimer = setTimeout(load, 2500); }

  /* ---- orders */
  const STATUS = { paid: 'Waiting to be handed over', held: 'Waiting for your silver', delivered: 'Delivered', refunded: 'Refunded (not available)', cancelled: 'Cancelled' };
  async function loadOrders() {
    const { orders } = await api('/api/orders');
    $('orders').innerHTML = orders.length ? `<table class="orders"><thead><tr><th>#</th><th>Item</th><th class="num">Paid</th><th>How</th><th>Status</th><th>When</th></tr></thead><tbody>${orders.map(o => `
      <tr><td>${o.id}</td><td>${o.qty} × ${esc(o.name)}${o.quality ? ` <span class="muted">${QN[o.quality]}</span>` : ''}</td>
      <td class="num">${full(o.total)}${o.salePct ? ` <span class="muted">(-${o.salePct}%)</span>` : ''}</td><td>${o.pay === 'silver' ? 'Silver' : 'Balance'}</td>
      <td class="st-${o.status}">${STATUS[o.status]}${o.status === 'held' && o.holdUntil ? ` until ${new Date(o.holdUntil).toLocaleString()}` : ''}</td>
      <td>${new Date(o.createdAt).toLocaleString()}</td></tr>`).join('')}</tbody></table>` : '<p class="muted">No orders yet.</p>';
  }

  document.querySelector('.views').addEventListener('click', e => {
    const b = e.target.closest('[data-view]'); if (!b) return;
    document.querySelectorAll('.views .chip').forEach(x => x.classList.toggle('on', x === b));
    $('view-shop').hidden = b.dataset.view !== 'shop';
    $('view-orders').hidden = b.dataset.view !== 'orders';
    if (b.dataset.view === 'orders') loadOrders().catch(ex => { $('orders').textContent = ex.message; });
  });

  $('q').addEventListener('input', e => { S.f.q = e.target.value; S.shown = PAGE; render(); });
  $('sort').addEventListener('change', e => { S.f.sort = e.target.value; render(); });
  $('clear').addEventListener('click', () => {
    Object.assign(S.f, { q: '', type: 'All', sale: false }); ['sub', 'tier', 'ench', 'qual', 'tab'].forEach(x => S.f[x].clear());
    $('q').value = ''; S.shown = PAGE; render();
  });
  $('more').addEventListener('click', () => { S.shown += PAGE; render(); });
  $('logout').addEventListener('click', async () => { await api('/api/logout', {}).catch(() => {}); location.href = '/'; });

  async function load() {
    try {
      const [me, data] = await Promise.all([api('/api/me'), api('/api/items')]);
      S.me = me; S.holdHours = me.holdHours || 24;
      S.items = data.items.map(it => Object.assign(it, { _h: hay(it) }));
      balance();
      const open = document.querySelector('.card .confirm');   // don't wipe a purchase someone is confirming
      if (!open) render();
    } catch (ex) {
      if (ex.message !== 'signed out') toast(ex.message);
    }
  }
  load();
  setInterval(() => { if (!document.hidden) load(); }, 60000);
})();
