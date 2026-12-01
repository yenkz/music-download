'use strict';

const $ = selector => document.querySelector(selector);
const number = value => Number(value || 0).toLocaleString();
const count = (value, noun) => `${number(value)} ${noun}${value === 1 ? '' : 's'}`;
const pageSizeSelect = $('#page-size');
const columnFilters = document.querySelectorAll('[data-column-filter]');
const bulkPageSize = 20;
const defaults = {title: '', album: '', artist: '', genre: '', exclude_genre: '', status: '',
  keep_unknown_genre: true, keep_unknown_bpm: true};
const labels = {ready: 'Ready', pending: 'Waiting to search', searching: 'Searching', review: 'Review matches',
  not_found: 'Not found', approved: 'Waiting to download', submitting: 'Submitting', queued: 'Queued in slskd',
  downloading: 'Downloading', held: 'Checking transfer', downloaded: 'Collected', finalizing: 'Finalizing',
  missing: 'File missing', unavailable: 'Drive unavailable', failed: 'Failed', skipped: 'Skipped'};
const queueStages = ['pending', 'searching', 'approved', 'submitting', 'queued', 'downloading', 'held'];

let overview, library, playlist = null, criteria = {...defaults};
let page = 0, renderedPage = 0, pageSize = Number(pageSizeSelect.value), renderedPageSize = pageSize;
let listRequest = 0, selectionRequest = 0, choiceRequest = 0, selectedDownloadable = 0;
let selectionCountFailed = false;
let draftArtists = [], queryTimer, artistTimer, toastTimer;
let artistChoices = [];
let refreshInProgress = false, loadingTracks = false, likedRequested = false, slskdConnected;
let bulkId, bulkPage = 0, bulkPlan, bulkRequest = 0;
let detailsRequest = 0;
const selected = new Set();
const working = new Set();
const rowVersions = new WeakMap();

function node(tag, className = '', text) {
  const element = document.createElement(tag);
  element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function renderList(container, items, create, version = JSON.stringify) {
  const keys = new Set(items.map(item => String(item.id)));
  const existing = new Map();
  for (const child of [...container.children]) {
    if (keys.has(child.dataset.itemId)) existing.set(child.dataset.itemId, child);
    else child.remove();
  }
  return items.map((item, index) => {
    const id = String(item.id);
    const key = version(item);
    const old = existing.get(id);
    let child = old;
    if (!old || rowVersions.get(old) !== key) {
      child = create(item, old);
      child.dataset.itemId = id;
      rowVersions.set(child, key);
      old?.replaceWith(child);
    }
    const current = container.children[index];
    if (child !== current) container.insertBefore(child, current || null);
    return child;
  });
}

function setText(selector, text) {
  const element = $(selector);
  if (element.textContent !== text) element.textContent = text;
}

function toast(message, error = false) {
  clearTimeout(toastTimer);
  const note = $('#toast');
  note.textContent = message;
  note.className = error ? 'error' : '';
  note.hidden = false;
  toastTimer = setTimeout(() => { note.hidden = true; }, error ? 15000 : 7000);
}

async function api(path, method = 'GET', body) {
  const options = {method, headers: {'X-Local-Request': '1'}};
  if (body instanceof FormData) options.body = body;
  else if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const response = await fetch('/api/' + path, options);
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message = typeof result.detail === 'string' ? result.detail : 'The request could not be completed. Try again.';
    throw new Error(message);
  }
  return result;
}

async function action(button, work, onError = message => toast(message, true)) {
  if (button.disabled || working.has(button)) return;
  working.add(button);
  button.disabled = true;
  try {
    await work();
  } catch (error) {
    onError(error.message);
  } finally {
    working.delete(button);
    button.disabled = false;
    updateViewControls();
    updateBulkControls();
    if (overview) renderSpotify(overview.spotify);
  }
}

function scope() {
  const fields = {...criteria, query: $('#search').value.trim()};
  if (playlist !== null) fields.playlist_id = playlist;
  return fields;
}

function viewName() {
  return overview?.playlists.find(item => item.id === playlist)?.name || 'Your library';
}

function formatDuration(seconds) {
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
}

function formatTime(ms) {
  return ms ? formatDuration(Math.round(ms / 1000)) : '—';
}

function resetView() {
  clearTimeout(queryTimer);
  queryTimer = undefined;
  listRequest++;
  selectionRequest++;
  page = 0;
  loadingTracks = false;
  library = null;
  selected.clear();
  selectedDownloadable = 0;
  selectionCountFailed = false;
  updateViewControls();
  $('#select-page').disabled = true;
}

function selectPlaylist(id, {scroll = false} = {}) {
  hideFilters(false);
  playlist = id;
  criteria = {...defaults};
  $('#search').value = '';
  resetView();
  renderViewHeading();
  renderFilters();
  renderNavigation();
  renderQueueNote();
  if (scroll) window.scrollTo({top: 0});
}

function renderNavigation() {
  if (!overview) return;
  const nav = $('#playlists');
  if (overview.playlists.length) {
    const buttons = renderList(nav, overview.playlists, item => {
      const button = node('button', 'playlist-item');
      const title = node('span');
      title.append(node('span', 'playlist-name', item.name), node('small'));
      button.append(node('span', 'playlist-initial', item.source_key === 'spotify:liked-songs' ? '♥' : '♫'), title);
      button.onclick = () => { selectPlaylist(item.id, {scroll: true}); loadTracks(); };
      return button;
    }, item => item.name);
    buttons.forEach((button, index) => {
      const item = overview.playlists[index];
      const detail = button.querySelector('small');
      const genreJob = overview.genre_jobs?.[item.id];
      const lookingUp = ['queued', 'running'].includes(genreJob?.phase);
      const progress = lookingUp ? 'Looking up styles…' : `${number(item.downloaded)} collected`;
      const label = `${count(item.track_count, 'track')} · ${progress}`;
      if (detail.textContent !== label) detail.textContent = label;
      const active = item.id === playlist;
      button.classList.toggle('active', active);
      button.setAttribute('aria-current', active ? 'page' : 'false');
    });
  } else if (!nav.querySelector('.sidebar-empty')) {
    nav.replaceChildren(node('p', 'sidebar-empty', 'Imported playlists will appear here.'));
  }
  $('#all-tracks').classList.toggle('active', playlist === null);
  $('#all-tracks').setAttribute('aria-current', playlist === null ? 'page' : 'false');
}

function renderViewHeading() {
  document.body.classList.toggle('playlist-focus', playlist !== null);
  setText('#view-title', viewName());
  for (const tab of document.querySelectorAll('.filter')) {
    const active = tab.dataset.status === criteria.status;
    tab.classList.toggle('active', active);
    tab.setAttribute('aria-pressed', String(active));
  }
  renderQueueStages();
}

function renderSpotify(spotify, current = spotify.liked_songs_import) {
  const state = current || {phase: 'idle'};
  const importing = ['reading', 'saving', 'enriching'].includes(state.phase);
  const button = $('#spotify-liked');
  const liked = overview?.playlists.find(item => item.source_key === 'spotify:liked-songs');
  button.disabled = importing || working.has(button);
  setText('#spotify-liked', importing ? 'Importing…' : liked ? 'Refresh Liked Songs' : 'Import Liked Songs');
  setText('#spotify-state', spotify.connected ? 'Spotify connected' : 'Connect Spotify to import your music.');
  setText('#spotify-connect', spotify.connected ? 'Reconnect' : 'Connect');
  $('#spotify-browse').disabled = !spotify.connected || working.has($('#spotify-browse'));

  let message = 'Import your saved tracks.';
  if (state.phase === 'reading') message = state.total ? `Reading ${number(state.processed)} of ${number(state.total)} tracks…` : 'Reading saved tracks…';
  if (state.phase === 'saving') message = `Saving ${count(state.processed, 'track')}…`;
  if (state.phase === 'enriching') message = `${number(state.result.new + state.result.duplicates)} tracks imported.${durationWarning(state.result)} Checking available genre and BPM…`;
  if (state.phase === 'complete') message = `${number(state.result.new + state.result.duplicates)} tracks imported.${durationWarning(state.result)}${state.warning ? ' ' + state.warning : ''}`;
  if (state.phase === 'error') message = state.error;
  setText('#liked-progress', message);
  $('#liked-progress').classList.toggle('warning-text', state.phase === 'error');
  if (likedRequested && state.result) {
    likedRequested = false;
    selectPlaylist(state.result.playlist_id, {scroll: true});
  }
  if (state.phase === 'error') likedRequested = false;
}

