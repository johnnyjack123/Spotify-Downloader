'use strict';

const AUDIO_EXTENSIONS = ['.flac', '.wav', '.m4a', '.mp3', '.ogg', '.opus', '.aiff', '.aif', '.ape', '.wv'];
const IMAGE_EXTENSIONS = ['.jpg', '.jpeg', '.png'];

/**
 * Creates a DOM element with optional class names and text content.
 *
 * @param {string} tag - Tag name.
 * @param {string} [className] - Space separated class names.
 * @param {string} [text] - Text content (set via textContent, never parsed as HTML).
 * @returns {HTMLElement} The new element.
 */
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  if (text !== undefined) {
    node.textContent = text;
  }
  return node;
}

/**
 * Fetches JSON and throws with the server's error message on non-2xx responses.
 *
 * @param {string} url - Request URL.
 * @param {RequestInit} [options] - Fetch options.
 * @returns {Promise<any>} The parsed JSON body.
 * @throws {Error} If the request fails or the server returns an error status.
 */
async function fetchJson(url, options) {
  const response = await fetch(url, Object.assign({ credentials: 'same-origin' }, options));
  let body = null;
  try {
    body = await response.json();
  } catch (e) {
    body = null;
  }
  if (!response.ok) {
    throw new Error((body && body.error) || `HTTP ${response.status}`);
  }
  return body;
}

/**
 * Sets a progress bar element's width.
 *
 * @param {Element|null} container - Element containing a `.bar` child.
 * @param {number} done - Completed units.
 * @param {number} total - Total units; 0 renders an empty bar.
 */
function setProgress(container, done, total) {
  const bar = container && container.querySelector('.bar');
  if (bar) {
    bar.style.width = total ? `${Math.min(100, Math.round((100 * done) / total))}%` : '0%';
  }
}

function initConfirmForms() {
  document.querySelectorAll('form[data-confirm]').forEach((form) => {
    form.addEventListener('submit', (event) => {
      if (!window.confirm(form.dataset.confirm)) {
        event.preventDefault();
      }
    });
  });
}

function initCurrentJobPolling() {
  const indicator = document.getElementById('job-indicator');
  const live = document.querySelector('[data-poll-live]');
  if (!indicator && !live) {
    return;
  }
  const tick = async () => {
    let data;
    try {
      data = await fetchJson('/api/jobs/current');
    } catch (e) {
      return;
    }
    const job = data.job;
    if (indicator) {
      indicator.classList.toggle('hidden', !job);
      if (job) {
        indicator.href = `/jobs/${job.id}`;
        const queued = data.queued ? ` (+${data.queued} wartend)` : '';
        indicator.querySelector('.job-indicator-text').textContent = `${job.title}${queued}`;
        setProgress(indicator.querySelector('.progress'), job.progress, job.total);
      }
    }
    if (live) {
      live.querySelector('.live-empty').classList.toggle('hidden', !!job);
      live.querySelector('.live-body').classList.toggle('hidden', !job);
      if (job) {
        live.querySelector('.live-title').textContent = job.title;
        live.querySelector('.live-link').href = `/jobs/${job.id}`;
        live.querySelector('.live-note').textContent = `${job.progress} / ${job.total} ${job.note || ''}`;
        setProgress(live.querySelector('.progress'), job.progress, job.total);
        const log = live.querySelector('.live-log');
        log.textContent = job.log.join('\n');
        log.scrollTop = log.scrollHeight;
      }
    }
  };
  tick();
  window.setInterval(tick, 2000);
}

function initJobPage() {
  const section = document.querySelector('[data-poll-job]');
  if (!section || !['queued', 'running'].includes(section.dataset.status)) {
    return;
  }
  const jobId = section.dataset.pollJob;
  const log = section.querySelector('.job-log');
  log.scrollTop = log.scrollHeight;
  const timer = window.setInterval(async () => {
    let job;
    try {
      job = await fetchJson(`/api/jobs/${jobId}`);
    } catch (e) {
      return;
    }
    const stickToBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
    log.textContent = job.log.join('\n');
    if (stickToBottom) {
      log.scrollTop = log.scrollHeight;
    }
    section.querySelector('.job-note').textContent = `${job.progress} / ${job.total} ${job.note || ''}`;
    setProgress(section.querySelector('.progress'), job.progress, job.total);
    if (!['queued', 'running'].includes(job.status)) {
      window.clearInterval(timer);
      window.location.reload();
    }
  }, 1500);
}

function initTreeFilter() {
  const input = document.getElementById('tree-filter');
  if (!input) {
    return;
  }
  input.addEventListener('input', () => {
    const query = input.value.trim().toLowerCase();
    document.querySelectorAll('.tree-list > li').forEach((artist) => {
      const albums = artist.querySelectorAll('ul > li');
      let albumHit = false;
      albums.forEach((album) => {
        const hit = !query || album.dataset.name.includes(query);
        album.classList.toggle('hidden', !hit && !artist.dataset.name.includes(query));
        albumHit = albumHit || (query && album.dataset.name.includes(query));
      });
      const visible = !query || artist.dataset.name.includes(query) || albumHit;
      artist.classList.toggle('hidden', !visible);
      if (query && albumHit) {
        artist.querySelector('details').open = true;
      }
    });
  });
}

