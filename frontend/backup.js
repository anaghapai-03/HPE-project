(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  let pass = '', timer = null, history = [];
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; };

  async function api(path, body) {
    const r = await fetch('/backup-api/' + path, {
      method: body ? 'POST' : 'GET',
      headers: { 'X-Admin-Password': pass, 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined });
    const d = await r.json().catch(() => ({ error: 'Agent offline (' + r.status + ')' }));
    if (!r.ok) throw new Error(d.error || 'Request failed');
    return d;
  }

  async function refresh() {
    clearTimeout(timer);
    if (!pass) return;
    try {
      const s = await api('status');
      $('login').hidden = true; $('panel').hidden = false; $('bk-error').hidden = true;
      $('s-storage').textContent = s.storage ? 'Available' : 'Unavailable';
      $('s-last').textContent = s.last_good ? new Date(s.last_good_ts * 1000).toLocaleString() : 'None';
      $('s-restore').textContent = s.restore_result || 'Never run';
      $('s-restore-name').textContent = s.restore_backup || '';
      $('freeze').hidden = !s.freeze;
      const j = s.job;
      $('start').disabled = j.running;
      $('job').textContent = j.message ? (j.kind === 'restore' ? 'Restore test: ' : 'Backup: ') + j.message : '';
      document.querySelectorAll('.steps div').forEach((d, i) => {
        d.style.borderColor = i < j.stage ? (j.ok === false && i === j.stage - 1 ? 'var(--error)' : 'var(--ok)') : 'var(--line)';
      });
      const body = $('bk-body'); body.textContent = '';
      s.backups.forEach((b) => {
        const tr = el('tr');
        [b.name, new Date(b.created).toLocaleString(), b.phase || ''].forEach((t) => tr.appendChild(el('td', '', t)));
        body.appendChild(tr);
      });
    } catch (e) {
      $('bk-error').textContent = e.message; $('bk-error').hidden = false;
      if (e.message === 'Wrong password') { pass = ''; $('login').hidden = false; $('panel').hidden = true; return; }
    }
    timer = setTimeout(refresh, 8000);
  }

  async function run(path, body) {
    try { await api(path, body || {}); } catch (e) { alert(e.message); }
    refresh();
  }

  $('login').onsubmit = (e) => { e.preventDefault(); pass = $('pw').value; $('pw').value = ''; refresh(); };
  $('start').onclick = () => { if (confirm('Start a backup now?')) run('backup'); };

  $('rt-form').onsubmit = async (e) => {
    e.preventDefault();
    const q = $('rt-input').value.trim(); if (!q) return;
    const thread = $('rt-thread'), btn = $('rt-send');
    thread.appendChild(el('div', 'qa-question', q)); $('rt-input').value = ''; btn.disabled = true;
    const wait = el('div', 'thinking', 'Checking…'); thread.appendChild(wait);
    history.push({ role: 'user', content: q });
    try {
      const d = await api('chat', { history });
      history.push({ role: 'assistant', content: d.reply });
      const card = el('div', 'answer-card'); card.appendChild(el('div', '', d.reply));
      if (d.proposal) {
        const b = el('button', 'btn', 'Approve test of ' + d.proposal);
        b.onclick = () => {
          if (!confirm('Restore ' + d.proposal + ' into the test area? Anything already there is deleted.')) return;
          b.disabled = true; run('restore', { backup: d.proposal });
        };
        card.appendChild(b);
      }
      thread.appendChild(card);
    } catch (err) { history.pop(); thread.appendChild(el('div', 'answer-card', err.message)); }
    wait.remove(); btn.disabled = false;
  };
})();