function renderOverview() {
  const c = overview.counts;
  setText('#stat-total', number(overview.total));
  setText('#library-count', number(overview.total));
  setText('#stat-downloaded', number(c.downloaded));
  setText('#stat-queued', number(queueStages.reduce((sum, key) => sum + (c[key] || 0), 0)));
  setText('#stat-duplicates', number(overview.duplicates_saved));
  setText('#playlist-count', number(overview.playlists.length));
  setText('#review-count', number(c.review));
  renderSpotify(overview.spotify);
  renderNavigation();
  renderViewHeading();
  renderQueueNote();
  renderTransferSlots();
  renderBulkSwitch();
  $('#view-bulk').hidden = !overview.bulk_batches.length;
}

function renderQueueStages() {
  const stages = $('#queue-stages');
  const items = queueStages.filter(id => overview?.counts[id] || (playlist === null && criteria.status === id))
    .map(id => ({id, count: overview?.counts[id] || 0}));
  const buttons = renderList(stages, items, ({id}) => {
    const button = node('button', 'queue-stage');
    button.append(node('strong'), node('span', '', labels[id]));
    button.onclick = () => {
      selectPlaylist(null);
      criteria.status = id;
      applyViewChange();
    };
    return button;
  }, item => item.id);
  buttons.forEach((button, index) => {
    const {id, count: total} = items[index];
    const value = number(total);
    if (button.firstChild.textContent !== value) button.firstChild.textContent = value;
    button.setAttribute('aria-pressed', String(playlist === null && criteria.status === id));
  });
  stages.hidden = !items.length;
}

function renderTransferSlots() {
  const slots = overview.transfer_slots;
  const line = $('#transfer-slots');
  line.hidden = !slots || (slots.external === null && !slots.bridge && !slots.unconfirmed);
  if (line.hidden) return;
  const external = slots.external === null ? 'other slskd usage unavailable' : `${number(slots.external)} other slskd`;
  const pending = slots.unconfirmed ? ` · ${number(slots.unconfirmed)} awaiting reconciliation` : '';
  setText('#transfer-slots', `Download slots (${number(slots.daemon_limit)} total) · ${number(slots.bridge)} bridge · ${external}${pending}`);
}

function renderQueueNote() {
  const note = $('#queue-note');
  const importState = overview?.spotify.liked_songs_import;
  const genreJob = overview?.genre_jobs?.[playlist];
  const paused = overview?.settings.queue_paused;
  const messages = [];
  if (paused) messages.push('Queue paused. New searches and downloads will wait until you resume.');
  if (slskdConnected === false) messages.push('Soulseek is offline. Searches and new transfers will wait for a connection.');
  if (overview?.queue_error) messages.push(overview.queue_error);
  if (importState?.phase === 'enriching' && importState.result?.playlist_id === playlist) {
    messages.push('Checking available genre and BPM metadata…');
  } else if (importState?.warning && importState.result?.playlist_id === playlist) {
    messages.push(importState.warning);
  }
  if (genreJob) {
    let lookup = '';
    if (['queued', 'running'].includes(genreJob.phase)) lookup = 'Looking up genres and styles…';
    if (genreJob.phase === 'complete') {
      lookup = genreJob.updated ? `Catalog metadata added to ${count(genreJob.updated, 'track')}.` : 'Genre lookup finished.';
    }
    messages.push(lookup, genreJob.warning);
  }
  const message = messages.filter(Boolean).join(' ');
  setText('#queue-note', message);
  note.hidden = !message;
  setText('#pause-queue', paused ? 'Resume queue' : 'Pause queue');
  $('#queue-panel').hidden = !overview;
}

async function refresh() {
  if (refreshInProgress) return;
  refreshInProgress = true;
  try {
    overview = await api('status');
    renderOverview();
    await loadTracks({poll: true});
    await refreshBulk();
  } catch (error) {
    toast(error.message, true);
  } finally {
    refreshInProgress = false;
  }
}

async function loadTracks({poll = false} = {}) {
  if (poll && (loadingTracks || queryTimer !== undefined)) return;
  if (poll && library?.tracks_revision && library.tracks_revision === overview.tracks_revision) {
    if (selectionCountFailed) await refreshSelectionCount();
    return;
  }
  const request = ++listRequest;
  loadingTracks = true;
  const section = $('.table-wrap');
  if (!library) section.setAttribute('aria-busy', 'true');
  updateViewControls();
  try {
    const params = new URLSearchParams({...scope(), limit: pageSize, offset: page * pageSize, compact: true});
    const next = await api('tracks?' + params);
    if (request !== listRequest) return;
    if (page && !next.items.length) {
      page = Math.max(0, Math.ceil(next.total / pageSize) - 1);
      return loadTracks();
    }
    library = next;
    renderedPage = page;
    renderedPageSize = pageSize;
    renderTracks(next.items);
    renderFilters();
    const all = next.missing_metadata.total;
    const resultCount = next.total === all ? count(all, 'track') : `${number(next.total)} of ${count(all, 'track')}`;
    setText('#view-description', next.total && next.downloadable !== next.total ? `${resultCount} · ${number(next.downloadable)} eligible for download` : resultCount);
    setText('#table-count', next.total ? `${number(page * pageSize + 1)}–${number(page * pageSize + next.items.length)} of ${count(next.total, 'track')}` : '0 tracks');
    $('#empty-state').hidden = Boolean(next.total);
    setText('#empty-state h3', all ? 'No tracks match this view.' : 'A collection starts with a playlist.');
    setText('#empty-state p', all ? 'Adjust the filters or switch track status.' : 'Import your Liked Songs, a playlist, or a CSV.');
    await refreshSelectionCount();
  } catch (error) {
    if (request === listRequest) {
      if (library) {
        page = renderedPage;
        pageSize = renderedPageSize;
        pageSizeSelect.value = String(pageSize);
      }
      toast(error.message, true);
    }
  } finally {
    if (request === listRequest) {
      loadingTracks = false;
      section.setAttribute('aria-busy', 'false');
      updateViewControls();
    }
  }
}

function renderTracks(tracks) {
  const active = document.activeElement;
  const focused = active?.closest('#tracks tr');
  const rows = renderList($('#tracks'), tracks, trackRow, ({updated_at, progress, ...track}) => JSON.stringify(track));
  rows.forEach((row, index) => {
    const progress = row.querySelector('progress');
    const value = tracks[index].progress;
    if (progress && progress.value !== value) {
      progress.value = value;
      progress.setAttribute('aria-label', `${Math.round(value)}% downloaded`);
    }
  });
  if (focused && !active.isConnected) {
    const row = rows.find(item => item.dataset.trackId === focused.dataset.trackId);
    const label = active.getAttribute('aria-label') || active.textContent;
    [...(row?.querySelectorAll('button, input') || [])].find(element =>
      (element.getAttribute('aria-label') || element.textContent) === label)?.focus({preventScroll: true});
  }
  updateViewControls();
}

function displayStatus(track) {
  return track.status === 'downloaded' && track.collection_state !== 'verified' ? track.collection_state : track.status;
}

function statusLabel(track) {
  if (track.interactive && track.status === 'pending') return 'Priority search queued';
  if (track.interactive && track.status === 'approved') return 'Priority download queued';
  return labels[displayStatus(track)] || track.status;
}