function initPlayer() {
  const player = document.getElementById('player');
  if (!player) {
    return;
  }
  document.querySelectorAll('button.play').forEach((button) => {
    button.addEventListener('click', () => {
      document.getElementById('player-bar').classList.remove('hidden');
      player.src = button.dataset.src;
      player.play();
    });
  });
}

function initCheckSelection() {
  const form = document.getElementById('check-form');
  const all = document.getElementById('check-all');
  if (!form || !all) {
    return;
  }
  const boxes = [...form.querySelectorAll('input[name="pick"]')];
  const update = () => {
    const selected = boxes.filter((box) => box.checked).length;
    all.checked = selected === boxes.length;
    all.indeterminate = selected > 0 && selected < boxes.length;
    form.querySelectorAll('button[data-label]').forEach((button) => {
      button.disabled = !selected;
      button.textContent = selected ? `${button.dataset.label} (${selected})` : button.dataset.label;
    });
  };
  all.closest('label').classList.remove('hidden');
  all.addEventListener('change', () => {
    boxes.forEach((box) => {
      box.checked = all.checked;
    });
    update();
  });
  boxes.forEach((box) => box.addEventListener('change', update));
  // The browser restores ticked boxes on back navigation only after this script ran.
  window.addEventListener('pageshow', update);
  update();
}

function initPlaylistLoader() {
  const button = document.getElementById('load-playlists');
  const target = document.getElementById('playlists');
  if (!button || !target) {
    return;
  }
  button.addEventListener('click', async () => {
    button.disabled = true;
    target.textContent = 'Lade Playlists von Spotify…';
    let data;
    try {
      data = await fetchJson('/api/spotify/playlists');
    } catch (e) {
      target.textContent = `Fehler: ${e.message}`;
      button.disabled = false;
      return;
    }
    target.textContent = '';
    target.classList.remove('muted', 'small');
    const table = el('table', 'table');
    const body = el('tbody');
    data.playlists.forEach((pl) => {
      const row = el('tr');
      const thumbCell = el('td', 'thumb-cell');
      if (pl.image) {
        const img = el('img', 'thumb');
        img.src = pl.image;
        img.alt = '';
        img.loading = 'lazy';
        thumbCell.appendChild(img);
      }
      row.appendChild(thumbCell);
      const nameCell = el('td');
      nameCell.appendChild(el('strong', '', pl.name));
      nameCell.appendChild(el('div', 'muted small', `${pl.owner}${pl.total != null ? ` · ${pl.total} Songs` : ''}`));
      row.appendChild(nameCell);
      const actionCell = el('td', 'actions');
      if (pl.state === 'subscribed') {
        actionCell.appendChild(el('span', 'badge cd', 'abonniert'));
      } else if (!pl.own) {
        actionCell.appendChild(el('span', 'muted small', 'fremde Playlist – über die API nicht lesbar'));
      } else {
        const form = el('form');
        form.method = 'post';
        form.action = '/sources/add';
        [['kind', 'playlist'], ['spotify_id', pl.id], ['subscribe', '1']].forEach(([name, value]) => {
          const input = el('input');
          input.type = 'hidden';
          input.name = name;
          input.value = value;
          form.appendChild(input);
        });
        const submit = el('button', 'primary', 'Abonnieren');
        submit.type = 'submit';
        form.appendChild(submit);
        actionCell.appendChild(form);
      }
      row.appendChild(actionCell);
      body.appendChild(row);
    });
    table.appendChild(body);
    target.appendChild(table);
  });
}

/**
 * Recursively collects files from a dropped directory entry.
 *
 * @param {FileSystemEntry} entry - Entry from `DataTransferItem.webkitGetAsEntry()`.
 * @param {File[]} out - Receives every file found.
 * @returns {Promise<void>} Resolves once the entry is fully traversed.
 */
function walkEntry(entry, out) {
  return new Promise((resolve) => {
    if (entry.isFile) {
      entry.file((file) => {
        out.push(file);
        resolve();
      }, () => resolve());
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      // readEntries returns at most ~100 entries per call, so keep reading until empty.
      const readBatch = () => {
        reader.readEntries(async (batch) => {
          if (!batch.length) {
            resolve();
            return;
          }
          for (const child of batch) {
            await walkEntry(child, out);
          }
          readBatch();
        }, () => resolve());
      };
      readBatch();
    } else {
      resolve();
    }
  });
}

/**
 * Uploads one file with byte-level progress reporting.
 *
 * @param {string} url - Upload endpoint.
 * @param {File} file - File to send as multipart field `file`.
 * @param {(loaded: number) => void} onProgress - Called with bytes sent so far for this file.
 * @returns {Promise<void>} Resolves when the server accepted the file.
 */
