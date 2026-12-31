(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const chatView = $('chat-view'), docsView = $('docs-view'), backupView = $('backup-view');
  const list = $('chat-list'), body = $('docs-body');
  let docs = [];

  function fmt(iso) {
    const d = new Date(iso);
    return isNaN(d) ? '' : d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
  }

  async function load() {
    try {
      const r = await fetch('/api/documents');
      docs = r.ok ? await r.json() : [];
    } catch (e) { docs = []; }
    renderList();
    renderTable();
  }

  function currentId() {
    const m = location.hash.match(/^#\/chat\/([A-Za-z0-9]+)/);
    return m ? m[1] : null;
  }

  function renderList() {
    list.innerHTML = '';
    if (!docs.length) {
      const e = document.createElement('div');
      e.className = 'chat-empty';
      e.textContent = 'No chats yet. Upload a document.';
      list.appendChild(e);
      return;
    }
    const cur = currentId();
    docs.forEach((d) => {
      const a = document.createElement('a');
      a.className = 'chat-item' + (d.document_id === cur ? ' active' : '');
      a.href = '#/chat/' + d.document_id;
      a.textContent = d.filename;
      a.title = d.filename;
      list.appendChild(a);
    });
  }

  function renderTable() {
    body.innerHTML = '';
    if (!docs.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 4;
      td.textContent = 'No documents uploaded yet.';
      tr.appendChild(td);
      body.appendChild(tr);
      return;
    }
    docs.forEach((d) => {
      const tr = document.createElement('tr');
      [d.filename, fmt(d.created), String(d.questions)].forEach((t) => {
        const td = document.createElement('td');
        td.textContent = t;
        tr.appendChild(td);
      });
      const act = document.createElement('td');
      const open = document.createElement('button');
      open.className = 'row-btn';
      open.textContent = 'Open';
      open.onclick = () => { location.hash = '#/chat/' + d.document_id; };
      const edit = document.createElement('button');
      edit.className = 'row-btn';
      edit.textContent = 'Edit';
      edit.onclick = () => {
        location.hash = '#/chat/' + d.document_id;
        setTimeout(() => { const i = $('edit-input'); if (i) i.focus(); }, 600);
      };
      act.appendChild(open);
      act.appendChild(edit);
      tr.appendChild(act);
      body.appendChild(tr);
    });
  }

  async function openChat(id) {
    const d = docs.find((x) => x.document_id === id);
    let history = [];
    try {
      const r = await fetch('/api/history/' + id);
      if (r.ok) history = await r.json();
    } catch (e) {}
    window.PS.open(id, d ? d.filename : 'Document', history);
  }

  async function route() {
    const h = location.hash;
    const tab = h.startsWith('#/documents') ? 'nav-docs' : h.startsWith('#/backup') ? 'nav-backup' : 'nav-chat';
    document.querySelectorAll('.nav').forEach((a) => a.classList.toggle('active', a.id === tab));
    backupView.hidden = tab !== 'nav-backup';
    if (tab === 'nav-backup') {
      chatView.hidden = true;
      docsView.hidden = true;
      return;
    }
    if (h.startsWith('#/documents')) {
      chatView.hidden = true;
      docsView.hidden = false;
      await load();
      return;
    }
    docsView.hidden = true;
    chatView.hidden = false;
    const id = currentId();
    if (id) {
      if (!docs.find((x) => x.document_id === id)) await load();
      await openChat(id);
    } else {
      const b = $('change-doc-btn');
      if (b) b.click();
    }
    renderList();
  }

  window.onDocsChanged = async (id) => {
    await load();
    history.replaceState(null, '', '#/chat/' + id);
    renderList();
  };

  window.addEventListener('hashchange', route);
  load().then(route);
})();