function trackRow(track) {
  const row = node('tr');
  row.dataset.trackId = track.id;
  const checkCell = node('td', 'selection-col');
  const check = node('input');
  check.type = 'checkbox';
  check.setAttribute('aria-label', `Select ${track.title} by ${track.artist}`);
  check.onchange = () => {
    if (!library) return;
    if (check.checked) selected.add(track.id);
    else selected.delete(track.id);
    selectedDownloadable = 0;
    updateViewControls();
    refreshSelectionCount();
  };
  checkCell.append(check);
  const trackCell = node('td');
  const body = node('div', 'track-cell');
  const identity = node('div', 'track-identity');
  const title = node('span', 'track-name', track.title);
  title.title = track.title;
  identity.append(title, node('p', 'artist-name', track.artist));
  const metadata = [track.release_year, track.bpm ? `${number(Math.round(track.bpm * 100) / 100)} BPM` : ''].filter(Boolean).join(' · ');
  if (metadata) {
    const line = node('p', 'track-metadata', metadata);
    line.title = metadata;
    identity.append(line);
  }
  body.append(node('span', 'track-art', '♫'), identity);
  trackCell.append(body);
  const state = node('td');
  const badge = node('span', `status ${displayStatus(track)}`, statusLabel(track));
  badge.title = trackMessage(track);
  state.append(badge);
  if (track.status === 'downloading') {
    const progress = node('progress');
    progress.max = 100;
    progress.value = track.progress;
    progress.setAttribute('aria-label', `${Math.round(track.progress)}% downloaded`);
    state.append(progress);
  }
  const actions = node('td');
  if (['review', 'not_found'].includes(track.status)) {
    const review = node('button', 'row-button', track.status === 'review' ? 'Review' : 'Review search');
    review.onclick = () => action(review, () => openTrackMatches(track.id));
    actions.append(review);
  } else if (track.collection_state === 'missing') {
    const replace = node('button', 'row-button', 'Find replacement');
    replace.onclick = () => action(replace, () => searchReplacement(track.id));
    actions.append(replace);
  } else if (track.status === 'held') {
    const inspect = node('button', 'row-button', 'Inspect');
    inspect.setAttribute('aria-label', 'Inspect transfer');
    inspect.title = 'Inspect transfer';
    inspect.onclick = () => action(inspect, () => openTrackDetails(track.id));
    actions.append(inspect);
  } else if (['ready', 'failed', 'skipped'].includes(track.status) ||
      (track.status === 'pending' && !track.interactive)) {
    const label = {ready: 'Find', pending: 'Prioritize'}[track.status] || 'Retry';
    const retry = node('button', 'row-button', label);
    retry.onclick = () => action(retry, () => searchTrack(track.id));
    actions.append(retry);
  }
  if (!['held', 'review', 'not_found'].includes(track.status) && (badge.title || queueStages.includes(track.status))) {
    const details = node('button', 'text-button details-button', 'Details');
    details.onclick = () => action(details, () => openTrackDetails(track.id));
    actions.append(details);
  }
  row.append(checkCell, node('td', 'track-number', ''), trackCell, node('td', 'album-cell', track.album || '—'),
    node('td', 'genre-cell', track.genres?.join(', ') || '—'), node('td', 'length-cell', formatTime(track.duration_ms)), state, actions);
  return row;
}

async function searchTrack(id, query) {
  await api(`tracks/${id}/retry`, 'POST', query === undefined ? undefined : {query});
  toast(overview?.settings.queue_paused ? 'Priority search queued. Resume the queue to start it.' : 'Priority search queued.');
  await refresh();
}

async function searchReplacement(id) {
  await api(`tracks/${id}/replace`, 'POST');
  toast(overview?.settings.queue_paused ? 'Replacement search queued. Resume the queue to start it.' : 'Replacement search queued.');
  await refresh();
}

function updateViewControls() {
  const prepare = $('#queue-all');
  const direct = $('#download-directly');
  const eligible = selected.size ? selectedDownloadable : library?.downloadable;
  const batchActionDisabled = !library || !eligible || working.has(prepare) || working.has(direct);
  prepare.disabled = batchActionDisabled;
  direct.hidden = playlist === null;
  direct.disabled = direct.hidden || batchActionDisabled;
  setText('#queue-all', eligible ? `Prepare ${count(eligible, 'track')}` : 'Prepare downloads');
  prepare.title = eligible ? 'Search for the best match and one fallback per track.' : 'No eligible tracks in this view.';
  direct.title = eligible ? `Automatically download strong matches for ${count(eligible, 'eligible track')}.` : prepare.title;
  $('#selection-toolbar').hidden = selected.size === 0;
  setText('#selection-count', `${number(selected.size)} selected${eligible !== selected.size ? ` · ${number(eligible)} eligible` : ''}`);
  const rows = [...$('#tracks').children];
  const checked = rows.filter(row => selected.has(Number(row.dataset.trackId))).length;
  $('#select-page').checked = Boolean(rows.length && checked === rows.length);
  $('#select-page').indeterminate = checked > 0 && checked < rows.length;
  const waitingForPage = !library || page !== renderedPage || pageSize !== renderedPageSize;
  $('#select-page').disabled = waitingForPage || !rows.length;
  $('#previous').disabled = waitingForPage || page === 0;
  $('#next').disabled = waitingForPage || (page + 1) * pageSize >= library.total;
  rows.forEach((row, index) => {
    const checked = selected.has(Number(row.dataset.trackId));
    row.classList.toggle('selected', checked);
    const checkbox = row.querySelector('input');
    if (checkbox.checked !== checked) checkbox.checked = checked;
    checkbox.disabled = waitingForPage;
    const position = row.querySelector('.track-number');
    const label = String(renderedPage * renderedPageSize + index + 1);
    if (position.textContent !== label) position.textContent = label;
  });
}

async function refreshSelectionCount() {
  const request = ++selectionRequest;
  selectionCountFailed = false;
  if (!selected.size) {
    updateViewControls();
    return;
  }
  try {
    const result = await api('bulk/count', 'POST', {...scope(), track_ids: [...selected]});
    if (request !== selectionRequest) return;
    selectedDownloadable = result.downloadable;
  } catch (error) {
    if (request === selectionRequest) {
      selectionCountFailed = true;
      toast(error.message, true);
    }
  }
  updateViewControls();
}

function tags(text) {
  return text.split(/[,;|]/).map(value => value.trim()).filter(Boolean);
}

function rangeLabel(from, to, unit, format = String) {
  if (from !== undefined && to !== undefined) return `${format(from)}–${format(to)}${unit}`;
  return from !== undefined ? `From ${format(from)}${unit}` : `Up to ${format(to)}${unit}`;
}

