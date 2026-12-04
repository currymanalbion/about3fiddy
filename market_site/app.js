'use strict';
/* Desync market page. Data from /api/items (everything buyable, prices already include the tab's sale), /api/me (balance),
 * /api/orders. Buying: "Add to cart" on the cards, then the Cart page -> Check out -> confirm -> POST /api/checkout
 * {lines: [{key, qty, unit (the price shown)}], pay}. The whole cart is bought or nothing; the server re-checks prices,
 * what's left and the balance. The cart is kept in this browser (localStorage, per account) until checkout.
 * No inline styles or scripts (the site's CSP forbids them). */
(function () {
  const $ = id => document.getElementById(id);
  const QN = ['', 'Normal', 'Good', 'Outstanding', 'Excellent', 'Masterpiece'];
  const PAGE = 120;
  const CART_MAX = 25;
  const S = { items: [], me: null, cart: [], view: 'shop', checkout: null, holdHours: 24, f: { q: '', type: 'All', sub: new Set(), tier: new Set(), ench: new Set(), qual: new Set(), place: new Set(), tab: new Set(), sale: false, sort: 'pa' }, shown: PAGE };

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
    return `${it.name} ${it.tier}.${it.enchant} t${it.tier} ${it.type} ${it.sub} ${QN[it.quality] || ''} ${it.place} ${it.tabName}`.toLowerCase();
  }

  function filtered() {
    const f = S.f, words = f.q.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const r = S.items.filter(it => (!words.length || words.every(w => it._h.includes(w)))
      && (f.type === 'All' || it.type === f.type) && (!f.sub.size || f.sub.has(it.sub))
      && (!f.tier.size || f.tier.has(it.tier)) && (!f.ench.size || f.ench.has(it.enchant))
      && (!f.qual.size || f.qual.has(it.quality)) && (!f.place.size || f.place.has(it.place)) && (!f.tab.size || f.tab.has(it.tabName)) && (!f.sale || it.salePct > 0));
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
    const places = [...new Set(S.items.map(i => i.place))].sort();
    $('f-placerow').hidden = places.length < 2 && !f.place.size;     // one location only: nothing to pick
    chips($('f-place'), places, v => v, v => f.place.has(v), v => tg(f.place, v));
    const tabs = [...new Set(S.items.filter(i => !f.place.size || f.place.has(i.place)).map(i => i.tabName))].sort();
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
      <p class="meta where">📍 ${esc(it.place)}</p>
      <p class="meta">${esc(it.tabName)}${it.qty > 1 ? ` · ${k(it.unit)} each` : ''}${it.saleEnds ? ` · sale ends ${esc(it.saleEnds)}` : ''}</p>
      <p class="price">${it.salePct ? `<s>${k(it.full)}</s> ` : ''}<b class="tot">${k(it.unit)}</b></p>
      <div class="row buyrow">${qtyCtl}<button class="add primary" type="button">${inCart(it.key) ? 'Update cart' : 'Add to cart'}</button></div>
      ${inCart(it.key) ? `<p class="meta incart">In cart: ${inCart(it.key).qty}</p>` : ''}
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

  $('grid').addEventListener('click', e => {
    const c = e.target.closest('.card'); if (!c) return;
    const it = item(c.dataset.key); if (!it) return;
    const err = c.querySelector('.err');
    if (e.target.classList.contains('max')) { c.querySelector('.qty').value = it.qty; c.querySelector('.qty').dispatchEvent(new Event('input', { bubbles: true })); return; }
    if (e.target.classList.contains('add')) {
      const n = qtyOf(c, it);
      if (n == null) { err.textContent = `Enter 1 to ${it.qty}`; return; }
      const line = inCart(it.key);
      if (!line && S.cart.length >= CART_MAX) { err.textContent = `A cart holds at most ${CART_MAX} different items.`; return; }
      if (line) { line.qty = n; line.unit = it.unit; } else S.cart.push({ key: it.key, qty: n, unit: it.unit });
      saveCart();
      toast(`${n} × ${it.name} ${line ? 'updated in' : 'added to'} your cart.`);
      render();
    }
  });

  /* ---- cart (kept in this browser per account until checkout) */
  const cartKey = () => `desync-cart-${S.me ? S.me.user.id || S.me.user.name : ''}`;
  function inCart(key) { return S.cart.find(l => l.key === key); }
  function saveCart() {
    try { localStorage.setItem(cartKey(), JSON.stringify(S.cart.map(({ key, qty, unit }) => ({ key, qty, unit })))); } catch (e) { /* private mode */ }
    cartBadge();
  }
  function loadCart() {
    try { S.cart = JSON.parse(localStorage.getItem(cartKey()) || '[]').filter(l => l && typeof l.key === 'string'); } catch (e) { S.cart = []; }
  }
  function cartBadge() {
    const n = S.cart.length, b = $('cart-count');
    b.hidden = !n; b.textContent = n;
  }
  /* Match the cart to what's buyable now: items gone are flagged, quantities over what's left are cut, new prices noted. */
  function cartRows() {
    return S.cart.map(l => {
      const it = item(l.key);
      if (!it) return { l, it: null, note: 'No longer available' };
      let note = '';
      if (l.qty > it.qty) { l.qty = it.qty; note = `Only ${it.qty} left: quantity lowered`; }
      if (l.unit !== it.unit) { note = (note ? note + ' · ' : '') + `Price is now ${full(it.unit)} each (was ${full(l.unit)})`; l.unit = it.unit; }
      return { l, it, note };
    });
  }

  function renderCart() {
    cartBadge();
    if (S.checkout) { $('cart').innerHTML = S.checkout; return; }
    const rows = cartRows(), ok = rows.filter(r => r.it);
    if (!rows.length) { $('cart').innerHTML = '<p class="muted center">Your cart is empty. Add items from the shop.</p>'; return; }
    const total = ok.reduce((t, r) => t + r.it.unit * r.l.qty, 0), have = S.me.balance.balance, gone = rows.length - ok.length;
    $('cart').innerHTML = `<div class="cartlist">${rows.map(({ l, it, note }) => it ? `
      <div class="cline" data-key="${esc(l.key)}">
        <div class="pic small q${it.quality}"><img alt="" src="${pic(it)}"></div>
        <div class="cinfo"><b>${esc(it.name)}</b>
          <span class="meta">${it.tier ? `${it.tier}.${it.enchant} · ` : ''}${it.quality ? QN[it.quality] + ' · ' : ''}📍 ${esc(it.place)} · ${esc(it.tabName)} · ${full(it.unit)} each${it.salePct ? ` (-${it.salePct}%)` : ''}</span>
          ${note ? `<span class="warn">${esc(note)}</span>` : ''}<span class="err"></span></div>
        <div class="cqty"><input class="cq" type="number" min="1" max="${it.qty}" step="1" value="${l.qty}" aria-label="Quantity"><span class="meta">of ${it.qty}</span></div>
        <div class="ctot">${full(it.unit * l.qty)}</div>
        <button class="rm small" type="button" aria-label="Remove">✕</button>
      </div>` : `
      <div class="cline gone" data-key="${esc(l.key)}"><div class="cinfo"><b>${esc(note)}</b><span class="meta">Someone bought it or the tab was taken off the market.</span></div>
        <button class="rm small" type="button" aria-label="Remove">✕</button></div>`).join('')}</div>
      <div class="cartsum">
        <p class="big">Total <b>${full(total)}</b> <span class="muted">· ${ok.length} item${ok.length === 1 ? '' : 's'}</span></p>
        ${gone ? '<p class="warn">Remove the items that are no longer available to check out.</p>' : have >= total
          ? `<p class="muted">Paid from your balance (${full(have)}): payable first, then pending.</p>
             <div class="row"><button class="primary go" data-pay="balance" ${gone ? 'disabled' : ''}>Buy for ${full(total)}</button><button class="clear-cart">Empty cart</button></div>`
          : `<p class="muted">Your balance (${full(have)}) doesn't cover ${full(total)}. Pay <b>${full(total)}</b> silver to an officer in game instead: the items are held for you for ${S.holdHours} hours.</p>
             <div class="row"><button class="primary go" data-pay="silver">Pay with silver</button><button class="clear-cart">Empty cart</button></div>`}
        <p class="err" id="cart-err" role="alert"></p>
      </div>`;
  }

  $('cart').addEventListener('input', e => {
    if (!e.target.classList.contains('cq')) return;
    const row = e.target.closest('.cline'), l = inCart(row.dataset.key), it = item(row.dataset.key), v = Number(e.target.value);
    const err = row.querySelector('.err');
    if (!Number.isInteger(v) || v < 1 || v > it.qty) { err.textContent = `Enter 1 to ${it.qty}`; return; }
    err.textContent = ''; l.qty = v; saveCart();
    clearTimeout(S._ct); S._ct = setTimeout(renderCart, 600);
  });
  $('cart').addEventListener('click', async e => {
    if (e.target.classList.contains('rm')) {
      const key = e.target.closest('.cline').dataset.key;
      S.cart = S.cart.filter(l => l.key !== key); saveCart(); renderCart(); return;
    }
    if (e.target.classList.contains('clear-cart')) { S.cart = []; saveCart(); renderCart(); return; }
    if (e.target.classList.contains('again')) { S.checkout = null; show('shop'); return; }
    if (e.target.classList.contains('go')) {
      const pay = e.target.dataset.pay, box = e.target.closest('.cartsum');
      if (!e.target.classList.contains('sure')) {   // second press confirms
        e.target.classList.add('sure');
        e.target.textContent = pay === 'silver' ? 'Confirm: hold these items for me' : 'Confirm purchase';
        return;
      }
      e.target.disabled = true;
      try {
        const r = await api('/api/checkout', { lines: S.cart.map(({ key, qty, unit }) => ({ key, qty, unit })), pay });
        S.cart = []; saveCart();
        S.checkout = `<div class="done-box"><p class="ok big">${r.pay === 'silver' ? 'Held for you' : 'Bought'} · order #${r.cart}</p>
          <p>${r.orders.map(o => `${o.qty} × ${esc(o.name)}`).join('<br>')}</p>
          <p>${r.pay === 'silver' ? `Pay <b>${full(r.total)}</b> silver to an officer in game${r.holdUntil ? ` before ${new Date(r.holdUntil).toLocaleString()}` : ''}. They'll confirm it and hand you the items.`
            : `<b>${full(r.total)}</b> was taken from your balance. An officer will hand the items to you in game.`}</p>
          <button class="primary again">Back to the shop</button></div>`;
        renderCart();
        toast(`Order #${r.cart} sent to the officers.`);
        refreshSoon();
      } catch (ex) {
        e.target.disabled = false;
        box.querySelector('#cart-err').textContent = ex.message;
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
    $('orders').innerHTML = orders.length ? `<table class="orders"><thead><tr><th>Order</th><th>Item</th><th class="num">Paid</th><th>How</th><th>Status</th><th>When</th></tr></thead><tbody>${orders.map(o => `
      <tr><td>#${o.cart}</td><td>${o.qty} × ${esc(o.name)}${o.quality ? ` <span class="muted">${QN[o.quality]}</span>` : ''}<br><span class="muted">📍 ${esc(o.place)}</span></td>
      <td class="num">${full(o.total)}${o.salePct ? ` <span class="muted">(-${o.salePct}%)</span>` : ''}</td><td>${o.pay === 'silver' ? 'Silver' : 'Balance'}</td>
      <td class="st-${o.status}">${STATUS[o.status]}${o.status === 'held' && o.holdUntil ? ` until ${new Date(o.holdUntil).toLocaleString()}` : ''}</td>
      <td>${new Date(o.createdAt).toLocaleString()}</td></tr>`).join('')}</tbody></table>` : '<p class="muted">No orders yet.</p>';
  }

  function show(view) {
    S.view = view;
    document.querySelectorAll('.views .chip').forEach(x => x.classList.toggle('on', x.dataset.view === view));
    ['shop', 'cart', 'orders'].forEach(v => { $('view-' + v).hidden = v !== view; });
    if (view === 'shop') render();
    if (view === 'cart') renderCart();
    if (view === 'orders') loadOrders().catch(ex => { $('orders').textContent = ex.message; });
  }
  document.querySelector('.views').addEventListener('click', e => {
    const b = e.target.closest('[data-view]'); if (!b) return;
    if (b.dataset.view !== 'cart') S.checkout = null;
    show(b.dataset.view);
  });

  $('q').addEventListener('input', e => { S.f.q = e.target.value; S.shown = PAGE; render(); });
  $('sort').addEventListener('change', e => { S.f.sort = e.target.value; render(); });
  $('clear').addEventListener('click', () => {
    Object.assign(S.f, { q: '', type: 'All', sale: false }); ['sub', 'tier', 'ench', 'qual', 'place', 'tab'].forEach(x => S.f[x].clear());
    $('q').value = ''; S.shown = PAGE; render();
  });
  $('more').addEventListener('click', () => { S.shown += PAGE; render(); });
  $('logout').addEventListener('click', async () => { await api('/api/logout', {}).catch(() => {}); location.href = '/'; });

  async function load() {
    try {
      const [me, data] = await Promise.all([api('/api/me'), api('/api/items')]);
      const first = !S.me;
      S.me = me; S.holdHours = me.holdHours || 24;
      S.items = data.items.map(it => Object.assign(it, { _h: hay(it) }));
      if (first) loadCart();
      balance();
      cartBadge();
      if (S.view === 'shop') render();
      else if (S.view === 'cart' && !document.querySelector('#cart .sure')) renderCart();   // don't redraw under a pending confirm
    } catch (ex) {
      if (ex.message !== 'signed out') toast(ex.message);
    }
  }
  load();
  setInterval(() => { if (!document.hidden) load(); }, 60000);
})();
