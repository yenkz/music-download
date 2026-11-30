'use strict';
const $ = (selector) => document.querySelector(selector);
let overview, playlist = null, filter = '', page = 0, trackItems = [], busy = false;
let toastTimer, searchTimer;
const pageSize = 50;
const selectedTracks = new Map(), selectedArtists = new Set(), chosenFiles = new Map();
let artistItems = [], artistPlaylist = null, reviewTracks = [], batchDownloading = false;
const labels = {ready:'Ready',pending:'In search queue',searching:'Searching',review:'Review matches',not_found:'Not found',submitting:'Confirming',queued:'Queued in slskd',downloading:'Downloading',downloaded:'Collected',failed:'Failed',skipped:'Skipped'};
function node(tag, className, text) { const n = document.createElement(tag); if(className) n.className=className; if(text!==undefined) n.textContent=text; return n; }
function toast(message,error=false) { clearTimeout(toastTimer); const n=$('#toast'); n.textContent=message;n.className=error?'error':'';n.hidden=false;toastTimer=setTimeout(()=>n.hidden=true,error?20000:10000); }
async function api(path, method='GET', body) {
  const options={method,headers:{'X-Local-Request':'1'}};
  if(body instanceof FormData) options.body=body;
  else if(body!==undefined) {options.headers['Content-Type']='application/json'; options.body=JSON.stringify(body);}
  const response=await fetch('/api/'+path,options);
  const result=await response.json();
  if(!response.ok) throw new Error(typeof result.detail==='string'?result.detail:'Check the values and try again.');
  return result;
}
async function action(button, work) { if(button.disabled)return;button.disabled=true; try{await work();await refresh();}catch(e){toast(e.message,true);}finally{button.disabled=false;} }
function formatTime(ms) { if(!ms)return '—';const sec=Math.round(ms/1000);return `${Math.floor(sec/60)}:${String(sec%60).padStart(2,'0')}`; }
async function refresh() {
  if(busy)return;busy=true;
  try {
    overview=await api('status');
    const c=overview.counts;
    $('#stat-total').textContent=overview.total.toLocaleString();$('#library-count').textContent=overview.total;
    $('#stat-downloaded').textContent=(c.downloaded||0).toLocaleString();
    $('#stat-queued').textContent=['pending','searching','submitting','queued','downloading'].reduce((sum,s)=>sum+(c[s]||0),0).toLocaleString();
    $('#stat-duplicates').textContent=overview.duplicates_saved.toLocaleString();$('#review-count').textContent=c.review||0;
    $('#playlist-count').textContent=overview.playlists.length;
    $('#spotify-state').textContent=overview.spotify.connected?'Spotify connected':'Login required';
    $('#spotify-connect').textContent=overview.spotify.connected?'Reconnect':'Connect';
    $('#spotify-browse').disabled=!overview.spotify.connected;
    $('#pause-queue').textContent=overview.settings.queue_running?'Pause queue':'Resume queue';
    $('#queue-note').textContent=overview.queue_error?`Queue connection: ${overview.queue_error}`:
      `${overview.settings.auto_download?'Strong matches download automatically. Other results stay in review.':'Automatic downloading is off. Open Review matches to choose a file, or enable Download strong matches automatically in Preferences.'} ${overview.settings.queue_running?'':'Queue paused. Existing slskd transfers continue.'}`;
    $('#playlists').replaceChildren();
    if(!overview.playlists.length)$('#playlists').append(node('p','sidebar-empty','Your imported playlists will live here.'));
    for(const p of overview.playlists){
      const b=node('button',`playlist-item${playlist===p.id?' active':''}`);b.append(node('span','playlist-initial','♫'));
      const wrap=node('span');wrap.append(node('span','playlist-name',p.name),node('small','',`${p.track_count} tracks · ${p.downloaded||0} collected`));b.append(wrap);
      b.addEventListener('click',()=>{playlist=p.id;page=0;refresh();});$('#playlists').append(b);
    }
    $('#all-tracks').classList.toggle('active',playlist===null);
    const current=overview.playlists.find(p=>p.id===playlist);
    $('#view-title').textContent=current?current.name:'Your library';
    $('#view-description').textContent=current?`${current.track_count} tracks · shared tracks use the same download`:'One track library, shared by every playlist.';
    const params=new URLSearchParams({limit:pageSize,offset:page*pageSize,query:$('#search').value});
    if(playlist!==null)params.set('playlist_id',playlist);if(filter)params.set('status',filter);
    const library=await api('tracks?'+params);
    trackItems=library.items;
    for(const t of trackItems)if(selectedTracks.has(t.id))selectedTracks.set(t.id,t);
    renderTracks();
    $('#table-count').textContent=library.total?`${page*pageSize+1}–${page*pageSize+library.items.length} of ${library.total.toLocaleString()} tracks`:'0 tracks';
    $('#previous').disabled=page===0;$('#next').disabled=(page+1)*pageSize>=library.total;
    $('#empty-state').hidden=library.items.length>0;
    if(library.total===0&&overview.total>0){$('#empty-state h3').textContent='No tracks in this view.';$('#empty-state p').textContent='Try another filter or search.';}
    else{$('#empty-state h3').textContent='A collection starts with a playlist.';$('#empty-state p').textContent='Connect Spotify or drop an Exportify CSV above. Tracks shared across playlists will be kept together.';}
  }catch(e){toast(e.message,true);}finally{busy=false;}
}
function renderTracks(){
  $('#tracks').replaceChildren();
  for(const [i,t] of trackItems.entries()){
    const row=node('tr');row.dataset.trackId=t.id;
    const selection=node('td','selection-col'),checkbox=node('input');checkbox.type='checkbox';checkbox.checked=selectedTracks.has(t.id);checkbox.setAttribute('aria-label',`Select ${t.title} by ${t.artist}`);
    checkbox.onchange=()=>{if(checkbox.checked)selectedTracks.set(t.id,t);else selectedTracks.delete(t.id);updateSelection();};selection.append(checkbox);
    row.append(selection,node('td','track-number',page*pageSize+i+1));
    const cell=node('td');const flex=node('div','track-cell');flex.append(node('span','track-art','♫'));
    const details=node('div');const name=node('span','track-name',t.title);name.title=t.title;details.append(name,node('p','artist-name',t.artist));flex.append(details);cell.append(flex);row.append(cell);
    const album=node('td','album-cell',t.album||'—');album.title=t.album;row.append(album,node('td','',formatTime(t.duration_ms)));
    const status=node('td');const badge=node('span','status '+t.status,labels[t.status]||t.status);badge.title=t.error||t.local_path||'';status.append(badge);
    if(t.status==='downloading'){const progress=node('progress');progress.max=100;progress.value=t.progress;progress.setAttribute('aria-label',`${Math.round(t.progress)}% downloaded`);status.append(progress);}
    row.append(status);const actions=node('td');
    if(t.status==='review'){const b=node('button','row-button','Review →');b.onclick=()=>showMatches(t);actions.append(b);}
    else if(['ready','not_found','failed','skipped'].includes(t.status)){const b=node('button','row-button',t.status==='ready'?'Find →':'Retry');b.onclick=()=>action(b,async()=>{await api(`tracks/${t.id}/retry`,'POST');toast('Track added to the search queue.');});actions.append(b);}
    else if(t.error){const b=node('button','text-button','Details');b.onclick=()=>toast(t.error,true);actions.append(b);}
    row.append(actions);$('#tracks').append(row);
  }
  updateSelection();
}
function updateSelection(){
  const count=selectedTracks.size;
  $('#selection-count').textContent=`${count.toLocaleString()} ${count===1?'track':'tracks'} selected`;
  for(const id of ['clear-selection','find-selected','review-selected'])$('#'+id).disabled=count===0||(id==='review-selected'&&batchDownloading);
  const checked=trackItems.filter(t=>selectedTracks.has(t.id)).length;
  $('#select-page').checked=trackItems.length>0&&checked===trackItems.length;
  $('#select-page').indeterminate=checked>0&&checked<trackItems.length;
  $('#select-page').disabled=trackItems.length===0;
  for(const row of $('#tracks').children){const selected=selectedTracks.has(Number(row.dataset.trackId));row.classList.toggle('selected',selected);row.querySelector('input[type="checkbox"]').checked=selected;}
}
async function reloadSelection(){
  const ids=[...selectedTracks.keys()];
  if(!ids.length)return [];
  const result=await api('tracks/selection','POST',{track_ids:ids});
  for(const id of ids)selectedTracks.delete(id);
  for(const t of result.items)selectedTracks.set(t.id,t);
  updateSelection();return result.items;
}
function renderArtists(){
  const query=$('#artist-search').value.trim().toLocaleLowerCase();$('#artist-list').replaceChildren();
  const artists=artistItems.filter(a=>a.name.toLocaleLowerCase().includes(query));
  if(!artists.length)$('#artist-list').append(node('p','sidebar-empty','No artists found.'));
  for(const artist of artists){
    const row=node('label','artist-option'),input=node('input');input.type='checkbox';input.checked=selectedArtists.has(artist.name);
    const details=node('span');details.append(node('b','',artist.name),node('small','',`${artist.track_count} ${artist.track_count===1?'track':'tracks'}`));row.append(input,details);
    input.onchange=()=>{if(input.checked)selectedArtists.add(artist.name);else selectedArtists.delete(artist.name);updateArtistSelection();};$('#artist-list').append(row);
  }
}
function updateArtistSelection(){
  const count=selectedArtists.size;$('#artist-selection-count').textContent=`${count} ${count===1?'artist':'artists'} selected`;$('#add-artists').disabled=count===0;
}
function matchDetails(c){
  const details=node('div');const parts=c.filename.replaceAll('\\','/').split('/');
  details.append(node('p','match-file',parts.pop()));
  const meta=node('p','match-meta');meta.append(node('span','status '+(c.strong?'downloaded':'review'),c.strong?'Strong match':'Check match'),document.createTextNode(` ${c.format.toUpperCase()}${c.bitrate?' · '+c.bitrate+' kbps':''} · ${formatTime(c.length*1000)} · ${(c.size/1048576).toFixed(1)} MB · ${c.username} · ${c.free_slot?'free slot':c.queue_length+' queued'}`));
  details.append(meta,node('p','match-directory',parts.join(' / ')));return details;
}
function showMatches(track){
  $('#match-title').textContent=track.title;$('#match-artist').textContent=track.artist;$('#matches').replaceChildren();
  for(const [i,c] of track.candidates.entries()){
    const item=node('div','match-item');item.append(matchDetails(c));
    const b=node('button','button primary','Download');b.onclick=()=>action(b,async()=>{const result=await api(`tracks/${track.id}/download`,'POST',{index:i});$('#matches-dialog').close();toast(result.status==='submitting'?'Submission is being reconciled. Check the track status.':result.status==='failed'?result.error:'Download sent to slskd.',result.status==='failed');});item.append(b);$('#matches').append(item);
  }
  const skip=node('button','text-button','Skip this track');skip.onclick=()=>action(skip,async()=>{await api(`tracks/${track.id}/skip`,'POST');$('#matches-dialog').close();});$('#matches').append(skip);$('#matches-dialog').showModal();
}
function renderBatchReview(){
  $('#batch-matches').replaceChildren();
  for(const track of reviewTracks){
    const group=node('fieldset','review-track'),legend=node('legend');legend.append(node('b','',track.title),node('span','',track.artist));group.append(legend);
    if(track.reviewError){const error=node('p','review-error',track.reviewError);error.setAttribute('role','alert');group.append(error);}
    for(const [index,candidate] of track.candidates.entries()){
      const option=node('label','match-item match-option'),radio=node('input');radio.type='radio';radio.name=`match-${track.id}`;radio.value=index;radio.checked=chosenFiles.get(track.id)===index;
      radio.onchange=()=>{chosenFiles.set(track.id,index);updateChosenFiles();};option.append(radio,matchDetails(candidate));group.append(option);
    }
    const later=node('label','review-later'),radio=node('input');radio.type='radio';radio.name=`match-${track.id}`;radio.checked=!chosenFiles.has(track.id);radio.onchange=()=>{chosenFiles.delete(track.id);updateChosenFiles();};later.append(radio,document.createTextNode('Choose later'));group.append(later);$('#batch-matches').append(group);
  }
  updateChosenFiles();
}
function updateChosenFiles(){
  const count=chosenFiles.size;$('#batch-chosen-count').textContent=`${count} ${count===1?'file':'files'} chosen`;
  $('#download-selected').disabled=count===0||batchDownloading;
  $('#download-selected').textContent=count?`Download ${count} chosen ${count===1?'file':'files'}`:'Download chosen files';
}
async function downloadChosenFiles(){
  if(batchDownloading||!chosenFiles.size)return;
  batchDownloading=true;updateSelection();updateChosenFiles();
  $('#batch-review-dialog').querySelectorAll('input').forEach(input=>input.disabled=true);
  const choices=[...chosenFiles],completed=new Set();let submitted=0,unconfirmed=0;const errors=[];
  try{
    for(const [position,[id,index]] of choices.entries()){
      const track=reviewTracks.find(t=>t.id===id);$('#download-selected').textContent=`Sending ${position+1} of ${choices.length}…`;
      try{
        const result=await api(`tracks/${id}/download`,'POST',{index});selectedTracks.set(id,result);completed.add(id);chosenFiles.delete(id);
        if(result.status==='failed')errors.push(`${track.title}: ${result.error||'Download failed.'}`);
        else{selectedTracks.delete(id);submitted++;if(result.status==='submitting')unconfirmed++;}
      }catch(error){track.reviewError=error.message;errors.push(`${track.title}: ${error.message}`);}
    }
    reviewTracks=reviewTracks.filter(t=>!completed.has(t.id));
    if(!reviewTracks.length)$('#batch-review-dialog').close();
    toast(`${submitted} ${submitted===1?'download':'downloads'} sent to slskd.${unconfirmed?` ${unconfirmed} awaiting confirmation.`:''}${errors.length?' '+errors.join(' · '):''}`,errors.length>0);
  }finally{
    batchDownloading=false;renderBatchReview();updateSelection();await refresh();
  }
}
async function importFiles(files){
  if(!files.length)return;
  const data=new FormData();for(const file of files)data.append('files',file);
  $('#drop-zone b').textContent='Importing…';
  try{
    const r=await api('import/csv','POST',data);const lines=r.results.map(p=>p.error?`${p.name}: ${p.error}`:`${p.name}: ${p.new} new, ${p.duplicates} already in library${p.skipped?', '+p.skipped+' skipped':''}`);
    toast(lines.join(' · '),r.results.some(p=>p.error));await refresh();
  }catch(e){toast(e.message,true);}finally{$('#drop-zone b').textContent='Choose CSV files';$('#csv-files').value='';}
}
$('#csv-files').addEventListener('change',e=>importFiles([...e.target.files]));
$('#drop-zone').addEventListener('dragover',e=>{e.preventDefault();$('#drop-zone').classList.add('dragging');});
$('#drop-zone').addEventListener('dragleave',()=>$('#drop-zone').classList.remove('dragging'));
$('#drop-zone').addEventListener('drop',e=>{e.preventDefault();$('#drop-zone').classList.remove('dragging');importFiles([...e.dataTransfer.files]);});
$('#spotify-connect').onclick=()=>action($('#spotify-connect'),async()=>{const r=await api('spotify/connect','POST');window.location.assign(r.url);});
$('#spotify-form').onsubmit=e=>{e.preventDefault();action($('#spotify-form button'),async()=>{const r=await api('import/spotify','POST',{url:$('#spotify-url').value});toast(`${r.name}: ${r.new} new tracks, ${r.duplicates} already in your library.`);$('#spotify-url').value='';});};
$('#spotify-browse').onclick=()=>action($('#spotify-browse'),async()=>{
  const playlists=await api('spotify/playlists');$('#spotify-playlists').replaceChildren();
  if(!playlists.length)$('#spotify-playlists').append(node('p','match-hint','No playlists found. You can still import CSVs.'));
  for(const p of playlists){const row=node('div','browse-item');const d=node('div');d.append(node('p','',p.name),node('small','',`${p.owner}${p.count!==null?' · '+p.count+' tracks':''}`));row.append(d);const b=node('button','button compact','Import');b.onclick=()=>action(b,async()=>{const r=await api('import/spotify','POST',{url:p.id});toast(`${r.name}: ${r.new} new, ${r.duplicates} already in library.`);});row.append(b);$('#spotify-playlists').append(row);}$('#browse-dialog').showModal();
});
$('#all-tracks').onclick=()=>{playlist=null;page=0;refresh();};
$('#select-page').onchange=e=>{for(const t of trackItems){if(e.target.checked)selectedTracks.set(t.id,t);else selectedTracks.delete(t.id);}updateSelection();};
$('#clear-selection').onclick=()=>{selectedTracks.clear();updateSelection();};
$('#select-artists').onclick=()=>action($('#select-artists'),async()=>{
  artistPlaylist=playlist;const params=new URLSearchParams();if(artistPlaylist!==null)params.set('playlist_id',artistPlaylist);
  artistItems=await api('artists?'+params);selectedArtists.clear();$('#artist-search').value='';
  const current=overview.playlists.find(p=>p.id===artistPlaylist);$('#artists-scope').textContent=`Add all tracks by these artists from ${current?current.name:'your library'}, including tracks on other pages.`;
  renderArtists();updateArtistSelection();$('#artists-dialog').showModal();
});
$('#artist-search').oninput=renderArtists;
$('#add-artists').onclick=()=>action($('#add-artists'),async()=>{
  const result=await api('tracks/selection','POST',{artists:[...selectedArtists],playlist_id:artistPlaylist});let added=0;
  for(const track of result.items){if(!selectedTracks.has(track.id))added++;selectedTracks.set(track.id,track);}
  updateSelection();$('#artists-dialog').close();toast(`${added} ${added===1?'track':'tracks'} added to your selection.`);
});
$('#find-selected').onclick=()=>action($('#find-selected'),async()=>{
  const tracks=await reloadSelection();if(!tracks.length)return;
  const result=await api('queue','POST',{track_ids:tracks.map(t=>t.id),retry:true});
  toast(result.queued?`${result.queued} selected tracks added to the search queue. ${overview.settings.auto_download?'Strong matches will download automatically.':'Use Review selected when matches are ready.'}`:'Selected tracks are already searching, awaiting review, transferring, or collected.');
});
$('#review-selected').onclick=()=>action($('#review-selected'),async()=>{
  const tracks=await reloadSelection();reviewTracks=tracks.filter(t=>t.status==='review'&&t.candidates.length);chosenFiles.clear();
  if(!reviewTracks.length){toast('No selected tracks have matches awaiting review. Use Find selected to search for missing tracks first.');return;}
  $('#batch-review-summary').textContent=`${reviewTracks.length} of ${tracks.length} selected tracks awaiting review.`;
  renderBatchReview();$('#batch-review-dialog').showModal();
});
$('#download-selected').onclick=downloadChosenFiles;
document.querySelectorAll('.filter').forEach(b=>b.onclick=()=>{filter=b.dataset.status;page=0;document.querySelectorAll('.filter').forEach(n=>n.classList.toggle('active',n===b));refresh();});
$('#search').oninput=()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{page=0;refresh();},250);};
$('#previous').onclick=()=>{page=Math.max(0,page-1);refresh();};$('#next').onclick=()=>{page++;refresh();};
$('#queue-all').onclick=()=>action($('#queue-all'),async()=>{const r=await api('queue','POST',{playlist_id:playlist});toast(`${r.queued} tracks added to the search queue. ${overview.settings.auto_download?'Strong matches will download automatically.':'Open Review matches to choose files before they download.'}`);});
$('#retry-all').onclick=()=>action($('#retry-all'),async()=>{const r=await api('queue','POST',{playlist_id:playlist,retry:true});toast(`${r.queued} tracks added to the search queue.`);});
$('#pause-queue').onclick=()=>action($('#pause-queue'),async()=>{await api('queue/'+(overview.settings.queue_running?'pause':'resume'),'POST');});
$('#scan-library').onclick=()=>action($('#scan-library'),async()=>{toast('Scanning configured music folders…');const r=await api('library/scan','POST');toast(`${r.indexed} tagged files indexed; ${r.matched} tracks matched. ${r.untagged} untagged, ${r.errors} unreadable.${r.warnings.length?' '+r.warnings.join(' '):''}`);});
$('#open-settings').onclick=()=>{
  for(const [key,value] of Object.entries(overview.settings)){const input=$('#settings-form').elements.namedItem(key);if(input){if(input.type==='checkbox')input.checked=value;else input.value=value;}}
  $('#redirect-uri').textContent=overview.spotify.redirect_uri;$('#music-dirs').textContent=overview.music_dirs.join('; ');$('#settings-dialog').showModal();
};
$('#settings-form').onsubmit=e=>{e.preventDefault();action($('#settings-form button[type="submit"]'),async()=>{const data=Object.fromEntries(new FormData(e.target));for(const key of ['min_bitrate','duration_tolerance','search_seconds','search_workers','max_inflight'])data[key]=Number(data[key]);data.auto_download=e.target.elements.auto_download.checked;await api('settings','PUT',data);$('#settings-dialog').close();toast('Preferences saved. They apply to new searches.');});};
$('#spotify-disconnect').onclick=()=>action($('#spotify-disconnect'),async()=>{await api('spotify/disconnect','POST');toast('Spotify disconnected. Imported playlists remain in your library.');});
document.querySelectorAll('.close-dialog').forEach(b=>b.onclick=()=>b.closest('dialog').close());
document.querySelectorAll('dialog').forEach(d=>d.addEventListener('click',e=>{if(e.target===d){const r=d.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)d.close();}}));
async function checkSlskd(){try{const r=await api('slskd/status');const connected=r.reachable&&r.session?.isLoggedIn;$('#slskd-state').textContent=connected?'Soulseek connected':r.reachable?'slskd online · check login':'slskd offline';$('#slskd-dot').classList.toggle('offline',!connected);}catch(e){$('#slskd-state').textContent='slskd offline';$('#slskd-dot').classList.add('offline');}}
const authResult=new URLSearchParams(window.location.search).get('spotify');
if(authResult){toast(authResult==='connected'?'Spotify connected. Import a playlist to get started.':authResult==='denied'?'Spotify login was cancelled. CSV import is always available.':'Spotify login failed. Check the exact redirect URI and reconnect.',authResult==='failed');history.replaceState({},'', '/');}
refresh();checkSlskd();setInterval(()=>{if(!document.hidden)refresh();},4000);setInterval(()=>{if(!document.hidden)checkSlskd();},30000);