function renderFilters() {
  const chips = [];
  for (const [field, label, value] of [['title', 'Title', criteria.title], ['album', 'Album', criteria.album],
    ['status', 'Status', labels[criteria.status]]]) {
    if (value) chips.push([`${label} · ${value}`, () => { criteria[field] = ''; }]);
  }
  const groups = [
    ['artist', criteria.artist.split(';').filter(Boolean), 'Artist'],
    ['genre', tags(criteria.genre), 'Include'],
    ['exclude_genre', tags(criteria.exclude_genre), 'Exclude'],
  ];
  for (const [field, values, label] of groups) {
    for (const value of values) chips.push([`${label} · ${value}`, () => {
      criteria[field] = values.filter(entry => entry !== value).join(field === 'artist' ? ';' : ', ');
    }]);
  }
  for (const [field, unit, label, format] of [['duration', '', 'Length', formatDuration], ['year', '', 'Year'], ['bpm', ' BPM', 'Tempo']]) {
    const from = criteria[`${field}_from`], to = criteria[`${field}_to`];
    if (from !== undefined || to !== undefined) chips.push([`${label} · ${rangeLabel(from, to, unit, format)}`, () => {
      delete criteria[`${field}_from`];
      delete criteria[`${field}_to`];
    }]);
  }
  const activeColumns = {
    title: criteria.title || criteria.artist,
    album: criteria.album,
    genre: criteria.genre || criteria.exclude_genre,
    duration: criteria.duration_from !== undefined || criteria.duration_to !== undefined,
    status: criteria.status,
  };
  for (const button of columnFilters) {
    button.classList.toggle('active', Boolean(activeColumns[button.dataset.columnFilter]));
  }
  const active = $('#applied-filters');
  const key = JSON.stringify(chips.map(([label]) => label));
  if (active.dataset.key !== key) {
    active.dataset.key = key;
    active.replaceChildren(...chips.map(([caption, remove]) => {
      const button = node('button', 'tag tag-active', `${caption} ×`);
      button.setAttribute('aria-label', `Remove ${caption}`);
      button.onclick = () => { remove(); updateAppliedFilters(); };
      return button;
    }));
    if (chips.length) {
      const clear = node('button', 'text-button', 'Clear filters');
      clear.onclick = () => { criteria = {...defaults}; updateAppliedFilters(); };
      active.append(clear);
    }
  }
  active.hidden = !chips.length;
  $('#track-filter-count').hidden = !chips.length;
  setText('#track-filter-count', String(chips.length));
  const missing = library?.missing_metadata || {};
  const notes = [];
  if ((criteria.exclude_genre || criteria.genre) && missing.genre) {
    notes.push(`${count(missing.genre, 'track')} ${missing.genre === 1 ? 'has' : 'have'} no genre tags in this view’s library. ${criteria.keep_unknown_genre && !criteria.genre ? 'Untagged tracks may include excluded genres.' : 'The genre filter leaves them out.'}`);
  }
  if ((criteria.bpm_from || criteria.bpm_to) && missing.bpm) {
    notes.push(`${count(missing.bpm, 'track')} ${missing.bpm === 1 ? 'has' : 'have'} unknown BPM. ${criteria.keep_unknown_bpm ? 'The BPM filter keeps them.' : 'The BPM filter leaves them out.'}`);
  }
  if ((criteria.year_from || criteria.year_to) && missing.year) {
    notes.push(`${count(missing.year, 'track')} ${missing.year === 1 ? 'has' : 'have'} unknown release year.`);
  }
  if (!notes.length && playlist !== null && missing.total && missing.genre === missing.total && missing.bpm === missing.total) {
    notes.push('This playlist has no genre or BPM data. Add a metadata CSV from Filters.');
  }
  setText('#metadata-coverage', notes.join(' '));
  $('#metadata-coverage').hidden = !notes.length;
  if (!$('#filter-panel').hidden) renderFilterCoverage();
}

function applyViewChange() {
  resetView();
  renderViewHeading();
  renderFilters();
  loadTracks();
}

function updateAppliedFilters() {
  if (!$('#filter-panel').hidden) setFilterDraft(criteria);
  applyViewChange();
  $('#open-filters').focus();
}

function closeArtistChoices() {
  clearTimeout(artistTimer);
  choiceRequest++;
  artistChoices = [];
  $('#artist-picker').hidden = true;
  $('#artist-choices').replaceChildren();
}

async function loadArtistChoices(query) {
  const request = ++choiceRequest;
  const params = new URLSearchParams({query});
  if (playlist !== null) params.set('playlist_id', playlist);
  const feedback = $('#artist-feedback');
  try {
    const choices = await api(`filter-choices/artist?${params}`);
    if (request !== choiceRequest || $('#filter-panel').hidden) return;
    artistChoices = choices.filter(item => !draftArtists.includes(item.name));
    $('#artist-choices').replaceChildren(...artistChoices.map(item => {
      const option = node('li');
      const button = node('button', 'artist-choice');
      button.type = 'button';
      button.append(node('span', '', item.name), node('small', '', count(item.track_count, 'track')));
      button.onclick = () => addDraftArtist(item.name);
      option.append(button);
      return option;
    }));
    setText('#artist-feedback', choices.length ? 'These artists are already selected.' : 'No matching artists.');
    feedback.hidden = artistChoices.length > 0;
  } catch (error) {
    if (request === choiceRequest) {
      setText('#artist-feedback', error.message);
      feedback.hidden = false;
    }
  }
}

function filterError(message = '') {
  setText('#filter-error', message);
  $('#filter-error').hidden = !message;
}

function renderDraftArtists() {
  $('#draft-artists').replaceChildren(...draftArtists.map(name => {
    const remove = node('button', 'tag tag-active', `${name} ×`);
    remove.type = 'button';
    remove.setAttribute('aria-label', `Remove artist ${name}`);
    remove.onclick = () => {
      draftArtists = draftArtists.filter(artist => artist !== name);
      renderDraftArtists();
      $('#artist-input').focus();
    };
    return remove;
  }));
}

function addDraftArtist(name) {
  const input = $('#artist-input');
  if (name.includes(';') || [...draftArtists, name].join(';').length > 2000) {
    filterError('This artist cannot be added to the filter.');
    return false;
  }
  if (!draftArtists.includes(name)) draftArtists.push(name);
  input.value = '';
  input.focus({preventScroll: true});
  closeArtistChoices();
  filterError();
  renderDraftArtists();
  return true;
}

function setFilterDraft(values) {
  const form = $('#metadata-filters');
  form.reset();
  closeArtistChoices();
  draftArtists = values.artist.split(';').filter(Boolean);
  for (const key of ['title', 'album', 'status', 'genre', 'exclude_genre', 'year_from', 'year_to', 'bpm_from', 'bpm_to']) {
    form.elements[key].value = values[key] ?? '';
  }
  for (const key of ['duration_from', 'duration_to']) {
    form.elements[key].value = values[key] === undefined ? '' : formatDuration(values[key]);
  }
  form.elements.keep_unknown_bpm.checked = values.keep_unknown_bpm;
  form.elements.keep_unknown_genre.checked = values.keep_unknown_genre;
  renderDraftArtists();
  syncGenreShortcuts();
  filterError();
}

function syncGenreShortcuts() {
  const excluded = tags($('#metadata-filters').elements.exclude_genre.value).map(value => value.toLowerCase());
  for (const button of document.querySelectorAll('[data-genre]')) {
    const active = excluded.includes(button.dataset.genre);
    button.classList.toggle('tag-active', active);
    button.setAttribute('aria-pressed', String(active));
  }
}

function renderFilterCoverage() {
  const missing = library?.missing_metadata;
  setText('#genre-coverage', missing?.genre ? `${count(missing.genre, 'track')} without genre tags.` : '');
  setText('#bpm-coverage', missing?.bpm ? `${count(missing.bpm, 'track')} without BPM.` : '');
  $('#metadata-upload').hidden = playlist === null || !(missing?.genre || missing?.bpm || working.has($('#open-metadata-csv')));
}

function showFilters() {
  setFilterDraft(criteria);
  setText('#metadata-upload-status', 'Matches rows by Spotify ID or ISRC.');
  renderFilterCoverage();
  $('#filter-panel').hidden = false;
  $('#open-filters').setAttribute('aria-expanded', 'true');
}

function hideFilters(restoreFocus = true) {
  if ($('#filter-panel').hidden) return;
  closeArtistChoices();
  $('#filter-panel').hidden = true;
  $('#open-filters').setAttribute('aria-expanded', 'false');
  if (restoreFocus) $('#open-filters').focus({preventScroll: true});
}

function selectArtistFromInput() {
  const input = $('#artist-input');
  const query = input.value.trim().toLocaleLowerCase();
  if (!query) return true;
  const exact = artistChoices.find(item => item.name.toLocaleLowerCase() === query);
  const choice = exact || (artistChoices.length === 1 ? artistChoices[0] : null);
  if (choice) return addDraftArtist(choice.name);
  filterError('Choose an artist from the results or clear the search.');
  input.focus();
  return false;
}