function uploadFile(url, file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url);
    xhr.upload.onprogress = (event) => onProgress(event.loaded);
    xhr.onload = () => (xhr.status >= 200 && xhr.status < 300 ? resolve() : reject(new Error(`HTTP ${xhr.status}`)));
    xhr.onerror = () => reject(new Error('Netzwerkfehler'));
    const form = new FormData();
    form.append('file', file, file.name);
    xhr.send(form);
  });
}

function initCdUpload() {
  const zone = document.getElementById('dropzone');
  if (!zone) {
    return;
  }
  const progressBox = zone.querySelector('.upload-progress');
  const label = zone.querySelector('.upload-label');
  let busy = false;

  const start = async (allFiles) => {
    if (busy) {
      return;
    }
    const wanted = allFiles.filter((f) => {
      const name = f.name.toLowerCase();
      return AUDIO_EXTENSIONS.concat(IMAGE_EXTENSIONS).some((ext) => name.endsWith(ext));
    });
    if (!wanted.some((f) => AUDIO_EXTENSIONS.some((ext) => f.name.toLowerCase().endsWith(ext)))) {
      label.textContent = 'Keine Audiodateien gefunden.';
      progressBox.classList.remove('hidden');
      return;
    }
    busy = true;
    progressBox.classList.remove('hidden');
    const totalBytes = wanted.reduce((sum, f) => sum + f.size, 0);
    let doneBytes = 0;
    try {
      const { id } = await fetchJson('/api/cd', { method: 'POST' });
      for (const [index, file] of wanted.entries()) {
        label.textContent = `Lade hoch: ${file.name} (${index + 1}/${wanted.length})`;
        await uploadFile(`/api/cd/${id}/file`, file, (loaded) => setProgress(progressBox, doneBytes + loaded, totalBytes));
        doneBytes += file.size;
      }
      setProgress(progressBox, 1, 1);
      label.textContent = 'Suche das Album auf Spotify…';
      const form = new FormData();
      form.append('album', zone.dataset.forcedAlbum || '');
      const result = await fetchJson(`/api/cd/${id}/analyze`, { method: 'POST', body: form });
      window.location.href = result.url;
    } catch (e) {
      label.textContent = `Fehler: ${e.message}`;
      busy = false;
    }
  };

  zone.addEventListener('dragover', (event) => {
    event.preventDefault();
    zone.classList.add('over');
  });
  zone.addEventListener('dragleave', () => zone.classList.remove('over'));
  zone.addEventListener('drop', async (event) => {
    event.preventDefault();
    zone.classList.remove('over');
    const entries = [...event.dataTransfer.items]
      .filter((item) => item.kind === 'file' && item.webkitGetAsEntry)
      .map((item) => item.webkitGetAsEntry())
      .filter(Boolean);
    let files = [];
    if (entries.length) {
      for (const entry of entries) {
        await walkEntry(entry, files);
      }
    } else {
      files = [...event.dataTransfer.files];
    }
    start(files);
  });
  ['folder-input', 'file-input'].forEach((id) => {
    const input = document.getElementById(id);
    input.addEventListener('change', () => start([...input.files]));
  });
}

function initCdMapping() {
  const form = document.getElementById('mapping-form');
  const dataNode = document.getElementById('cd-existing');
  if (!form || !dataNode) {
    return;
  }
  const existing = JSON.parse(dataNode.textContent);
  const selects = [...form.querySelectorAll('select.map-select')];
  const update = () => {
    const counts = {};
    selects.forEach((s) => {
      if (s.value !== 'bonus' && s.value !== 'skip') {
        counts[s.value] = (counts[s.value] || 0) + 1;
      }
    });
    selects.forEach((s) => {
      const cell = s.closest('tr').querySelector('.map-status');
      let text;
      let cls = '';
      if (s.value === 'skip') {
        text = 'Wird übersprungen';
        cls = 'muted';
      } else if (s.value === 'bonus') {
        text = 'Import mit den Tags der CD';
      } else if (counts[s.value] > 1) {
        text = 'Doppelt zugeordnet!';
        cls = 'error-text';
      } else if (existing[s.value]) {
        text = existing[s.value].origin === 'cd' ? 'Ersetzt vorhandene CD-Version' : 'Ersetzt die YouTube-Version';
        cls = 'warn-text';
      } else {
        text = 'Neu in der Bibliothek';
      }
      cell.textContent = text;
      cell.className = `map-status small ${cls}`;
    });
  };
  selects.forEach((s) => s.addEventListener('change', update));
  update();
}

document.addEventListener('DOMContentLoaded', () => {
  initConfirmForms();
  initCurrentJobPolling();
  initJobPage();
  initTreeFilter();
  initPlayer();
  initCheckSelection();
  initPlaylistLoader();
  initCdUpload();
  initCdMapping();
});
