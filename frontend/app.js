/* ============================================================
   Paperstack — Application Logic
   ============================================================ */

(function () {
  'use strict';

  // ---- Configuration ----
  const API_BASE = window.PAPERSTACK_API || '/api';

  // ---- State ----
  let currentDocumentId = null;
  let documentIds = [];
  let currentFilename = null;
  let isUploading = false;
  let isAsking = false;
  let isEditing = false;

  // ---- Allowed file types & size ----
  const ALLOWED_EXTENSIONS = ['pdf', 'docx', 'pptx', 'txt'];
  const MAX_SIZE_MB = 25;
  const MAX_SIZE_BYTES = MAX_SIZE_MB * 1024 * 1024;

  // ---- DOM refs ----
  const uploadZone      = document.getElementById('upload-zone');
  const fileInput        = document.getElementById('file-input');
  const uploadStatus     = document.getElementById('upload-status');
  const statusIcon       = document.getElementById('status-icon');
  const statusText       = document.getElementById('status-text');
  const docBanner        = document.getElementById('doc-banner');
  const docName          = document.getElementById('doc-name');
  const docMeta          = document.getElementById('doc-meta');
  const changeBtn       = document.getElementById('change-doc-btn');

  const editSection     = document.getElementById('edit-section');
  const editForm        = document.getElementById('edit-form');
  const editInput       = document.getElementById('edit-input');
  const editBtn         = document.getElementById('edit-btn');
  const editStatus      = document.getElementById('edit-status');
  const editStatusText  = document.getElementById('edit-status-text');

  const askSection      = document.getElementById('ask-section');
  const askForm          = document.getElementById('ask-form');
  const askInput         = document.getElementById('ask-input');
  const askBtn           = document.getElementById('ask-btn');
  const qaThread         = document.getElementById('qa-thread');
  const emptyState       = document.getElementById('empty-state');
  const toastEl          = document.getElementById('toast');

  // ---- File validation ----
  function getExtension(filename) {
    return (filename || '').toLowerCase().split('.').pop();
  }

  function validateFile(file) {
    if (!file) return 'No file selected.';
    const ext = getExtension(file.name);
    if (!ALLOWED_EXTENSIONS.includes(ext)) {
      return `Cannot read .${ext} files — try a PDF, DOCX, PPTX, or plain text file.`;
    }
    if (file.size > MAX_SIZE_BYTES) {
      return `That file is too large (limit is ${MAX_SIZE_MB} MB).`;
    }
    return null;
  }

  // ---- Toast notifications ----
  let toastTimer = null;
  function showToast(message, type) {
    clearTimeout(toastTimer);
    toastEl.textContent = message;
    toastEl.className = 'toast toast-' + type + ' visible';
    toastTimer = setTimeout(() => {
      toastEl.classList.remove('visible');
    }, 4000);
  }

  // ---- Upload status ----
  function setUploadStatus(state, message) {
    uploadStatus.className = 'upload-status visible ' + state;
    statusText.textContent = message;
    if (state === 'loading') {
      statusIcon.innerHTML = '<span class="spinner"></span>';
    } else if (state === 'success') {
      statusIcon.textContent = '✓';
    } else if (state === 'error') {
      statusIcon.textContent = '✗';
    }
  }

  function hideUploadStatus() {
    uploadStatus.className = 'upload-status';
  }

  // ---- Multi-file upload ----
  async function uploadFiles(files) {
    const list = Array.from(files);
    if (!list.length) return;
    if (list.length === 1) {
      documentIds = [];
      await uploadFile(list[0]);
      return;
    }
    const ids = [], names = [];
    for (let i = 0; i < list.length; i++) {
      const before = currentDocumentId;
      isUploading = true;
      await uploadFile(list[i]);
      if (currentDocumentId && currentDocumentId !== before) {
        ids.push(currentDocumentId);
        names.push(currentFilename);
      }
    }
    isUploading = false;
    fileInput.value = '';
    if (ids.length > 1) {
      documentIds = ids;
      currentDocumentId = ids[0];
      currentFilename = names[0];
      docName.textContent = ids.length + ' documents';
      docMeta.textContent = names.join(', ');
      hideEditSection();
      clearQAThread();
      showAskSection();
    } else {
      documentIds = ids.slice();
    }
    setUploadStatus(ids.length === list.length ? 'success' : 'error',
      ids.length + ' of ' + list.length + ' documents are ready');
    if (window.onDocsChanged && ids.length) window.onDocsChanged(ids[0]);
  }

  // ---- Upload flow ----
  async function uploadFile(file) {
    const error = validateFile(file);
    if (error) {
      setUploadStatus('error', error);
      return;
    }

    isUploading = true;
    setUploadStatus('loading', 'Reading your document…');

    const formData = new FormData();
    formData.append('file', file);

    try {
      const resp = await fetch(`${API_BASE}/upload`, {
        method: 'POST',
        body: formData,
      });

      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        const msg = body.detail || `Upload failed (${resp.status})`;
        throw new Error(msg);
      }

      const data = await resp.json();
      currentDocumentId = data.document_id;
      currentFilename = data.filename;

      setUploadStatus('success', `"${data.filename}" is ready — ${data.chunks_indexed} sections indexed`);
      showDocBanner(data.filename, data.chunks_indexed);
      showAskSection();
      showEditSection();
      clearQAThread();
      if (window.onDocsChanged) window.onDocsChanged(data.document_id);

    } catch (err) {
      const message = err.message.includes('Failed to fetch')
        ? 'Couldnt reach the server — is the backend running?'
        : err.message;
      setUploadStatus('error', message);
    } finally {
      isUploading = false;
      // Reset file input so the same file can be re-uploaded
      fileInput.value = '';
    }
  }

  // ---- Doc banner ----
  function showDocBanner(filename, chunks) {
    docName.textContent = filename;
    docMeta.textContent = `${chunks} section${chunks !== 1 ? 's' : ''} indexed`;
    docBanner.classList.add('visible');
  }

  // ---- Edit document flow ----

  function showEditSection() {
    editSection.classList.add('visible');
  }

  function hideEditSection() {
    editSection.classList.remove('visible');
  }

  function setEditStatus(message, state) {
    editStatus.className = 'edit-status visible ' + state;
      editStatusText.textContent = message;
  }

  async function editDocument(instruction) {
    if (isEditing || !currentDocumentId || !instruction.trim()) {
      return;
    }

    isEditing = true;

    editBtn.disabled = true;
    editInput.disabled = true;

    setEditStatus('Updating your document…', 'loading');

    try {
      const payload = {
        document_id: currentDocumentId,
        instruction: instruction.trim()
      };

      const resp = await fetch(`${API_BASE}/edit`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json'
        },
       body: JSON.stringify(payload)
      });

     if (!resp.ok) {
       const body = await resp.json().catch(() => ({}));

       throw new Error(
          body.detail || `Edit failed (${resp.status})`
        );
     }

      const data = await resp.json();

        setEditStatus(
        `"${data.filename}" was updated successfully.`,
        'success'
      );

    // Clear previous Q&A because the document has changed
      clearQAThread();

    // Keep the same document ID because the backend
    // updates the existing document.
      currentDocumentId = data.document_id;
      currentFilename = data.filename;

    // Keep the document banner visible.
      docName.textContent = data.filename;
      docMeta.textContent = 'Updated';

      editInput.value = '';

    } catch (err) {

      const message = err.message.includes('Failed to fetch')
        ? 'Couldnt reach the server — is the backend running?'
        : err.message;

      setEditStatus(message, 'error');

    } finally {

      isEditing = false;

      editBtn.disabled = false;
      editInput.disabled = false;

      editInput.focus();
    }
  }

  function hideDocBanner() {
    docBanner.classList.remove('visible');
    hideEditSection();
    currentDocumentId = null;
    currentFilename = null;
  }

  // ---- Ask section ----
  function showAskSection() {
    askSection.classList.add('visible');
    askInput.focus();
  }

  function hideAskSection() {
    askSection.classList.remove('visible');
  }

  function clearQAThread() {
    qaThread.innerHTML = '';
    emptyState.style.display = 'block';
  }

  // ---- Ask flow ----
  async function askQuestion(question) {
    if (isAsking || !question.trim()) return;

    isAsking = true;
    askBtn.disabled = true;
    askInput.disabled = true;
    emptyState.style.display = 'none';

    // Add question to thread
    const pairEl = document.createElement('div');
    pairEl.className = 'qa-pair';
    pairEl.innerHTML = `
      <div class="qa-question">
        <span class="qa-question-label">Q:</span>
        <span>${escapeHtml(question)}</span>
      </div>
    `;

    // Add thinking indicator
    const thinkingEl = document.createElement('div');
    thinkingEl.className = 'thinking';
    thinkingEl.innerHTML = `
      <div class="thinking-dots"><span></span><span></span><span></span></div>
      Leafing through the pages…
    `;
    pairEl.appendChild(thinkingEl);
    qaThread.appendChild(pairEl);
    pairEl.scrollIntoView({ behavior: 'smooth', block: 'end' });

    try {
      const payload = { question: question.trim() };
      if (documentIds.length > 1 && documentIds[0] === currentDocumentId) {
        payload.document_ids = documentIds;
        payload.document_id = documentIds[0];
      } else if (currentDocumentId) {
        payload.document_id = currentDocumentId;
      }

      const resp = await fetch(`${API_BASE}/ask`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });

      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}));
        throw new Error(body.detail || `Something went wrong (${resp.status})`);
      }

      const data = await resp.json();

      // Replace thinking with answer
      thinkingEl.remove();
      const answerEl = createAnswerCard(data.answer, data.sources);
      pairEl.appendChild(answerEl);

    } catch (err) {
      thinkingEl.remove();
      const message = err.message.includes('Failed to fetch')
        ? 'Couldnt reach the server — is the backend running?'
        : err.message;
      const errorEl = document.createElement('div');
      errorEl.className = 'answer-card';
      errorEl.style.borderLeftColor = 'var(--error)';
      errorEl.textContent = message;
      pairEl.appendChild(errorEl);
    } finally {
      isAsking = false;
      askBtn.disabled = false;
      askInput.disabled = false;
      askInput.value = '';
      askInput.focus();
    }
  }

  function createAnswerCard(answer, sources) {
    const card = document.createElement('div');
    card.className = 'answer-card';

    // Answer text
    const textEl = document.createElement('div');
    textEl.textContent = answer;
    card.appendChild(textEl);

    // Sources
    if (sources && sources.length > 0) {
      const sourcesEl = document.createElement('div');
      sourcesEl.className = 'answer-sources';
      sourcesEl.innerHTML = `<span class="answer-sources-label">Sources:</span>`;
      sources.forEach(src => {
        const chip = document.createElement('span');
        chip.className = 'source-chip';
        chip.textContent = src;
        sourcesEl.appendChild(chip);
      });
      card.appendChild(sourcesEl);
    }

    return card;
  }

  // ---- Helpers ----
  function escapeHtml(str) {
    const el = document.createElement('span');
    el.textContent = str;
    return el.innerHTML;
  }

  // ---- Event listeners ----

  // Drag & drop
  uploadZone.addEventListener('dragover', (e) => {
    e.preventDefault();
    uploadZone.classList.add('drag-over');
  });

  uploadZone.addEventListener('dragleave', () => {
    uploadZone.classList.remove('drag-over');
  });

  uploadZone.addEventListener('drop', (e) => {
    e.preventDefault();
    uploadZone.classList.remove('drag-over');
    const files = e.dataTransfer.files;
    if (files.length && !isUploading) {
      uploadFiles(files);
    }
  });

  // Click-to-browse
  fileInput.addEventListener('change', () => {
    const files = fileInput.files;
    if (files.length && !isUploading) {
      uploadFiles(files);
    }
  });

  // Change document
  changeBtn.addEventListener('click', () => {
    hideDocBanner();
    hideAskSection();
    hideUploadStatus();
    clearQAThread();
    uploadZone.scrollIntoView({ behavior: 'smooth' });
  });

  // Ask form
  askForm.addEventListener('submit', (e) => {
    e.preventDefault();
    const question = askInput.value.trim();
    if (question) {
      askQuestion(question);
    }
  });

  // Edit form
  editForm.addEventListener('submit', (e) => {
    e.preventDefault();

    const instruction = editInput.value.trim();

    if (instruction) {
      editDocument(instruction);
    }
  });

  // Keyboard: Enter in input to submit (already handled by form submit)
  // Keyboard: allow dropping focus on Escape
  askInput.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      askInput.blur();
    }
  });

  window.PS = {
    open(id, name, history) {
      documentIds = [id];
      currentDocumentId = id;
      currentFilename = name;
      docName.textContent = name;
      docMeta.textContent = history.length + ' question' + (history.length !== 1 ? 's' : '') + ' so far';
      docBanner.classList.add('visible');
      hideUploadStatus();
      showEditSection();
      showAskSection();
      clearQAThread();
      if (history.length) {
        emptyState.style.display = 'none';
        history.forEach(h => {
          const pair = document.createElement('div');
          pair.className = 'qa-pair';
          pair.innerHTML = '<div class="qa-question"><span class="qa-question-label">Q:</span><span>' + escapeHtml(h.question) + '</span></div>';
          pair.appendChild(createAnswerCard(h.answer, []));
          qaThread.appendChild(pair);
        });
      }
    }
  };

})();