function matchDetails(candidate) {
  const details = node('div');
  const parts = candidate.filename.replaceAll('\\', '/').split('/');
  const peer = candidate.free_slot ? 'Free upload slot' : candidate.queue_length
    ? `${count(candidate.queue_length, 'file')} in peer queue` : 'No free upload slot reported';
  const length = candidate.length ? formatTime(candidate.length * 1000) : 'Length unreported';
  const delta = candidate.duration_delta == null ? '' : ` (${number(candidate.duration_delta)} s difference)`;
  details.append(node('p', 'match-file', parts.pop()), node('p', 'match-meta',
    `${candidate.format.toUpperCase()}${candidate.bitrate ? ` · ${candidate.bitrate} kbps` : ''} · ${length}${delta} · ${candidate.username}`),
    node('p', 'match-meta', `${peer}${candidate.upload_speed ? ` · ${number(Math.round(candidate.upload_speed / 1024))} KiB/s reported` : ''}`));
  if (candidate.version_match != null) {
    const versions = candidate.version_tokens.join(', ') || 'none';
    const expected = candidate.expected_version_tokens.join(', ') || 'none';
    details.append(node('p', 'match-meta', [
      candidate.strong ? 'Strong match' : 'Needs review',
      candidate.title_exact ? 'Exact title' : 'Title only partially matches',
      candidate.artist_match ? 'Artist found in path' : 'Artist absent from path',
      candidate.version_match ? `Version tokens match (${versions})` : `Version tokens differ (${versions} found, ${expected} expected)`
    ].join(' · ')));
  }
  if (parts.length) details.append(node('p', 'match-directory', parts.join(' / ')));
  return details;
}

function showMatches(track) {
  setText('#match-title', track.title);
  setText('#match-artist', track.artist);
  const rejected = {unavailable: 'locked or unavailable', format: 'format', bitrate: 'MP3 bitrate',
    title: 'title', duration: 'duration outside tolerance'};
  const reasons = Object.entries(track.search_rejections || {}).map(([reason, total]) => `${number(total)} ${rejected[reason]}`);
  const summary = [track.error, !track.duration_ms && 'The track has no imported duration. It requires manual approval.',
    reasons.length && `Files filtered during search · ${reasons.join(' · ')}`];
  setText('#match-summary', summary.filter(Boolean).join(' '));
  const list = $('#matches');
  const feedback = node('p', 'review-error');
  feedback.setAttribute('role', 'alert');
  list.replaceChildren(feedback);
  const query = $('#match-query');
  const defaultQuery = `${track.artists[0]} ${track.title}`;
  query.value = track.search_query || defaultQuery;
  $('#match-query-reset').onclick = () => {
    query.value = defaultQuery;
    query.focus();
  };
  const form = $('#match-query-form');
  form.onsubmit = event => {
    event.preventDefault();
    action(form.querySelector('[type=submit]'), async () => {
      const value = query.value.trim();
      await searchTrack(track.id, value === defaultQuery ? '' : value);
      $('#matches-dialog').close();
    }, message => { feedback.textContent = message; });
  };
  for (const [index, candidate] of track.candidates.entries()) {
    const item = node('div', 'match-item');
    const download = node('button', 'button primary', 'Download');
    download.onclick = () => action(download, async () => {
      await api(`tracks/${track.id}/download`, 'POST', {index, revision: track.candidate_revision});
      $('#matches-dialog').close();
      toast(overview?.settings.queue_paused ? 'Download approved. Resume the queue to start it.'
        : 'Download approved. It will start when a slot is available.');
      await refresh();
    }, message => { feedback.textContent = message; });
    item.append(matchDetails(candidate), download);
    list.append(item);
  }
  const skip = node('button', 'text-button', 'Skip this track');
  skip.onclick = () => action(skip, async () => {
    await api(`tracks/${track.id}/skip`, 'POST');
    $('#matches-dialog').close();
    await refresh();
  }, message => { feedback.textContent = message; });
  list.append(skip);
  $('#matches-dialog').showModal();
}

async function openTrackMatches(id) {
  const track = await api(`tracks/${id}`);
  if (!['review', 'not_found'].includes(track.status)) throw new Error('This track is no longer waiting for review.');
  showMatches(track);
}

function renderTrackDetails(track) {
  const dialog = $('#track-details-dialog');
  dialog.dataset.trackId = String(track.id);
  setText('#track-details-title', track.title);
  setText('#track-details-artist', track.artist);
  setText('#track-details-status', statusLabel(track));
  const message = trackMessage({...track, local_filename: track.local_path?.split('/').pop()});
  setText('#track-details-message', message);
  $('#track-details-message').hidden = !message;
  const source = $('#track-details-source');
  source.replaceChildren(...(track.selected ? [node('h3', '', 'Selected file'), matchDetails(track.selected)] : []));
  source.hidden = !track.selected;
  const identifiers = $('#track-details-identifiers');
  const {stage_seconds, bytes_per_second, queue_position, approval_to_first_byte_seconds} = track.transfer_diagnostics || {};
  const entries = [
    ['Time in stage', stage_seconds == null ? null : formatDuration(Math.floor(stage_seconds))],
    ['Average speed', bytes_per_second == null ? null : `${number(Math.round(bytes_per_second / 1024))} KiB/s`],
    ['Peer queue position', queue_position == null ? null : number(queue_position)],
    ['Approval to first byte observed', approval_to_first_byte_seconds == null ? null
      : formatDuration(Math.floor(approval_to_first_byte_seconds))],
    ['Batch ID', track.batch_id],
    ['Transfer ID', track.active_transfer_id || track.download_transfer_id]
  ].filter(([, value]) => value != null && value !== '');
  identifiers.replaceChildren(...entries.flatMap(([label, value]) => [node('dt', '', label), node('dd', '', value)]));
  identifiers.hidden = !entries.length;
  const held = track.status === 'held';
  const showSlskd = held || ['queued', 'downloading'].includes(track.status);
  $('#track-details-slskd').hidden = !showSlskd;
  const check = $('#track-details-check');
  check.hidden = !held;
  check.onclick = () => action(check, async () => {
    setTrackDetailsError();
    const updated = await api(`tracks/${track.id}/reconcile`, 'POST');
    if (dialog.open && dialog.dataset.trackId === String(track.id)) {
      renderTrackDetails(updated);
      setText('#track-details-status', updated.status === 'held' ? 'Transfer checked · Still waiting for confirmation'
        : `Transfer checked · ${statusLabel(updated)}`);
      if (updated.status !== 'held') $('#track-details-dialog .close-dialog').focus();
    }
    await refresh();
  }, message => {
    if (dialog.open && dialog.dataset.trackId === String(track.id)) setTrackDetailsError(message);
  });
  $('.track-details-actions').hidden = !showSlskd;
}

function setTrackDetailsError(message = '') {
  setText('#track-details-error', message);
  $('#track-details-error').hidden = !message;
}

async function openTrackDetails(id) {
  const request = ++detailsRequest;
  const track = await api(`tracks/${id}`);
  if (request !== detailsRequest) return;
  setTrackDetailsError();
  renderTrackDetails(track);
  const dialog = $('#track-details-dialog');
  if (!dialog.open) dialog.showModal();
}

function renderBulkSwitch() {
  const batches = overview?.bulk_batches || [];
  const select = $('#bulk-switch');
  const key = batches.map(batch => batch.id).join(',');
  if (select.dataset.batches !== key) {
    select.dataset.batches = key;
    select.replaceChildren(...batches.map(batch => new Option(`${batch.name} · ${new Date(batch.created_at * 1000).toLocaleString()}`, batch.id)));
  }
  if (bulkId && select.value !== String(bulkId)) select.value = String(bulkId);
  $('#bulk-switch-label').hidden = batches.length < 2;
}

function batchSummary(plan) {
  const search = [[plan.queued_searches, 'waiting to search'], [plan.active_searches, 'searching']];
  if (plan.confirmed_count === null) {
    const summary = [`${number(plan.total - plan.searching)} of ${count(plan.total, 'track')} searched`];
    if (plan.ready) summary.push(`${number(plan.ready)} ready`);
    for (const [total, label] of search) {
      if (total) summary.push(`${number(total)} ${label}`);
    }
    return summary.join(' · ');
  }
  const summary = [...search, [plan.approved, 'waiting to download'], [plan.submitting, 'submitting'],
    [plan.queued, 'queued in slskd'], [plan.downloading, 'downloading'], [plan.held, 'checking transfers'],
    [plan.finalizing, 'finalizing'], [plan.collected, 'collected'], [plan.unavailable_files, 'local files to check']];
  return summary.filter(([n]) => n).map(([n, label]) => `${number(n)} ${label}`).join(' · ') || 'Batch finished';
}

