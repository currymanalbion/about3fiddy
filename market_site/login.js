'use strict';
(function () {
  const $ = id => document.getElementById(id);
  if (new URLSearchParams(location.search).get('link') === 'expired') $('expired').hidden = false;
  ['name', 'password'].forEach(id => $(id).addEventListener('input', () => { $('error').textContent = ''; }));
  $('login-form').addEventListener('submit', async e => {
    e.preventDefault();
    const name = $('name').value.trim().replace(/^@/, ''), password = $('password').value.trim();
    if (!name || !password) { $('error').textContent = 'Enter your Discord username and the password from /market.'; return; }
    const btn = e.submitter || document.querySelector('button[type=submit]');
    btn.disabled = true;
    try {
      const r = await fetch('/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Market': '1' }, body: JSON.stringify({ name, password }) });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) { $('error').textContent = j.error || 'Sign-in failed.'; return; }
      location.href = '/';
    } catch (_) {
      $('error').textContent = "Couldn't reach the market. Check your connection and try again.";
    } finally {
      btn.disabled = false;
    }
  });
})();