function sourceDetails(label, candidate) {
  const cell = node('div', 'bulk-source');
  cell.append(node('span', 'source-label', label));
  if (!candidate) {
    cell.append(node('span', 'source-description', 'None found'));
    return cell;
  }
  const detail = node('details');
  const summary = node('summary', 'source-description', `${candidate.format.toUpperCase()}${candidate.bitrate && candidate.format === 'mp3' ? ` · ${candidate.bitrate}` : ''} · ${candidate.username}`);
  summary.title = candidate.filename;
  detail.append(summary, matchDetails(candidate));
  cell.append(detail);
  return cell;
}

function trackMessage({bulk_warning, error, local_filename, collection_state}) {
  const fallbackWarning = 'Best source failed. Using the confirmed fallback.';
  const message = error && bulk_warning?.trim() === `${fallbackWarning} ${error.trim()}`
    ? `The best source and fallback both failed. ${error.trim()}`
    : [local_filename, bulk_warning, error].filter(Boolean).join(' ');
  const localMessage = {finalizing: 'Transfer finished. Waiting for the final file to be linked.',
    missing: 'The local file could not be found.', unavailable: 'Reconnect the music folder to check this file.'}[collection_state];
  return [message, localMessage].filter(Boolean).join(' ').replace(/Download failed to enqueue remotely after hard time limit of (\d+) secs\b\.?/gi,
    'slskd timed out after $1 seconds while queuing the download.');
}

function bulkTrack(track, previous) {
  const row = node('article', 'bulk-track');
  row.dataset.trackId = track.id;
  const identity = node('div', 'bulk-track-heading');
  const title = node('div', 'bulk-identity');
  title.append(node('strong', '', track.title), node('p', '', track.artist));
  const state = track.status === 'review' ? (track.bulk_best ? 'Ready' : 'Uncertain') : statusLabel(track);
  identity.append(title, node('span', `status ${displayStatus(track)}`, state));
  row.append(identity);
  if (track.bulk_best || track.selected) {
    const sources = node('div', 'bulk-sources');
    if (track.bulk_best) sources.append(sourceDetails('Best match', track.bulk_best), sourceDetails('Fallback', track.bulk_fallback));
    else sources.append(sourceDetails('Selected file', track.selected));
    row.append(sources);
  }
  const message = trackMessage(track);
  if (message) row.append(node('p', 'bulk-warning', message));
  if (track.status === 'review' && !track.bulk_best) {
    const review = node('button', 'text-button', 'Review file choices');
    review.onclick = () => action(review, () => openTrackMatches(track.id), setBulkError);
    row.append(review);
  } else if (track.status === 'not_found') {
    const review = node('button', 'text-button', 'Review search');
    review.onclick = () => action(review, () => openTrackMatches(track.id), setBulkError);
    row.append(review);
  } else if (track.collection_state === 'missing') {
    const replace = node('button', 'text-button', 'Find replacement');
    replace.onclick = () => action(replace, () => searchReplacement(track.id), setBulkError);
    row.append(replace);
  } else if (track.status === 'held') {
    const inspect = node('button', 'text-button', 'Inspect transfer');
    inspect.onclick = () => action(inspect, () => openTrackDetails(track.id), setBulkError);
    row.append(inspect);
  } else if (track.status === 'pending' && !track.interactive) {
    const prioritize = node('button', 'text-button', 'Prioritize search');
    prioritize.onclick = () => action(prioritize, () => searchTrack(track.id), setBulkError);
    row.append(prioritize);
  } else if (track.status === 'failed') {
    const retry = node('button', 'text-button', 'Retry search');
    retry.onclick = () => action(retry, () => searchTrack(track.id), setBulkError);
    row.append(retry);
  }
  if (previous) {
    const sources = [...previous.querySelectorAll('details')];
    row.querySelectorAll('details').forEach((detail, index) => {
      detail.open = sources[index]?.open || false;
    });
  }
  return row;
}

function renderBulk(plan) {
  const confirmed = plan.confirmed_count !== null;
  const summary = batchSummary(plan);
  setText('#batch-banner-name', plan.name);
  setText('#batch-banner-state', summary + (plan.attention_count ? ` · ${number(plan.attention_count)} to check` : ''));
  $('#batch-banner').hidden = false;
  setText('#open-batch', confirmed ? 'View progress' : 'Review batch');
  if (!$('#bulk-dialog').open) return;

  setText('#bulk-title', plan.name);
  setText('#bulk-summary', summary);
  const progress = $('#bulk-progress');
  progress.max = plan.total || 1;
  progress.value = plan.total - plan.searching;
  progress.hidden = !plan.searching;
  const policy = plan.searching
    ? 'Approve the best strong match and one fallback for each track as sources are found.'
    : plan.ready ? 'Confirm the best strong match and the fallback shown for each eligible track.' : 'The search finished with no strong matches.';
  const note = confirmed ? 'The fallback runs after a confirmed failure. You can close this window and return to check progress.'
    : `${policy} Uncertain tracks stay in review. A fallback is tried once after a confirmed failure.`;
  setText('#bulk-notes', overview?.settings.queue_paused ? `${note} Resume the queue to start pending work.` : note);
  const warnings = [[plan.no_fallback, 'without a fallback'], [plan.fallback_used, 'using the fallback'],
    [plan.uncertain, 'uncertain'], [plan.missing, 'not found'], [plan.failed, 'failed']];
  const warningText = warnings.filter(([n]) => n).map(([n, text]) => `${number(n)} ${text}`).join(' · ');
  setText('#bulk-warning-summary', warningText);
  $('#bulk-warning-summary').hidden = !warningText;
  setText('#bulk-attention-count', `(${number(plan.attention_count)})`);

  const results = $('#bulk-matches');
  if (plan.items.length) renderList(results, plan.items, bulkTrack);
  else if (!results.querySelector('.bulk-empty')) results.replaceChildren(node('p', 'bulk-empty', 'No tracks to show here.'));
  const total = plan.listed_total ?? plan.total;
  setText('#bulk-page-count', total ? `${number(bulkPage * bulkPageSize + 1)}–${number(bulkPage * bulkPageSize + plan.items.length)} of ${number(total)}` : '');
  updateBulkControls();
}

function updateBulkControls() {
  const confirm = $('#bulk-confirm');
  const pending = working.has(confirm) || working.has($('#bulk-cancel'));
  const confirmed = bulkPlan?.confirmed_count != null;
  confirm.hidden = confirmed;
  confirm.disabled = pending || !(bulkPlan?.revision || bulkPlan?.streaming_revision);
  setText('#bulk-confirm', bulkPlan?.revision ? `Confirm ${count(bulkPlan.ready, 'download')}` : bulkPlan?.streaming_revision ? 'Confirm as matches are found' : 'Confirm downloads');
  $('#bulk-cancel').hidden = !bulkPlan || confirmed;
  $('#bulk-cancel').disabled = pending;
  $('#bulk-switch').disabled = pending;
  $('#bulk-previous').disabled = pending || bulkPage === 0;
  $('#bulk-next').disabled = pending || !bulkPlan || (bulkPage + 1) * bulkPageSize >= (bulkPlan.listed_total ?? bulkPlan.total);
}

function setBulkError(message = '') {
  setText('#bulk-error', message);
  $('#bulk-error').hidden = !message;
}

async function refreshBulk() {
  const batches = overview?.bulk_batches || [];
  if (!bulkId && batches.length) bulkId = batches[0].id;
  if (!bulkId) return;
  const request = ++bulkRequest;
  const attention = $('#bulk-attention').checked;
  try {
    const params = new URLSearchParams({limit: bulkPageSize, offset: bulkPage * bulkPageSize, attention});
    const plan = await api(`bulk/${bulkId}?${params}`);
    if (request !== bulkRequest) return;
    if (bulkPage && !plan.items.length) {
      bulkPage = Math.max(0, Math.ceil((plan.listed_total ?? plan.total) / bulkPageSize) - 1);
      return refreshBulk();
    }
    bulkPlan = plan;
    renderBulk(plan);
  } catch (error) {
    if (request === bulkRequest) {
      if ($('#bulk-dialog').open) setBulkError(error.message);
      else if (!batches.some(batch => batch.id === bulkId)) $('#batch-banner').hidden = true;
    }
  }
}

async function showBulk(id, {openDialog = true} = {}) {
  bulkId = id;
  bulkPage = 0;
  bulkPlan = null;
  $('#bulk-attention').checked = false;
  setBulkError();
  setText('#bulk-title', 'Download batch');
  setText('#bulk-summary', 'Loading batch…');
  setText('#bulk-notes', '');
  setText('#bulk-page-count', '');
  $('#bulk-progress').hidden = true;
  $('#bulk-warning-summary').hidden = true;
  $('#bulk-matches').replaceChildren();
  renderBulkSwitch();
  updateBulkControls();
  if (openDialog && !$('#bulk-dialog').open) $('#bulk-dialog').showModal();
  await refreshBulk();
}

function durationWarning(result) {
  return result.missing_duration ? ` Soulseek matches for ${count(result.missing_duration, 'track')} without a duration require manual approval.` : '';
}

async function importFiles(files) {
  if (!files.length) return;
  const data = new FormData();
  for (const file of files) data.append('files', file);
  setText('#drop-zone b', 'Importing…');
  try {
    const result = await api('import/csv', 'POST', data);
    toast(result.results.map(item => item.error ? `${item.name} · ${item.error}` : `${item.name} · ${count(item.new, 'new track')}.${durationWarning(item)}`).join(' · '),
      result.results.some(item => item.error));
    await refresh();
  } catch (error) {
    toast(error.message, true);
  } finally {
    setText('#drop-zone b', 'Choose CSV files');
    $('#csv-files').value = '';
  }
}

async function connectSpotify(forLikedSongs = false) {
  const result = await api('spotify/connect', 'POST', {import_liked_songs: forLikedSongs});
  window.location.assign(result.url);
}

async function startLikedSongs() {
  likedRequested = true;
  try {
    const state = await api('import/spotify/liked-songs/start', 'POST');
    overview.spotify.liked_songs_import = state;
    renderSpotify(overview.spotify, state);
    await refresh();
  } catch (error) {
    likedRequested = false;
    setText('#liked-progress', error.message);
    $('#liked-progress').classList.add('warning-text');
    throw error;
  }
}

$('#spotify-liked').onclick = () => action($('#spotify-liked'), async () => {
  if (!overview) overview = await api('status');
  if (overview.spotify.liked_songs_access) await startLikedSongs();
  else await connectSpotify(true);
});
$('#spotify-connect').onclick = () => action($('#spotify-connect'), () => connectSpotify());
$('#spotify-form').onsubmit = event => {
  event.preventDefault();
  action($('#spotify-form button'), async () => {
    const result = await api('import/spotify', 'POST', {url: $('#spotify-url').value.trim()});
    $('#spotify-url').value = '';
    toast(`${result.name} · ${count(result.new, 'new track')}.${durationWarning(result)}`);
    selectPlaylist(result.playlist_id, {scroll: true});
    await refresh();
  });
};
$('#spotify-browse').onclick = () => action($('#spotify-browse'), async () => {
  const playlists = await api('spotify/playlists');
  $('#spotify-playlists').replaceChildren(...playlists.map(item => {
    const row = node('div', 'browse-item');
    const text = node('div');
    text.append(node('p', '', item.name), node('small', '', item.owner));
    const button = node('button', 'button compact', 'Import');
    button.onclick = () => action(button, async () => {
      const result = await api('import/spotify', 'POST', {url: item.id});
      toast(`${result.name} · ${count(result.new, 'new track')}.${durationWarning(result)}`);
      $('#browse-dialog').close();
      selectPlaylist(result.playlist_id, {scroll: true});
      await refresh();
    });
    row.append(text, button);
    return row;
  }));
  if (!playlists.length) $('#spotify-playlists').append(node('p', 'facet-note', 'No Spotify playlists found.'));
  $('#browse-dialog').showModal();
});

$('#csv-files').onchange = event => importFiles([...event.target.files]);
$('#drop-zone').ondragover = event => { event.preventDefault(); $('#drop-zone').classList.add('dragging'); };
$('#drop-zone').ondragleave = () => $('#drop-zone').classList.remove('dragging');
$('#drop-zone').ondrop = event => {
  event.preventDefault();
  $('#drop-zone').classList.remove('dragging');
  importFiles([...event.dataTransfer.files]);
};
$('#all-tracks').onclick = () => { selectPlaylist(null, {scroll: true}); loadTracks(); };
const filterStatus = $('#filter-status');
filterStatus.append(...Object.entries(labels).map(([value, label]) => new Option(label, value)));
for (const tab of document.querySelectorAll('.filter')) {
  tab.onclick = () => {
    filterStatus.value = tab.dataset.status;
    if (criteria.status === tab.dataset.status) return;
    criteria.status = tab.dataset.status;
    applyViewChange();
  };
}
$('#search').oninput = () => {
  resetView();
  queryTimer = setTimeout(() => {
    queryTimer = undefined;
    loadTracks();
  }, 230);
};
$('#open-filters').onclick = () => {
  if ($('#filter-panel').hidden) showFilters();
  else hideFilters();
};
for (const button of columnFilters) {
  button.onclick = () => {
    if ($('#filter-panel').hidden) showFilters();
    $(`#filter-${button.dataset.columnFilter}`).focus();
  };
}
$('#close-filters').onclick = () => hideFilters();
$('#filter-panel').onkeydown = event => {
  if (event.key === 'Escape') {
    event.preventDefault();
    hideFilters();
  }
};
$('#open-metadata-csv').onclick = () => $('#metadata-csv').click();
$('#metadata-csv').onchange = event => {
  const file = event.target.files[0];
  event.target.value = '';
  if (!file || playlist === null) return;
  action($('#open-metadata-csv'), async () => {
    const data = new FormData();
    data.append('file', file);
    setText('#metadata-upload-status', 'Matching CSV rows to this playlist…');
    const result = await api(`playlists/${playlist}/metadata`, 'POST', data);
    setText('#metadata-upload-status', result.updated ? `Updated ${count(result.updated, 'track')}.` : 'No new metadata matched the tracks in this playlist.');
    if (result.updated) toast(`Updated metadata for ${count(result.updated, 'track')}.`);
    await loadTracks();
  }, message => setText('#metadata-upload-status', message));
};
$('#reset-filter-draft').onclick = () => {
  setFilterDraft(defaults);
  if (JSON.stringify(criteria) !== JSON.stringify(defaults)) {
    criteria = {...defaults};
    applyViewChange();
  }
};
$('#artist-input').oninput = () => {
  const query = $('#artist-input').value.trim();
  closeArtistChoices();
  filterError();
  if (!query) return;
  $('#artist-picker').hidden = false;
  $('#artist-feedback').hidden = false;
  setText('#artist-feedback', 'Finding artists…');
  artistTimer = setTimeout(() => loadArtistChoices(query), 160);
};
$('#artist-input').onkeydown = event => {
  if (event.key === 'Enter') {
    event.preventDefault();
    selectArtistFromInput();
  } else if (event.key === 'ArrowDown' && artistChoices.length) {
    event.preventDefault();
    $('#artist-choices button').focus();
  }
};
$('#metadata-filters').elements.exclude_genre.oninput = syncGenreShortcuts;
for (const button of document.querySelectorAll('[data-genre]')) {
  button.onclick = () => {
    const input = $('#metadata-filters').elements.exclude_genre;
    const values = tags(input.value);
    const genre = button.dataset.genre;
    const active = values.some(value => value.toLowerCase() === genre);
    input.value = (active ? values.filter(value => value.toLowerCase() !== genre) : [...values, genre]).join(', ');
    syncGenreShortcuts();
  };
}
$('#metadata-filters').onsubmit = event => {
  event.preventDefault();
  const form = event.currentTarget;
  if (!selectArtistFromInput()) return;
  const next = {...defaults, artist: draftArtists.join(';'), keep_unknown_bpm: form.elements.keep_unknown_bpm.checked,
    keep_unknown_genre: form.elements.keep_unknown_genre.checked};
  for (const field of ['title', 'album', 'status']) next[field] = form.elements[field].value.trim();
  for (const field of ['genre', 'exclude_genre']) next[field] = tags(form.elements[field].value).join(', ');
  for (const field of ['year_from', 'year_to', 'bpm_from', 'bpm_to']) {
    if (form.elements[field].value) next[field] = Number(form.elements[field].value);
  }
  for (const field of ['duration_from', 'duration_to']) {
    const value = form.elements[field].value;
    if (!value) continue;
    const [first, seconds] = value.split(':').map(Number);
    next[field] = seconds === undefined ? first : first * 60 + seconds;
  }
  if (next.duration_from > next.duration_to || next.year_from > next.year_to || next.bpm_from > next.bpm_to) {
    filterError('The end of each range must be at or above its start.');
    return;
  }
  hideFilters();
  if (JSON.stringify(criteria) !== JSON.stringify(next)) {
    criteria = next;
    applyViewChange();
  }
};
$('#select-page').onchange = event => {
  for (const track of library?.items || []) {
    if (event.target.checked) selected.add(track.id);
    else selected.delete(track.id);
  }
  selectedDownloadable = 0;
  updateViewControls();
  refreshSelectionCount();
};
$('#clear-selection').onclick = () => { selected.clear(); refreshSelectionCount(); };
pageSizeSelect.onchange = event => {
  clearTimeout(queryTimer);
  queryTimer = undefined;
  pageSize = Number(event.target.value);
  page = 0;
  loadTracks();
};
$('#previous').onclick = () => { page = Math.max(0, page - 1); loadTracks(); };
$('#next').onclick = () => { page++; loadTracks(); };
function startBulk(button, {downloadDirectly = false} = {}) {
  return action(button, async () => {
    updateViewControls();
    const body = {...scope(), download_directly: downloadDirectly};
    if (selected.size) body.track_ids = [...selected];
    const batch = await api('bulk', 'POST', body);
    selected.clear();
    if (downloadDirectly) toast(`${count(batch.total, 'track')} added to the batch. Strong matches will download automatically.`);
    await showBulk(batch.id, {openDialog: !downloadDirectly});
    await refresh();
  });
}
$('#queue-all').onclick = event => startBulk(event.currentTarget);
$('#download-directly').onclick = event => startBulk(event.currentTarget, {downloadDirectly: true});
$('#view-bulk').onclick = () => { if (overview?.bulk_batches.length) showBulk(overview.bulk_batches[0].id); };
$('#open-batch').onclick = () => showBulk(bulkId);
$('#bulk-switch').onchange = event => showBulk(Number(event.target.value));
$('#bulk-attention').onchange = () => { bulkPage = 0; refreshBulk(); };
for (const [selector, step] of [['#bulk-previous', -1], ['#bulk-next', 1]]) {
  $(selector).onclick = () => { bulkPage += step; $('#bulk-matches').scrollTop = 0; refreshBulk(); };
}
$('#bulk-confirm').onclick = () => action($('#bulk-confirm'), async () => {
  const plan = bulkPlan;
  const revision = plan.revision || plan.streaming_revision;
  if (!revision) return;
  setBulkError();
  await api(`bulk/${plan.id}/confirm`, 'POST', {revision, approve_remaining: !plan.revision});
  await refreshBulk();
  await refresh();
}, message => { setBulkError(message); refreshBulk(); });
$('#bulk-cancel').onclick = () => action($('#bulk-cancel'), async () => {
  await api(`bulk/${bulkId}/cancel`, 'POST');
  bulkId = null;
  bulkPlan = null;
  $('#batch-banner').hidden = true;
  $('#bulk-dialog').close();
  await refresh();
}, setBulkError);
$('#pause-queue').onclick = () => action($('#pause-queue'), async () => {
  const paused = !overview.settings.queue_paused;
  await api(`queue/${paused ? 'pause' : 'resume'}`, 'POST');
  overview.settings.queue_paused = paused;
  renderQueueNote();
  await refresh();
});

$('#scan-library').onclick = () => action($('#scan-library'), async () => {
  toast('Scanning configured music folders…');
  const result = await api('library/scan', 'POST');
  const relinked = result.relinked ? ` · ${count(result.relinked, 'track')} relinked` : '';
  const errors = result.errors ? ` ${count(result.errors, 'read error')}.` : '';
  toast(`${count(result.indexed, 'tagged file')} indexed · ${count(result.matched, 'track')} matched${relinked}.${errors} ${result.warnings.join(' ')}`);
  await refresh();
});
$('#open-settings').onclick = () => action($('#open-settings'), async () => {
  if (!overview) overview = await api('status');
  const elements = $('#settings-form').elements;
  for (const [key, value] of Object.entries(overview.settings)) {
    const input = elements.namedItem(key);
    if (!input) continue;
    if (input.type === 'checkbox') input.checked = value;
    else input.value = value;
  }
  setText('#redirect-uri', overview.spotify.redirect_uri);
  setText('#music-dirs', overview.music_dirs.join(' · '));
  $('#settings-dialog').showModal();
});
$('#settings-form').onsubmit = event => {
  event.preventDefault();
  const form = event.currentTarget;
  action(form.querySelector('[type="submit"]'), async () => {
    const data = Object.fromEntries(new FormData(form));
    for (const key of ['min_bitrate', 'duration_tolerance', 'search_seconds', 'search_workers', 'max_inflight', 'peer_slot_target']) {
      data[key] = Number(data[key]);
    }
    data.fast_search = form.elements.fast_search.checked;
    data.auto_download = form.elements.auto_download.checked;
    await api('settings', 'PUT', data);
    $('#settings-dialog').close();
    toast('Preferences saved.');
    await refresh();
  });
};
$('#spotify-disconnect').onclick = () => action($('#spotify-disconnect'), async () => {
  await api('spotify/disconnect', 'POST');
  $('#settings-dialog').close();
  await refresh();
});
for (const button of document.querySelectorAll('.close-dialog')) {
  button.onclick = () => button.closest('dialog').close();
}
for (const dialog of document.querySelectorAll('dialog')) {
  const isBackdrop = event => {
    if (event.target !== dialog) return false;
    const bounds = dialog.getBoundingClientRect();
    return event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom;
  };
  let pressedBackdrop = false;
  dialog.addEventListener('pointerdown', event => { pressedBackdrop = isBackdrop(event); });
  dialog.addEventListener('click', event => {
    if (pressedBackdrop && isBackdrop(event)) dialog.close();
    pressedBackdrop = false;
  });
}

async function checkSlskd() {
  const result = await api('slskd/status').catch(() => ({}));
  slskdConnected = Boolean(result.reachable && result.session?.isConnected && result.session.isLoggedIn);
  setText('#slskd-state', slskdConnected ? 'Soulseek connected' : result.reachable ? 'Soulseek login needed' : 'slskd offline');
  $('#slskd-dot').classList.toggle('offline', !slskdConnected);
  renderQueueNote();
}

async function start() {
  const auth = new URLSearchParams(location.search).get('spotify');
  if (auth) history.replaceState({}, '', '/');
  likedRequested = auth === 'liked';
  await refresh();
  if (auth === 'denied' || auth === 'failed') {
    toast(auth === 'denied' ? 'Spotify authorization was cancelled.' : 'Spotify login failed. Check the redirect URI in Preferences.', true);
  }
}

start();
checkSlskd();
setInterval(() => { if (!document.hidden) refresh(); }, 4000);
setInterval(() => { if (!document.hidden) checkSlskd(); }, 20000);
