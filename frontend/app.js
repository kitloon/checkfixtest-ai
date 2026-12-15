import {hideReportSecrets,mountConnections} from './report-connections.js';
import {aiEngineLabel, aiEngineOptions, aiConnectionFields, applySavedAIProfiles, bindAIKeyVisibility, collectAIConnection, hideAIKeys, syncAIConnection} from './ai-connection.js?v=checkfixtest-brand';
const app = document.querySelector('#app');
const header = document.querySelector('#header');
const modal = document.querySelector('#modal');
const toast = document.querySelector('#toast');
const query = new URLSearchParams(location.search);
const embedded = query.get('embed') === '1';
const projectId = query.get('project_id');
const projectDirectory = '/projects-preview.html';
const brandWordmark = '<span class="brand-mark" aria-hidden="true"></span><span>CheckFixTest <span class="brand-ai">AI</span></span>';
const directoryEntry = !projectId && !embedded && !query.has('report_page');
const workspaceRoutes = ['report','inbox','board','detail','setup'];
const stages = ['New', 'Confirmed', 'Fixing', 'Testing', 'Fixed'];
const stageDescriptions = {
  New: 'The report is waiting for someone to confirm the issue.',
  Confirmed: 'The report is confirmed and ready to work on.',
  Fixing: 'Waiting for a repair to start.',
  Testing: 'A passing test moves the issue to Fixed.',
  Fixed: 'The fix passed verification.'
};
let state = null;
let route = workspaceRoute();
let authMode = 'login';
let selectedFeedback = null;
let selectedTicket = null;
let viewedTestResult = null;
let historyOpen = !embedded && matchMedia('(min-width: 761px)').matches;
let draft = freshDraft();
let busy = false;
let polling = false;
let lastPollAt = 0;
let pendingRender = false;
const codexAnswerDrafts = new Map();
const commentDrafts = new Map();
let toastTimer;
let reportSentTimer;
let context = null;
let embedConfig = null;
const filters = {text:'',status:'All',module:'All',owner:'All',approvalsOnly:false};
document.body.classList.toggle('embedded', embedded);

function freshDraft() {
  return {description:'',expected:'',file:null,preview:'',key:crypto.randomUUID(),sending:false,lastSent:null};
}
function resetReportDraft() {
  clearTimeout(reportSentTimer);
  if(draft.preview)URL.revokeObjectURL(draft.preview);
  draft=freshDraft();
}
function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function badge(status) {
  return '<span class="badge '+esc(status.toLowerCase())+'">'+esc(status)+'</span>';
}
function fbId(id) { return 'FB-'+id; }
function qaId(id) { return 'QA-'+id; }
function reportContext(r) {
  return r.page_url || r.app_version ? '<p class="muted">'+(r.page_url?'Page · '+esc(r.page_url):'')+(r.app_version?'<br>Version · '+esc(r.app_version):'')+'</p>' : '';
}
function analysisSetupHint() {
  if(state.ai_engine==='api')return 'The selected API connection is incomplete. Check AI connection in Project setup.';
  return `Check the ${aiEngineLabel(state.ai_engine)} installation and sign-in on the CheckFixTest AI server.`;
}
function staff() { return state && ['staff','admin'].includes(state.user.role); }
function date(value, options={dateStyle:'medium',timeStyle:'short'}) {
  if (!value) return 'Unknown date';
  const d = new Date(value.endsWith?.('Z') || /[+-]\d\d:\d\d$/.test(value) ? value : value+'Z');
  return Number.isNaN(d.getTime()) ? value : new Intl.DateTimeFormat('en-GB',{...options,timeZone:'Asia/Kuala_Lumpur'}).format(d);
}
function notify(message,{duration=4000,centered=false}={}) {
  toast.textContent = message;
  toast.classList.toggle('toast-centered',centered);
  toast.classList.add('visible');
  clearTimeout(toastTimer); toastTimer = setTimeout(()=>toast.classList.remove('visible'),duration);
}
async function api(path, options={}) {
  const headers = {'Accept':'application/json',...options.headers};
  if (projectId) headers['X-Project-ID'] = projectId;
  if (options.body && !(options.body instanceof FormData)) {
    headers['Content-Type']='application/json';
    options.body = JSON.stringify(options.body);
  }
  const response = await fetch('/api'+path,{credentials:'same-origin',...options,headers});
  const type=response.headers.get('content-type') || '';
  const body=type.includes('json') ? await response.json() : {detail:await response.text()};
  if (!response.ok) {
    let message=body.detail || 'Request failed';
    if (Array.isArray(message)) message=message.map(e=>e.msg).join('. ');
    const error=new Error(typeof message==='string'?message:JSON.stringify(message));
    error.status=response.status;
    if (response.status===401 && state) {state=null; renderAuth();}
    throw error;
  }
  return body;
}
async function refresh(renderPage=true) {
  const details=modal.open&&modal.querySelector('[data-stage-ai-details]');
  const ticketId=details?Number(details.dataset.ticketId):0;
  state=await api(ticketId?`/state?activity_ticket_id=${ticketId}`:'/state');
  state.activityHistoryTicketId=ticketId;
  restoreStandaloneContext();
  document.querySelector('#connection').hidden=true;
  if (renderPage) render();
  if(embedded)postParent({type:'qa-pilot-ready'});
}
async function mutate(path,body,message) {
  if (busy) return;
  busy=true;
  const setupDrafts=captureSetupDrafts();
  try {
    const result=await api(path,{method:'POST',body});
    await refresh(false);
    render();restoreSetupDrafts(setupDrafts);
    if (message) notify(message);
    return result;
  } catch(error) {
    if(error.status===409) {
      await refresh(false);render();restoreSetupDrafts(setupDrafts);
      if(error.message===aiAutoCheckRequired){showAiAutoCheckNotice();return;}
      showError(error.message+' The latest data has been loaded. Review it before trying again.');
    } else showError(error.message);
    throw error;
  } finally {busy=false;}
}
function showError(message) {
  let box=document.querySelector('#action-error');
  if(!box) {box=document.createElement('p');box.id='action-error';box.className='error';box.setAttribute('role','alert');app.prepend(box);}
  box.textContent=message;
}
function workspaceRoute() {
  if(embedded)return 'report';
  const requested=location.hash.slice(1);
  if(requested==='requirements'){
    history.replaceState(null,'','#inbox');
    return 'inbox';
  }
  return workspaceRoutes.includes(requested)?requested:'report';
}
function navigate(next) {
  route=next; if(!embedded) location.hash=next;
  filters.text='';render();window.scrollTo(0,0);
}
function linkButton(text,action,id='',cls='') {
  return '<button type="button" class="'+cls+'" data-action="'+action+'" data-id="'+esc(id)+'">'+text+'</button>';
}
function ticket(id=selectedTicket) {return state.tickets.find(t=>t.id===Number(id));}
function reports(t) {return state.feedback.filter(r=>r.ticket_id===t.id);}
async function setFeedback(id) {
  selectedFeedback=Number(id);
  const item=state.feedback.find(r=>r.id===selectedFeedback);
  if(item)selectedTicket=item.ticket_id;
  try {await api('/feedback/'+selectedFeedback+'/read',{method:'POST'});item.unread=false;}catch(error){notify(error.message);}
  render();
}
function dialog(title,body) {
  modal.querySelector('#modal-title').textContent=title;
  const content=modal.querySelector('#modal-body');
  content.innerHTML=body;
  content.scrollTop=0;
  if(!modal.open)modal.showModal();
}
document.querySelector('#modal-close').onclick=()=>modal.close();
function isModalBackdrop(event) {
  if(event.target!==modal)return false;
  const {left,right,top,bottom}=modal.getBoundingClientRect();
  return event.clientX<left||event.clientX>=right||event.clientY<top||event.clientY>=bottom;
}
let backdropPress=false;
modal.addEventListener('pointerdown',event=>{backdropPress=isModalBackdrop(event);});
modal.addEventListener('click',event=>{
  if(backdropPress&&isModalBackdrop(event))modal.close();
  backdropPress=false;
});
modal.addEventListener('close',()=>{
  backdropPress=false;
  const aiDetails=modal.querySelector('[data-stage-ai-details]');
  if(aiDetails){
    const row=app.querySelector(`.issue-progress[data-ticket-id="${aiDetails.dataset.ticketId}"] li[data-stage="${aiDetails.dataset.stage}"]`);
    const control=row?.querySelector('.stage-ai-control:not([hidden]) button');
    (control||row?.querySelector('.stage-step'))?.focus();
  }
  if(modal.querySelector('.report-screenshot-full'))app.querySelector('#open-report-screenshot')?.focus();
  if(modal.querySelector('.ticket-photo-gallery'))app.querySelector('[data-action="ticket-photos"]')?.focus();
  if(!aiDetails&&modal.querySelector('.inbox-timeline'))app.querySelector('[data-action="issue-activity"]')?.focus();
  if(modal.querySelector('#activity-history'))app.querySelector('[data-action="activity"]')?.focus();
  if(modal.querySelector('#run-history-list'))app.querySelector('[data-action="run-history"]')?.focus();
  if(modal.querySelector('#link-project-select'))app.querySelector('[data-link-project]')?.focus();
});

function renderAuth() {
  codexAnswerDrafts.clear();
  commentDrafts.clear();
  document.body.classList.remove('report-page');
  header.innerHTML='<a href="/" class="brand">'+brandWordmark+'</a>';
  const setup=authMode==='setup',register=authMode==='register';
  app.innerHTML='<section class="panel auth-card stack"><div><h1>'+
    (setup?'Create your workspace':register?'Create an account':'Welcome back')+
    '</h1><p class="muted">'+(setup?'Set up the first administrator.':'Sign in to submit and track feedback.')+'</p></div>'+
    '<form id="auth-form" class="stack">'+
    (setup||register?'<label class="field">Name<input name="name" autocomplete="name" maxlength="100" required></label>':'')+
    '<label class="field">Email<input name="email" type="email" autocomplete="username" required></label>'+
    '<label class="field">Password<input name="password" type="password" minlength="10" autocomplete="'+(setup||register?'new-password':'current-password')+'" required></label>'+
    '<p id="auth-error" class="error" role="alert" hidden></p><button class="primary">'+(setup?'Create workspace':register?'Create account':'Sign in')+'</button></form>'+
    (!setup?'<button class="link" id="auth-switch">'+(register?'Already have an account? Sign in':'New here? Create an account')+'</button>':'')+
    (embedded?'<a href="/" target="_blank" rel="noopener">Open sign-in in a new tab</a>':'')+'</section>';
  document.querySelector('#auth-switch')?.addEventListener('click',()=>{authMode=register?'login':'register';renderAuth();});
  document.querySelector('#auth-form').onsubmit=async event=>{
    event.preventDefault();
    const form=event.currentTarget,button=form.querySelector('button');
    button.disabled=true;
    const data=Object.fromEntries(new FormData(form));
    try {
      await api('/auth/'+authMode,{method:'POST',body:data});
      if (directoryEntry) {location.replace(projectDirectory); return;}
      await refresh();
    } catch(e) {
      if (e.status === 403 || e.status === 404) { unavailableProject(e.message); return; }
      const box=document.querySelector('#auth-error');box.hidden=false;box.textContent=e.message;
      button.disabled=false;
    }
  };
}
function renderHeader() {
  const nav=embedded?[]:staff()?[['report','Report issue'],['inbox','Inbox'],['board','Board'],['detail','Ticket detail'],['setup','Project setup']]:[['report','Report issue']];
  header.innerHTML='<a href="'+projectDirectory+'" class="brand" title="All projects">'+brandWordmark+'</a>'+
    '<span class="project-context">'+(embedded?'':'<a href="'+projectDirectory+'">Projects</a> / ')+'<strong>'+esc(state.project.name)+'</strong></span><nav aria-label="Workspace">'+nav.map(([id,title])=>'<button data-action="navigate" data-id="'+id+'" '+(id===route?'aria-current="page"':'')+'>'+title+'</button>').join('')+'</nav>'+
    '<div class="account"><span>'+esc(state.user.name)+'</span>'+linkButton('Sign out','logout')+(embedded?linkButton('×','close','','icon'):'')+'</div>';
}
function render() {
  if(!state){renderAuth();return;}
  if(!staff() && route!=='report') {
    route='report';
    if(!embedded) history.replaceState(null,'','#report');
  }
  document.body.classList.toggle('report-page',route==='report');
  renderHeader();
  app.innerHTML=({report:renderReport,inbox:renderInbox,board:renderBoard,detail:renderDetail,setup:renderSetup}[route]||renderReport)();
  ({report:bindReport,inbox:bindInbox,board:bindBoard,setup:bindSetup}[route]||(()=>{}))();
}
function reportHistoryItems() {
  const own=state.feedback.filter(r=>r.user_id===state.user.id).sort((a,b)=>new Date(b.created_at)-new Date(a.created_at));
  const expanded=new Set([...app.querySelectorAll('.my-report[open]')].map(row=>row.dataset.reportId));
  const groups=new Map();
  for(const report of own) {
    const label=date(report.created_at,{weekday:'short',day:'numeric',month:'short',year:'numeric'});
    if(!groups.has(label))groups.set(label,[]);
    groups.get(label).push(report);
  }
  const sections=[...groups].map(([label,items])=>`<section class="my-report-day"><h3>${esc(label)}</h3>
    ${items.map(r=>`<details class="my-report" data-report-id="${r.id}" ${expanded.has(String(r.id))?'open':''}>
      <summary>
        <span class="my-report-preview">${esc(r.description)}</span>
        <span class="my-report-meta"><strong>${fbId(r.id)}</strong><span>·</span>${esc(date(r.created_at,{timeStyle:'short'}))}</span>
        ${badge(r.status)}
      </summary>
      <div class="my-report-extra">
        <small>Ticket ${qaId(r.ticket_id)}</small>
        ${r.expected?`<p><strong>Expected outcome</strong>${esc(r.expected)}</p>`:''}
        ${r.photo_url?`<a href="${esc(r.photo_url)}" target="_blank" rel="noopener"><img class="report-photo" src="${esc(r.photo_url)}" alt="Submitted photo"></a>`:''}
      </div>
    </details>`).join('')}</section>`).join('');
  return {count:own.length,items:sections||'<p class="muted">Your submitted reports will appear here.</p>'};
}
function renderHistory() {
  const {count,items}=reportHistoryItems();
  return `<aside class="my-reports" aria-labelledby="my-reports-title">
    <h2 id="my-reports-title"><button type="button" data-action="history" aria-expanded="${historyOpen}" aria-controls="my-reports-list">
      My reports <span class="my-reports-count">${count}</span>
    </button></h2>
    <div class="my-reports-body" ${historyOpen?'':'inert'}>
      <div id="my-reports-list" class="my-reports-list">${items}</div>
    </div>
  </aside>`;
}
function renderReport() {
  const enter = !app.querySelector('.report-compose');
  const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘V' : 'Ctrl+V';
  return `<div class="report-workspace ${historyOpen?'with-history':''}">
    ${renderHistory()}
    <section class="panel stack report-compose ${enter?'report-enter':''}">
        <form id="report-form" class="stack">
          <div class="report-description">
            <h1><label for="report-description">What went wrong?</label></h1>
            <div class="report-editor ${draft.file?'has-screenshot':''}">
              <textarea id="report-description" name="description" rows="4" maxlength="2000" aria-describedby="report-paste-hint"
                placeholder="Describe the error you saw…" ${draft.sending?'readonly':''} required>${esc(draft.description)}</textarea>
              <div class="report-attachment" ${draft.file?'':'inert'}>
                <div class="report-attachment-inner">
                  <div class="report-screenshot">
                    <button id="open-report-screenshot" type="button" aria-label="View screenshot">
                      <img alt="" ${draft.file?`src="${esc(draft.preview)}"`:''}>
                      <span>Screenshot</span>
                    </button>
                    <button id="remove-photo" type="button" aria-label="Remove screenshot" title="Remove screenshot">×</button>
                  </div>
                </div>
              </div>
              <small id="report-paste-hint" ${draft.file?'hidden':''}>Paste a screenshot here <kbd>${shortcut}</kbd></small>
              <span id="report-attachment-status" class="report-visually-hidden" role="status"></span>
            </div>
          </div>
          <label class="field report-expected"><span>Expected outcome <span class="muted">(optional)</span></span>
            <input name="expected" maxlength="800" value="${esc(draft.expected)}" placeholder="What should have happened?" ${draft.sending?'readonly':''}>
          </label>
          ${context?`<small class="report-context">Page · ${esc(context.page_url)}${context.version?' · Version '+esc(context.version):''}</small>`:''}
          <p id="report-error" class="error" role="alert" hidden></p>
          <div>
            <button id="send-report" class="primary${draft.lastSent?' report-sent':''}" ${draft.sending?'disabled':''}>${draft.sending?'Sending…':draft.lastSent?'Sent!':'Send report'}</button>
            <p id="report-send-status" class="report-visually-hidden" role="status">${draft.lastSent?`Report sent · ${esc(fbId(draft.lastSent))}`:''}</p>
          </div>
        </form>
    </section>
  </div>`;
}
function setReportSent(id=null) {
  clearTimeout(reportSentTimer);
  draft.lastSent=id;
  const form=app.querySelector('#report-form');
  if(form) {
    const button=form.querySelector('#send-report');
    button.classList.toggle('report-sent',id!==null);
    button.textContent=id===null?'Send report':'Sent!';
    form.querySelector('#report-send-status').textContent=id===null?'':`Report sent · ${fbId(id)}`;
  }
  if(id!==null)reportSentTimer=setTimeout(setReportSent,2000);
}
function updateReportAttachment(form) {
  if(draft.file)form.querySelector('#open-report-screenshot img').src=draft.preview;
  form.querySelector('.report-editor').classList.toggle('has-screenshot',Boolean(draft.file));
  form.querySelector('.report-attachment').inert=!draft.file;
  form.querySelector('#report-paste-hint').hidden=Boolean(draft.file);
}
function setReportPhoto(form,file) {
  if(busy)return;
  const error=form.querySelector('#report-error');
  if(file && (!['image/png','image/jpeg','image/webp'].includes(file.type)||file.size>12*1024*1024)) {
    error.hidden=false;error.textContent='Use a PNG, JPEG or WebP photo up to 12 MB.';return;
  }
  if(file&&draft.lastSent)setReportSent();
  if(draft.preview)URL.revokeObjectURL(draft.preview);
  draft.file=file;draft.preview=file?URL.createObjectURL(file):'';
  updateReportAttachment(form);
  form.querySelector('#report-attachment-status').textContent=file?'Screenshot attached.':'Screenshot removed.';
  error.hidden=true;
}
function bindReport() {
  const form=document.querySelector('#report-form');if(!form)return;
  form.oninput=()=>{
    if(draft.lastSent)setReportSent();
    draft.description=form.elements.description.value;
    draft.expected=form.elements.expected.value;
  };
  const description=form.elements.description;
  description.addEventListener('paste',event=>{
    const clipboard=event.clipboardData;
    if(!clipboard||event.defaultPrevented||busy)return;
    const file=Array.from(clipboard.files).find(item=>item.type.startsWith('image/')) ||
      Array.from(clipboard.items).find(item=>item.kind==='file'&&item.type.startsWith('image/'))?.getAsFile();
    if(file){event.preventDefault();setReportPhoto(form,file);}
  });
  form.querySelector('#open-report-screenshot').onclick=()=>{
    if(draft.preview)dialog('Screenshot',`<img class="report-screenshot-full" src="${esc(draft.preview)}" alt="Pasted screenshot">`);
  };
  form.querySelector('#remove-photo').onclick=()=>{
    setReportPhoto(form,null);
    description.focus();
  };
  form.onsubmit=async event=>{
    event.preventDefault();if(busy)return;
    if(!draft.description.trim()){description.setCustomValidity('Describe the error.');description.reportValidity();description.setCustomValidity('');return;}
    const submittedDraft=draft;
    if(draft.lastSent)setReportSent();
    busy=true;submittedDraft.sending=true;
    const button=form.querySelector('#send-report');
    form.querySelector('#report-error').hidden=true;
    button.disabled=true;button.textContent='Sending…';
    description.readOnly=true;form.elements.expected.readOnly=true;
    const data=new FormData();data.set('description',draft.description.trim());data.set('expected',draft.expected.trim());data.set('idempotency_key',draft.key);
    if(draft.file)data.set('photo',draft.file);if(context){data.set('page_url',context.page_url);data.set('app_version',context.version||'');}
    let saved;
    let error;
    try {saved=await api('/feedback',{method:'POST',body:data});}
    catch(e){error=e;}
    finally{busy=false;submittedDraft.sending=false;}
    if(draft!==submittedDraft||!state)return;

    const activeForm=app.querySelector('#report-form');
    if(activeForm) {
      const activeButton=activeForm.querySelector('#send-report');
      activeButton.disabled=false;
      activeButton.textContent=error?'Retry':'Send report';
      activeForm.elements.description.readOnly=false;
      activeForm.elements.expected.readOnly=false;
    }
    if(error) {
      const box=activeForm?.querySelector('#report-error');
      if(box){box.hidden=false;box.textContent=error.message+' Your input is kept here.';}
      return;
    }

    resetReportDraft();
    setReportSent(saved.id);
    if(!state.feedback.some(report=>report.id===saved.id))state.feedback.unshift(saved);
    lastPollAt=0;
    if(!activeForm)return;

    const nextDescription=activeForm.elements.description;
    nextDescription.value='';
    activeForm.elements.expected.value='';
    updateReportAttachment(activeForm);
    activeForm.querySelector('#report-attachment-status').textContent='';
    const {count,items}=reportHistoryItems();
    app.querySelector('.my-reports-count').textContent=count;
    app.querySelector('#my-reports-list').innerHTML=items;
    if(document.activeElement===document.body||activeForm.contains(document.activeElement))nextDescription.focus({preventScroll:true});
  };
}
function filterOptions(values,selected) {return values.map(x=>'<option '+(x===selected?'selected':'')+'>'+esc(x)+'</option>').join('');}
function filterTools(board=false) {
  return '<div class="tools filters"><input id="search" type="search" aria-label="Search reports" placeholder="Search title or ID" value="'+esc(filters.text)+'">'+
    '<select id="status-filter" aria-label="Status">'+filterOptions(['All',...stages],filters.status)+'</select>'+
    (board?'<select id="owner-filter" aria-label="Owner">'+filterOptions(['All',...new Set(state.tickets.map(t=>t.owner_name||'Unassigned'))],filters.owner)+'</select>':
      '<button id="inbox-approval-filter" type="button" aria-pressed="false" aria-controls="inbox-report-list" hidden>Approval needed <span class="inbox-approval-count"></span></button>')+'</div>';
}
function renderInbox() {
  const all=state.feedback;
  if(!all.some(r=>r.id===selectedFeedback))selectedFeedback=all[0]?.id;
  const current=all.find(r=>r.id===selectedFeedback);
  return '<div class="inbox-grid"><section class="panel stack"><div class="row between"><h1>Inbox</h1><small data-inbox-unread></small></div>'+filterTools()+
    '<div id="inbox-report-list"></div></section>'+
    (current?renderInboxDetail(current):'<section class="panel"><p>Select a feedback record.</p></section>')+'</div>';
}
function updateInboxList() {
  const list=app.querySelector('#inbox-report-list');
  const approvalFilter=app.querySelector('#inbox-approval-filter');
  const {feedback,codex_reviews:reviews}=state;
  const pending=new Set();
  for(const report of feedback) {
    const review=reviews?.[report.ticket_id];
    if(review?.status==='waiting_for_approval'&&review.cross_project?.status==='pending'&&review.cross_project.can_decide===true) {
      pending.add(report.ticket_id);
    }
  }
  // Workspace admins receive Codex settings even when the queue is empty.
  const canFilter=Boolean(state.codex_settings)||pending.size>0;
  const approvalsOnly=canFilter&&filters.approvalsOnly;
  approvalFilter.hidden=!canFilter;
  approvalFilter.setAttribute('aria-pressed',String(approvalsOnly));
  approvalFilter.querySelector('.inbox-approval-count').textContent=pending.size;
  app.querySelector('[data-inbox-unread]').textContent=feedback.filter(report=>report.unread).length+' unread';

  const search=filters.text.toLowerCase();
  const items=feedback.filter(report=>(!approvalsOnly||pending.has(report.ticket_id))&&
    (filters.status==='All'||report.status===filters.status)&&
    [report.description,fbId(report.id),qaId(report.ticket_id),report.user_name].join(' ').toLowerCase().includes(search));
  const focused=list.contains(document.activeElement)?Number(document.activeElement.dataset.id):null;
  list.innerHTML=items.map(report=>{
    const approvalNeeded=pending.has(report.ticket_id);
    const fix=state.auto_fixes?.[report.ticket_id];
    const retry=retryLabel(fix,report.status);
    return `<button type="button" class="report-row ${report.id===selectedFeedback?'selected':''} ${approvalNeeded?'needs-approval':''}" data-action="feedback" data-id="${report.id}">
      <span class="row between"><b>${report.unread?'<i class="dot" aria-label="Unread"></i> ':''}${esc(report.description.slice(0,100))}</b>${badge(report.status)}</span>
      <small>${esc(report.user_name)} · ${date(report.created_at)} · ${qaId(report.ticket_id)}</small>
      ${inboxReviewAttention(reviews?.[report.ticket_id],approvalNeeded)}
      ${retry?`<small class="muted">${retry}</small>`:report.status==='Fixing'&&fix?.status==='failed'?
        '<small class="inbox-fix-attention">Automatic fix failed</small>':''}
    </button>`;
  }).join('')||`<p class="muted">${approvalsOnly?'No matching approvals.':'No matching feedback.'}</p>`;
  if(focused) {
    const focusedRow=list.querySelector('[data-id="'+focused+'"]');
    (focusedRow||(canFilter?approvalFilter:app.querySelector('#search')))?.focus({preventScroll:true});
  }
}
function inboxReviewAttention(review,approvalNeeded) {
  if(approvalNeeded)return '<small class="inbox-approval-badge">Approval needed</small>';
  if(review?.status==='waiting_for_approval'&&review.cross_project?.status==='pending')return '<small>Waiting for admin approval</small>';
  if(review?.status==='waiting_for_input')return '<small class="inbox-needs-input">Needs your input</small>';
  return '';
}
function renderInboxDetail(report) {
  const t=ticket(report.ticket_id);
  return `<div class="inbox-detail">
    <section class="panel inbox-customer" aria-labelledby="inbox-wording">
      <h2 id="inbox-wording">Customer wording</h2>
      <p class="inbox-report-text">${esc(report.description)}</p>
      <p class="inbox-byline muted">${esc(report.user_name)} · ${fbId(report.id)} · ${esc(date(report.created_at))}</p>
      ${report.expected?'<div class="inbox-field"><h3>Expected outcome</h3><p>'+esc(report.expected)+'</p></div>':''}
      ${report.photo_url?'<div class="inbox-field"><h3>Attached photo</h3><a href="'+esc(report.photo_url)+'" target="_blank" rel="noopener"><img class="report-photo" src="'+esc(report.photo_url)+'" alt="Customer evidence"></a></div>':''}
      ${reportContext(report)}
    </section>
    ${t?renderInboxCheck(t):''}
    <section class="panel inbox-issue" aria-labelledby="inbox-history">
      <div class="row between">
        <h2 id="inbox-history">Issue history</h2>
        <span class="row"><strong>${qaId(report.ticket_id)}</strong>${badge(report.status)}${t?issueActivityButton(t):''}</span>
      </div>
      ${issueProgress(report.status,report.ticket_id)}
      <div class="inbox-issue-actions tools">
        ${linkButton('Show on Board ↗','show-board',report.ticket_id)}
        ${t?linkButton('Open ticket →','ticket',t.id,'primary'):''}
      </div>
    </section>
  </div>`;
}
function renderInboxCheck(t) {
  const {summary,details}=inboxCheckContent(t);
  return `<section class="panel inbox-check" aria-labelledby="inbox-check-title">
    <h2 id="inbox-check-title" tabindex="-1">AI check</h2>
    <div data-inbox-conversation>${renderCodexConversation(t)}</div>
    <div data-inbox-check role="status">${summary}</div>
    <div data-inbox-approval>${renderCrossProjectApproval(t)}</div>
    <div data-inbox-answer>${renderCodexAnswer(t)}</div>
    <div data-inbox-details>${details}</div>
    <div data-inbox-local-checks>${renderLocalReviewChecks(t)}</div>
  </section>`;
}
function renderLocalReviewChecks(t) {
  const checks=state.codex_reviews?.[t.id]?.local_checks;
  if(!checks?.length)return '';
  return renderLocalChecks(t.id,checks);
}
function renderLocalChecks(ticketId,checks) {
  const previous=app.querySelector('[data-local-check-ticket]');
  const openChecks=new Set(previous?.dataset.localCheckTicket===String(ticketId)
    ? [...previous.querySelectorAll('details[open]')].map(item=>item.dataset.localCheckId):[]);
  const statuses={passed:'Completed',failed:'Failed',blocked:'Blocked',timed_out:'Timed out'};
  return `<section class="inbox-field" data-local-check-ticket="${ticketId}" aria-label="Local runtime checks">
    <h3>Local runtime checks</h3>
    ${checks.map(check=>{
      const label=check.label||check.id||'Local check';
      const outcome=statuses[check.status]||check.status;
      const status=`<strong class="${['failed','timed_out'].includes(check.status)?'error':''}">${esc(outcome)}</strong>`;
      const exitCode=Number.isInteger(check.exit_code)?` · Exit code ${check.exit_code}`:'';
      const heading=`${esc(label)}${outcome?' · '+status:''}${exitCode}`;
      if(!check.error&&!check.output)return `<div class="browser-http-errors">${heading}</div>`;
      const id=String(check.id||label);
      return `<details class="browser-http-errors" data-local-check-id="${esc(id)}" ${openChecks.has(id)?'open':''}>
        <summary>${heading}</summary>
        ${check.error?`<p class="error">${esc(check.error)}</p>`:''}
        ${check.output&&check.output!==check.error?`<p><code>${esc(check.output)}</code></p>`:''}
      </details>`;
    }).join('')}
  </section>`;
}
function inboxCheckContent(t) {
  const review=state.codex_reviews?.[t.id];
  const run=state.inbox_runs?.[t.id];
  const browser=inboxBrowserSummary(t,review);
  const evidence=inboxBrowserEvidence(run);
  const separate=review && run && run.id!==review.run_id && !['queued','running'].includes(run.status);
  const browserDetails=separate?`<details class="browser-advanced"><summary>Separate browser run #${Number(run.id)}</summary>${browser}</details>`:browser;
  if(!review?.inbox_checklist?.run_id)return {summary:codexReviewSummary(t,review)+browserDetails+evidence,details:''};

  const checklist=review.inbox_checklist;
  const recent=run&&run.id>checklist.run_id;
  const current=recent?latestInboxCheck(review,run):checklist;
  const pending=['queued','running'].includes(review.status);
  const rows=[
    ['跑到哪',current.actual],
    ['卡在哪',current.blocked],
    ['隔离测试',recent&&checklist.isolated?`先前的隔离测试 · ${checklist.isolated}`:checklist.isolated],
    ['还缺什么',pending?'目前无需回复。':current.missing],
    ['其他错误',checklist.other_errors&&(checklist.isolated?`隔离环境 · ${checklist.other_errors}`:checklist.other_errors)]
  ];
  const summary=`<dl class="inbox-checklist" lang="zh">${rows.filter(([,value])=>value).map(([label,value])=>
    `<div><dt>${label}</dt><dd>${esc(shortText(value))}</dd></div>`).join('')}</dl>`;
  const progress=pending?codexReviewSummary(t,review):'';
  const previous=app.querySelector('[data-check-record]');
  const open=previous?.dataset.checkRecord===String(t.id)&&previous.open;
  const details=`<details class="inbox-check-record" data-check-record="${t.id}" ${open?'open':''}>
    <summary lang="zh">查看详细记录</summary>
    <div>${codexReviewSummary(t,review,false)}${browser}</div>
  </details>`;
  return {summary:progress+summary+evidence+codexReviewActions(t,review,true),details};
}
function inboxBrowserEvidence(run) {
  const url=run?.result_screenshot_url;
  if(!/^\/api\/browser-screenshots\/\d+\?project_id=\d+$/.test(url))return '';
  return `<div class="inbox-field"><h3>Browser screenshot</h3>
    <div class="run-shots inbox-run-shot"><a href="${esc(url)}" target="_blank" rel="noopener"
      aria-label="Open browser screenshot from run #${Number(run.id)}"><img src="${esc(url)}" loading="lazy"
      alt="Final browser screenshot"><span>Run #${Number(run.id)}</span></a></div></div>`;
}
function shortText(value,maxLength=140) {
  const line=String(value).trim().replace(/\s+/g,' ');
  return line.length>maxLength?line.slice(0,maxLength-1).trimEnd()+'…':line;
}
function latestInboxCheck(review,run) {
  if(run.status==='queued'||run.status==='running')return {
    actual:run.status==='queued'?'新一轮浏览器测试已排队。':'浏览器正在复测。',
    blocked:'等本次测试结果。',missing:'目前无需回复。'
  };
  const summaryIsCurrent=!run.stale&&review.run_id===run.id&&['succeeded','waiting_for_input'].includes(review.status);
  const bullets=summaryIsCurrent?String(review.summary||'').match(/^[ \t]*-[ \t]+[^\r\n]+$/gm)||[]:[];
  if(bullets.length===3) {
    const [actual,blocked,missing]=bullets.map(line=>line.replace(/^\s*-\s+/,'').trim());
    return {actual,blocked,missing};
  }
  const failed=run.status==='failed'||!['passed','reproduced'].includes(run.outcome);
  return {
    actual:run.stale?'已有旧版本的浏览器记录。':run.outcome==='passed'?'浏览器验证通过。':run.outcome==='reproduced'?'浏览器复现了问题。':
      run.step_count?`已记录 ${run.step_count} 个浏览器步骤。`:'本次还没有记录到浏览器步骤。',
    blocked:run.stale?'本次结果已过期。':failed?(run.error||run.summary||'浏览器未完成本次验证。'):'无',
    missing:review.status==='waiting_for_input'?'请回答下方的问题。':
      run.stale?'需要重新验证。':run.outcome==='reproduced'?'修复后再复测。':run.outcome==='passed'?'无':'等本次结论。'
  };
}
function codexReviewActions(t,review,compact=false) {
  if(review?.status==='failed')return linkButton('Retry analysis','retry-codex',t.id);
  if(review?.status!=='succeeded')return '';
  const resume=review.can_resume?linkButton('Continue analysis','retry-codex',t.id,'primary'):'';
  const copy=review.correction_prompt?linkButton('Copy for AI','copy-ai',t.id,resume?'':'primary'):'';
  return (resume||compact&&copy)?`<div class="tools inbox-handoff">${resume}${copy}</div>`:
    copy?`<div class="row between inbox-handoff"><small class="muted">Correction prompt ready</small>${copy}</div>`:'';
}
function codexReviewSummary(t,review,showActions=true) {
  if(!review)return '';
  if(review.status==='queued'||review.status==='running') {
    const phases={queued:'AI review queued…',source:'AI is checking the report and available source…',launch:'Starting local services…',
      browser:state.inbox_runs?.[t.id]?.status==='running'?'The browser is checking the website…':'Waiting for browser verification…',
      final:'AI is preparing the conclusion and correction prompt…'};
    const phase=phases[review.phase] || (review.status==='queued'?phases.queued:'AI is analyzing this report…');
    return `<p class="inbox-check-progress"><i aria-hidden="true"></i><strong>${esc(phase)}</strong></p>
      ${review.progress&&review.progress!==phase?`<small class="inbox-check-detail">${esc(review.progress)}</small>`:''}`;
  }
  const browserNote=review.browser_note?`<p class="muted">${esc(review.browser_note)}</p>`:'';
  if(review.status==='waiting_for_approval') {
    const summary=review.summary?`<p>${esc(review.summary)}</p>`:'';
    const note=review.cross_project?.status==='pending'?'':browserNote;
    return summary||note?`<div class="inbox-check-result codex-conclusion">${summary}${note}</div>`:'';
  }
  if(review.status==='waiting_for_input') {
    return `<div class="inbox-check-result codex-conclusion"><strong>AI needs your input</strong>
      ${review.summary?`<p>${esc(review.summary)}</p>`:''}${browserNote}</div>`;
  }
  if(review.status==='failed') {
    return `<div class="inbox-check-result"><strong>AI analysis failed</strong><p class="error">${esc(review.error||'No conclusion was returned.')}</p>${browserNote}
      ${showActions?codexReviewActions(t,review):''}</div>`;
  }
  if(review.status!=='succeeded')return '';
  const repair=review.repair_patch?`<details class="browser-advanced"><summary>Suggested code patch</summary><p>${esc(review.repair_note)}</p><pre class="qa-repair-patch">${esc(review.repair_patch)}</pre></details>`:
    review.repair_note?`<p class="muted">${esc(review.repair_note)}</p>`:'';
  return `<div class="inbox-check-result codex-conclusion"><strong>${review.verified?'Verified by browser':'AI conclusion'}</strong><p>${esc(review.summary)}</p>${browserNote}${repair}
    ${showActions?codexReviewActions(t,review):''}</div>`;
}
function renderCrossProjectApproval(t) {
  const approval=state.codex_reviews?.[t.id]?.cross_project;
  if(!approval)return '';
  const statuses={pending:'Approval needed',approved:approval.automatic?'Auto-approved':'Approved',denied:'Declined'};
  const projects=approval.projects||[];
  const status=statuses[approval.status];
  if(!status)return '';
  const actionButton=(label,decision,style)=>
    `<button type="button" class="${style}" data-action="cross-project-decision" data-id="${t.id}" data-request-id="${esc(approval.id)}" data-decision="${decision}">${label}</button>`;
  return `<section class="cross-project-approval" data-approval-status="${esc(approval.status)}" aria-labelledby="cross-project-approval-title">
    <header class="cross-project-header">
      <span class="cross-project-icon">${setupIcon('access')}</span>
      <h3 id="cross-project-approval-title" aria-describedby="cross-project-approval-status" tabindex="-1">Cross-project access</h3>
      <span id="cross-project-approval-status" class="cross-project-status">${status}</span>
    </header>
    ${projects.length?`<ul class="cross-project-list" role="list">${projects.map(project=>`<li>
      <div class="cross-project-target"><strong>${esc(project.name)}</strong><span>Read-only source</span></div>
      <p>${esc(project.reason)}</p>
    </li>`).join('')}</ul>`:''}
    ${approval.status==='pending'?`<footer class="cross-project-footer">
      <small>${approval.can_decide?'For this ticket only.':'A workspace administrator needs to decide this request.'}</small>
      ${approval.can_decide?`<div class="tools">
        ${actionButton('Decline','deny','cross-project-decline')}
        ${actionButton('Approve for this ticket','approve','primary')}
      </div>`:''}
    </footer>`:''}
  </section>`;
}
function codexQuestion(t) {
  const review=state.codex_reviews?.[t.id];
  return review?.status==='waiting_for_input'&&review.question_id&&review.question?review:null;
}
function renderCodexConversation(t) {
  const review=state.codex_reviews?.[t.id];
  const history=review?.reply_history??review?.answers??[];
  if(!history.length)return '';
  return `<ol class="ai-check-conversation" role="list" aria-label="AI check conversation">
    ${history.map(item=>`<li class="ai-check-turn">
      <div class="ai-check-message ai-check-message--ai">
        <small>AI</small>
        ${item.summary?`<p>${esc(item.summary)}</p>`:''}
        ${item.question&&item.question!==item.summary?`<p>${esc(item.question)}</p>`:''}
      </div>
      ${item.answer?`<div class="ai-check-message ai-check-message--reply">
        <small>${item.author_id===state.user.id?'You':'Reply'}${item.answered_at?` · ${esc(date(item.answered_at))}`:''}</small>
        <p>${esc(item.answer)}</p>
      </div>`:''}
    </li>`).join('')}
  </ol>`;
}
function renderCodexAnswer(t) {
  const review=codexQuestion(t);
  if(!review)return '';
  const zh=Boolean(review.inbox_checklist);
  const draft=codexAnswerDrafts.get(`${t.id}:${review.question_id}`);
  return `<form class="codex-answer" data-codex-answer-form data-ticket-id="${t.id}" data-question-id="${esc(review.question_id)}"${zh?' lang="zh"':''}>
    <div class="ai-check-message ai-check-message--ai">
      <small>AI</small>
      <p id="codex-question">${esc(review.question)}</p>
      ${review.resume_hint?`<p class="muted">${esc(review.resume_hint)}</p>`:''}
    </div>
    <div class="codex-reply-composer">
      <label class="field" for="codex-answer">${zh?'你的回复':'Your reply'}</label>
      <textarea id="codex-answer" name="answer" rows="3" maxlength="2000" required aria-describedby="codex-question codex-answer-hint codex-answer-error"${draft?.error?' aria-invalid="true"':''}${draft?.pending?' readonly':''}>${esc(draft?.text)}</textarea>
      <small id="codex-answer-hint">${zh?'请勿填写密码或 PIN。':'Keep passwords and verification codes out of your reply.'}</small>
      <p class="error" id="codex-answer-error" role="alert" ${draft?.error?'':'hidden'}>${esc(draft?.error)}</p>
      <button type="submit" class="primary"${draft?.pending?' disabled':''}>${draft?.pending?(zh?'发送中…':'Sending…'):(zh?'发送并继续':'Send &amp; continue')}</button>
    </div>
  </form>`;
}
function updateInboxCheck(t) {
  const conversation=app.querySelector('[data-inbox-conversation]');
  const conversationContent=renderCodexConversation(t);
  if(conversation&&conversation.dataset.content!==conversationContent){
    conversation.innerHTML=conversationContent;
    conversation.dataset.content=conversationContent;
  }
  const summary=app.querySelector('[data-inbox-check]');
  const content=inboxCheckContent(t);
  if(summary&&summary.dataset.content!==content.summary) {
    summary.innerHTML=content.summary;
    summary.dataset.content=content.summary;
  }
  const details=app.querySelector('[data-inbox-details]');
  if(details&&details.dataset.content!==content.details) {
    details.innerHTML=content.details;
    details.dataset.content=content.details;
  }
  const checks=app.querySelector('[data-inbox-local-checks]');
  const checksContent=renderLocalReviewChecks(t);
  if(checks&&checks.dataset.content!==checksContent) {
    checks.innerHTML=checksContent;
    checks.dataset.content=checksContent;
  }
  const approval=app.querySelector('[data-inbox-approval]');
  const approvalContent=renderCrossProjectApproval(t);
  if(approval&&approval.dataset.content!==approvalContent) {
    const focused=approval.contains(document.activeElement);
    approval.innerHTML=approvalContent;
    approval.dataset.content=approvalContent;
    if(focused)(approval.querySelector('h3')||document.getElementById('inbox-check-title'))?.focus();
  }
  const answers=app.querySelector('[data-inbox-answer]');
  if(!answers)return;
  const current=answers.querySelector('[data-codex-answer-form]');
  const question=codexQuestion(t);
  if(current?.dataset.questionId===question?.question_id)return;
  const hadFocus=current?.contains(document.activeElement);
  answers.innerHTML=renderCodexAnswer(t);
  if(hadFocus)(answers.querySelector('textarea')||document.getElementById('inbox-check-title'))?.focus();
}
function codexAnswerError(form,draft,message) {
  draft.error=message;
  const box=form.querySelector('#codex-answer-error');
  box.textContent=message;
  box.hidden=!message;
  if(message)form.elements.answer.setAttribute('aria-invalid','true');
  else form.elements.answer.removeAttribute('aria-invalid');
}
app.addEventListener('input',event=>{
  const form=event.target.form;
  if(!form?.hasAttribute('data-codex-answer-form')||event.target!==form.elements.answer)return;
  const key=`${form.dataset.ticketId}:${form.dataset.questionId}`;
  const draft=codexAnswerDrafts.get(key)||{};
  draft.text=event.target.value;
  codexAnswerDrafts.set(key,draft);
  if(draft.error)codexAnswerError(form,draft,'');
});
app.addEventListener('submit',async event=>{
  const form=event.target;
  if(!form.hasAttribute('data-codex-answer-form'))return;
  event.preventDefault();
  const zh=form.lang==='zh';
  const {ticketId,questionId}=form.dataset;
  const key=`${ticketId}:${questionId}`;
  const field=form.elements.answer;
  const draft=codexAnswerDrafts.get(key)||{};
  if(busy||draft.pending)return;
  draft.text=field.value;
  codexAnswerDrafts.set(key,draft);
  const answer=draft.text.trim();
  if(!answer) {
    codexAnswerError(form,draft,zh?'请先填写回复。':'Enter a reply before continuing.');
    field.focus();
    return;
  }
  const button=form.querySelector('[type="submit"]');
  codexAnswerError(form,draft,'');
  busy=draft.pending=true;
  field.readOnly=button.disabled=true;
  button.textContent=zh?'发送中…':'Sending…';
  let sent=false;
  try {
    await api(`/tickets/${ticketId}/codex-review/answer`,{method:'POST',body:{question_id:questionId,answer}});
    sent=true;
    button.textContent=zh?'继续测试中…':'Continuing…';
    notify(zh?'回复已发送。AI 会继续分析。':'Reply sent. AI analysis is continuing.');
    await refresh(false);
    codexAnswerDrafts.delete(key);
    if(route==='inbox') {
      const hadFocus=form.contains(document.activeElement);
      render();
      if(hadFocus)document.getElementById('inbox-check-title')?.focus();
    } else pendingRender=true;
  }catch(error) {
    if(sent)return;
    draft.pending=false;
    field.readOnly=button.disabled=false;
    button.textContent=zh?'发送并继续':'Send & continue';
    codexAnswerError(form,draft,error.message);
    if(form.isConnected)field.focus();
    if(error.status===409) {
      try{
        await refresh(false);
        if(state.codex_reviews?.[ticketId]?.question_id!==questionId){
          codexAnswerDrafts.delete(key);
          notify(zh?'问题已更新，请查看最新问题。':'The question changed. Check the latest update.');
          if(route==='inbox')render();
          else pendingRender=true;
        }
      }catch{}
    }
  }finally{busy=false;}
});
function inboxBrowserSummary(t,review) {
  const run=state.inbox_runs?.[t.id];
  const analysis=(state.jobs||[]).find(job=>job.ticket_id===t.id);
  const busyStatus=item=>item && ['queued','running'].includes(item.status);
  const checking=busyStatus(run) || busyStatus(analysis);
  const progress=busyStatus(run)
    ? (run.status==='queued'?'Waiting for browser testing…':'AI is checking the website…')
    : (analysis?.status==='queued'?'Waiting for AI analysis…':'AI is analyzing the report…');
  const activity=checking?`<p class="inbox-check-progress"><i aria-hidden="true"></i><strong>${progress}</strong></p>`:'';
  if(busyStatus(run))return busyStatus(review)&&review.phase==='browser'?'':activity;

  let analysisResult='';
  if(analysis&&!checking&&(!run||analysis.created_at>run.created_at)) {
    const summary=analysis.result?.summary || analysis.error || 'No analysis summary was recorded.';
    analysisResult=`<div class="inbox-check-result"><strong>${analysis.status==='failed'?'AI analysis failed':'AI analysis completed'}</strong>
      <p>${esc(summary.slice(0,380))}${summary.length>380?'…':''}</p></div>`;
    if(!run)return analysisResult+inboxHandoff(t,run,review);
  }
  if(run) {
    const steps=run.step_count||0;
    return activity+`<div class="inbox-check-result">
      <strong>${esc(browserRunLabel(run))}</strong>
      ${browserFinding(run)}
      ${renderWebsiteErrors(run)}
      ${renderSourceContext(run)}
      ${run.stale?'<small>This check used an earlier version of the ticket or settings.</small>':''}
      <small class="muted">Run #${run.id} · ${steps} ${steps===1?'step':'steps'} recorded${run.finished_at?' · '+esc(date(run.finished_at)):''}</small>
      ${analysisResult}
      ${checking?'':inboxHandoff(t,run,review)}
    </div>`;
  }
  if(checking)return activity;
  const queueNote=(t.history||[]).find(event=>event.kind==='browser_queue');
  if(review)return inboxHandoff(t,run,review);
  return `<p class="muted">${esc(queueNote?.message||'No AI check has run for this issue yet.')}</p>${inboxHandoff(t,run,review)}`;
}
function inboxHandoff(t,run,review) {
  if(review && (['queued','running','waiting_for_input','waiting_for_approval'].includes(review.status) || (review.status==='succeeded' && review.correction_prompt)))return '';
  const repair=run?.outcome==='reproduced'&&!run.stale&&t.status!=='Fixed';
  return `<div class="row between inbox-handoff"><small class="muted">${repair?'Repair prompt ready':'Investigation prompt ready'}</small>
    ${linkButton('Copy for AI','copy-ai',t.id,'primary')}</div>`;
}
function inspectedLink(run) {
  return run.link_check || run.steps?.find(step=>step?.action==='inspect_link');
}
function pageSearchFinding(run) {
  const search=run.page_search;
  if(!search?.visited?.length && !search?.reason && !search?.matched_url)return '';
  const visited=search.visited||[];
  const compared=search.matched_url && search.actual_text && search.expected_text;
  return `<div class="page-search-finding">
    ${search.matched_url?`<dl><dt>Matched page</dt><dd><code>${esc(search.matched_url)}</code></dd>
      ${compared?`<dt>Current text</dt><dd class="observed-copy">${esc(search.actual_text)}</dd>
      <dt>Requested text</dt><dd class="observed-copy">${esc(search.expected_text)}</dd>`:''}</dl>`:''}
    ${!search.matched_url && search.reason?`<p>${esc(search.reason)}</p>`:''}
    ${visited.length?`<details class="browser-http-errors"><summary>Pages checked (${visited.length})</summary>
      <ol>${visited.map(url=>`<li><code>${esc(url)}</code></li>`).join('')}</ol></details>`:''}
  </div>`;
}
function browserFinding(run) {
  const search=run.page_search;
  const searchDetails=pageSearchFinding(run);
  if(run.approval_origin)return '<p>Website access · '+esc(run.approval_origin)+'. Open the ticket to review this request.</p>'+searchDetails;
  if(search?.matched_url && search.actual_text && search.expected_text && ['reproduced','passed'].includes(run.outcome)){
    return '<strong>'+(run.outcome==='reproduced'?'The page still shows the old text.':'The page shows the requested text.')+'</strong>'+searchDetails;
  }
  const link=inspectedLink(run);
  if(link&&['reproduced','passed'].includes(run.outcome)) {
    return `<div class="link-finding">
      <strong>${esc(link.label)} · ${run.outcome==='passed'?'Link destination matches':'Wrong link destination'}</strong>
      <dl><dt>Expected URL</dt><dd><code>${esc(link.expected_url)}</code></dd>
      <dt>Actual link URL</dt><dd><code>${esc(link.actual_url)}</code></dd></dl>
      <small class="muted">Checked the link address on the page.</small>
    </div>`+searchDetails;
  }
  let message=run.error||run.summary||'The browser check ended without a summary.';
  if(['The proposed assertion was not grounded in the supplied report or business rules.',
      'The proposed result text was not explicitly supplied; more information is needed.'].includes(message)){
    message='CheckFixTest AI could not validate its proposed test against the report. It stopped before checking the reported behavior.';
  }
  if(search?.reason===message&&!search.matched_url)return searchDetails;
  return `<p${run.status==='failed'?' class="error"':''}>${run.outcome==='inconclusive'&&!browserObservedClick(run)?'<strong>Why it stopped. </strong>':''}${esc(message)}</p>`+searchDetails;
}
function renderSourceContext(run) {
  const evidence=run.source_context;
  if(!evidence?.references?.length)return '';
  const heading=evidence.summary?'Possible cause from source code':'Related source';
  return `<details class="browser-http-errors"><summary>${heading}</summary>
    ${evidence.summary?`<p>${esc(evidence.summary)}</p>`:''}
    <ul>${evidence.references.map(item=>`<li><code>${esc(item.path)}:${esc(item.line)}</code></li>`).join('')}</ul>
  </details>`;
}
function renderWebsiteErrors(run) {
  const errors=run.http_errors||[];
  const alerts=run.visible_alerts||[];
  if(!errors.length&&!alerts.length) {
    return run.outcome==='inconclusive'?'<small class="muted">No website error was recorded during this run.</small>':'';
  }
  const items=`<ul>${alerts.map(alert=>`<li>${esc(alert)}</li>`).join('')}${errors.map(error=>`<li><strong>HTTP ${esc(error.status)}</strong> · <code>${esc(error.method)} ${esc(error.url)}</code></li>`).join('')}</ul>`;
  if(inspectedLink(run)||run.page_search?.visited?.length)return `<details class="browser-http-errors"><summary>Other browser observations (${alerts.length+errors.length})</summary>${items}</details>`;
  const heading=(run.step_count??run.steps?.length)===0?'Browser observations before any recorded test step':'Observed website errors';
  return `<div class="browser-http-errors"><strong>${heading}</strong>${items}</div>`;
}
function issueActivityButton(t) {
  return `<button type="button" class="issue-activity" data-action="issue-activity" data-id="${t.id}"
    aria-label="View issue history activity" data-tooltip="View issue history and repair results" aria-haspopup="dialog">
    <svg aria-hidden="true" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <path d="M3 11a9 9 0 1 1 2.7 7M3 5v6h6M12 7v5l3 2"/></svg><span>Activity</span></button>`;
}
function fixFailureReason(job) {
  if(job.error==='A proposed edit did not match a unique, readable source location.'){
    return 'CheckFixTest AI could not safely apply the proposed change to the source file.';
  }
  return job.error||'The automatic repair ended before a fix was recorded.';
}
function retryLabel(job,stage) {
  if(!job||!['Fixing','Testing'].includes(stage))return '';
  const testing=stage==='Testing';
  const current=testing?job.verification_current:job.current;
  const status=testing?job.verification_status:job.status;
  const attempt=testing?job.verification_attempt:job.retry_attempt;
  if(!current||!Number.isInteger(attempt)||attempt<1||!['queued','running'].includes(status))return '';
  return `${testing?'Verification':'Repair'} retry ${attempt} ${status}`;
}
function previousVerification(t,build) {
  const entry=t?.history.find(event=>event.kind==='testing_started');
  return t?.history.find(event=>((event.kind==='verification'&&event.data?.source==='local_check')||
    event.kind==='verification_retry')&&(!entry||event.id>entry.id)&&event.data?.build_version===build);
}
function stageDescription(stage,ticketId) {
  const fix=state.auto_fixes?.[ticketId];
  const retry=retryLabel(fix,stage);
  if(retry){
    const reason=stage==='Fixing'?fix.retry_reason:previousVerification(ticket(ticketId),fix.build_version)?.data?.evidence;
    return `<strong>${stage}</strong> · ${retry}${reason?`<br><span class="muted">Previous attempt · ${esc(shortText(reason,280))}</span>`:''}`;
  }
  const verification=stage==='Testing'?fix:null;
  if(verification?.verification_current){
    if(verification.verification_status==='queued')return '<strong>Testing</strong> · Local verification queued.';
    if(verification.verification_status==='running')return '<strong>Testing</strong> · Verifying the repair build.';
    if(verification.verification_status==='inconclusive')return '<strong>Testing</strong> · Local verification inconclusive.';
  }
  const job=stage==='Fixing'?fix:null;
  if(job?.status==='failed'){
    const label=job.current?'Automatic fix failed':'Last automatic fix failed';
    return `<strong class="stage-fix-error">${label}</strong><span>${esc(fixFailureReason(job))}</span>`;
  }
  if(job?.current&&job.status==='queued')return '<strong>Fixing</strong> · Automatic fix queued.';
  if(job?.current&&job.status==='running')return '<strong>Fixing</strong> · Automatic fix is running.';
  if(job?.status==='succeeded'&&ticket(ticketId)?.history.find(event=>
    ['ai_fix_result','transition','reopened','status_returned'].includes(event.kind))?.kind==='ai_fix_result')
    return '<strong>Fixing</strong> · Repair ready for testing.';
  return `<strong>${stage}</strong> · ${stageDescriptions[stage]}`;
}
function updateStageDescription(progress,stage) {
  const description=progress.querySelector('.stage-description');
  const content=stageDescription(stage,Number(progress.dataset.ticketId));
  description.dataset.stage=stage;
  if(description.dataset.content!==content){
    if(description.innerHTML!==content)description.innerHTML=content;
    description.dataset.content=content;
  }
}
function stageAIActivity(ticketId,stage) {
  return state.ai_activity?.find(item=>item.ticket_id===ticketId&&item.stage===stage);
}
function stageAITooltip(activity) {
  return activity?shortText(activity.detail||activity.title||'AI is working',100):'';
}
function hasStageAIHistory(ticketId,stage) {
  if(stage==='New'&&state.codex_reviews?.[ticketId]?.has_activity)return true;
  if(stage==='Fixing')return Boolean(state.auto_fixes?.[ticketId]?.progress);
  return ['New','Testing'].includes(stage)&&state.browser_runs?.some(run=>
    run.ticket_id===ticketId&&run.has_activity&&run.mode===(stage==='Testing'?'retest':'reproduce'));
}
function stageAIControl(ticketId,stage) {
  const activity=stageAIActivity(ticketId,stage);
  const tooltipId=`stage-ai-tip-${ticketId}-${stage}`;
  return `<div class="stage-ai-control" data-running="${Boolean(activity)}" ${activity||hasStageAIHistory(ticketId,stage)?'':'hidden'}>
    <button type="button" data-action="stage-ai-details" data-id="${ticketId}" data-stage="${stage}"
      aria-label="View AI activity in ${stage}" aria-describedby="${tooltipId}" aria-haspopup="dialog">
      <span class="stage-ai-spinner" aria-hidden="true"></span><span class="stage-ai-clock test-action-history" aria-hidden="true"></span>
    </button>
    <span id="${tooltipId}" class="stage-ai-tooltip" role="tooltip">${esc(activity?stageAITooltip(activity):'View AI activity')}</span>
  </div>`;
}
function stageAIDetails(activity) {
  const history=[...(activity.history||[])];
  if(activity.detail&&history.at(-1)?.detail!==activity.detail){
    history.push({detail:activity.detail,label:activity.title,at:history.length?'':activity.started_at});
  }
  return history.map((event,index)=>{
    const current=activity.status==='running'&&index===history.length-1;
    const meta=[event.at?date(event.at):'',activity.engine?aiEngineLabel(activity.engine):''].filter(Boolean);
    return timelineItem(activity.stage,event.label||event.detail,event.label?event.detail:'',meta.join(' · '),
      {number:index+1,current});
  }).join('');
}
function setAIStageExpanded(button,expanded) {
  const content=button.nextElementSibling;
  if(!expanded&&content.contains(document.activeElement))button.focus({preventScroll:true});
  button.setAttribute('aria-expanded',String(expanded));
  content.inert=!expanded;
}
function updateStageAIDialog(details) {
  const ticketId=Number(details.dataset.ticketId);
  const historyLoaded=state.activityHistoryTicketId===ticketId;
  const saved=new Map((historyLoaded?state.ai_activity_history||[]:[]).map(activity=>[activity.stage,activity]));
  const running=state.ai_activity?.filter(activity=>activity.ticket_id===ticketId)||[];
  const current=running.find(activity=>activity.stage===ticket(ticketId)?.status)||running.at(-1);
  if(current)saved.set(current.stage,{...current,status:'running'});
  const body=modal.querySelector('#modal-body');
  const atEnd=body.scrollHeight-body.clientHeight-body.scrollTop<24;
  const changedStage=details.dataset.currentStage!==(current?.stage||'');
  let changed=false;
  for(const group of details.querySelectorAll('.ai-activity-stage')){
    const stage=group.dataset.activityStage;
    const activity=saved.get(stage);
    if(group.hidden&&!activity)continue;
    const button=group.querySelector('button');
    const previous=group.dataset.activityStatus;
    const next=activity?.status||(previous==='running'?'stopped':previous);
    const label={running:'Running',succeeded:'Completed',failed:'Failed',waiting_for_input:'Waiting for input',
      waiting_for_approval:'Waiting for approval',stopped:'Stopped'}[next]||'Paused';
    group.hidden=false;
    if(next!==previous){
      group.dataset.activityStatus=next;
      group.querySelector('.ai-activity-state').textContent=label;
      if(next==='running'||previous==='running')setAIStageExpanded(button,next==='running');
      changed=true;
    }
    const timeline=group.querySelector('.inbox-timeline');
    if(activity){
      const content=stageAIDetails(activity);
      if(timeline.dataset.content!==content){
        timeline.innerHTML=content;
        timeline.dataset.content=content;
        changed=true;
      }
    }else if(previous==='running')timeline.querySelector('[aria-current]')?.removeAttribute('aria-current');
    const failure=group.querySelector('.ai-activity-failure');
    const job=stage==='Fixing'&&state.auto_fixes?.[ticketId];
    const reason=next==='failed'&&job?.status==='failed'?fixFailureReason(job):'';
    if(failure.textContent!==reason)failure.textContent=reason;
    failure.hidden=!reason;
  }
  const status=details.querySelector('[role="status"]');
  const notice=current?`Stage ${stages.indexOf(current.stage)+1} · ${current.stage} is running`:
    [...details.querySelectorAll('.ai-activity-stage')].some(group=>!group.hidden)?'':
    historyLoaded?'No recorded AI activity for this ticket.':'Loading AI activity…';
  if(status.textContent!==notice)status.textContent=notice;
  details.dataset.currentStage=current?.stage||'';
  if(atEnd&&changed){
    if(changedStage)body.scrollTop=0;
    else if(current)body.scrollTop=body.scrollHeight;
  }
}
function updateStageAI() {
  const progress=app.querySelector('.issue-progress');
  if(progress)updateStageDescription(progress,progress.querySelector('.stage-description').dataset.stage);
  for(const control of progress?.querySelectorAll('.stage-ai-control')||[]){
    const row=control.closest('li');
    const activity=stageAIActivity(Number(progress.dataset.ticketId),row.dataset.stage);
    const tip=control.querySelector('[role=tooltip]');
    const text=activity?stageAITooltip(activity):'View AI activity';
    if(tip.textContent!==text)tip.textContent=text;
    const hadFocus=control.contains(document.activeElement);
    control.dataset.running=String(Boolean(activity));
    control.hidden=!activity&&!hasStageAIHistory(Number(progress.dataset.ticketId),row.dataset.stage);
    if(control.hidden&&hadFocus)row.querySelector('.stage-step').focus();
  }
  const details=modal.open&&modal.querySelector('[data-stage-ai-details]');
  if(details){
    updateStageAIDialog(details);
  }
}
function issueProgress(status,ticketId) {
  const current=stages.indexOf(status);
  return `<div class="issue-progress" data-ticket-id="${ticketId}">
    <ol class="stage-track" aria-label="Issue stages">${stages.map((stage,i)=>`
      <li data-stage="${stage}"><button type="button" data-action="stage-info" data-stage="${stage}"
        class="stage-step ${i<=current?'reached':''}" aria-pressed="${i===current}"
        ${i===current?'aria-current="step"':''} aria-controls="stage-description">
        <span class="stage-number ${stage.toLowerCase()}">${i+1}</span><span>${stage}</span>
      </button>${stageAIControl(ticketId,stage)}</li>`).join('')}</ol>
    <p class="stage-description" id="stage-description" data-stage="${esc(status)}" aria-live="polite">${stageDescription(status,ticketId)}</p>
  </div>`;
}
function historyDisclosure(label,body) {
  return `<details class="history-disclosure"><summary>${label}</summary>${body}</details>`;
}
function historyNote(value,showPreview=true,detailLabel='View evidence') {
  const text=value?.trim();
  if(!text)return '';
  const firstLine=text.split(/\r?\n/,1)[0];
  const preview=shortText(firstLine,110);
  if(showPreview&&preview===text)return `<p>${esc(text)}</p>`;
  const remainder=showPreview&&preview===firstLine?text.slice(firstLine.length).trim():text;
  return (showPreview?`<p>${esc(preview)}</p>`:'')+
    historyDisclosure(detailLabel,`<p>${esc(remainder)}</p>`);
}
function timelineItem(stage,label,description,metadata,{number,current=false,failed=false}={}) {
  return `<li class="inbox-event"${current?' aria-current="step"':''}>
    <span class="stage-number ${stage.toLowerCase()}" ${number?'aria-hidden="true"':`aria-label="${esc(stage)}"`}>${number??stages.indexOf(stage)+1}</span>
    <h3${failed?' class="stage-fix-error"':''}>${esc(label)}${current?'<span class="stage-ai-spinner" aria-hidden="true"></span>':''}</h3>
    ${failed?`<p>${esc(description)}</p>`:historyNote(description)}${metadata?`<small>${esc(metadata)}</small>`:''}</li>`;
}
function renderIssueTimeline(t) {
  const items=[timelineItem('New','Reported','',date(t.created_at))];
  const failures=(state.auto_fixes?.[t.id]?.failures||[]).map(job=>({kind:'auto_fix_failed',at:job.finished_at,job}));
  const events=[...t.history].reverse().concat(failures).sort((a,b)=>Date.parse(a.at)-Date.parse(b.at));
  for(const event of events){
    const {evidence,outcome,build_version:build,to_status:destination}=event.data||{};
    let metadata=date(event.at);
    switch(event.kind){
      case 'confirmation':
        items.push(timelineItem('Confirmed','Confirmed',evidence||event.message,metadata+' · '+evidenceSource(event)));
        break;
      case 'reproduction':
        items.push(timelineItem('Fixing','Browser reproduction saved',evidence||event.message,metadata+' · '+evidenceSource(event)));
        break;
      case 'verification':
        metadata+=' · '+evidenceSource(event);
        if(build)metadata+=' · Build '+build;
        if(event.data?.repair_result_id)metadata+=' · AI fix submission';
        items.push(timelineItem(outcome==='Passed'?'Fixed':event.data?.stage==='Testing'?'Testing':'Fixing',
          outcome==='Passed'?'Test passed':outcome==='Failed'?'Test failed':outcome==='Inconclusive'?'Test inconclusive':'Test recorded',
          evidence||event.message,metadata));
        break;
      case 'testing_started':
        items.push(timelineItem('Testing','Moved to Testing','',metadata+' · '+event.actor));
        break;
      case 'auto_fix_retry':
      case 'verification_retry':
        items.push(timelineItem(event.kind==='verification_retry'?'Testing':'Fixing',event.message,evidence,metadata));
        break;
      case 'ai_fix_result':
        if(build)metadata+=' · Build '+build;
        items.push(timelineItem('Fixing','AI fix submitted',event.data?.summary,metadata+' · '+event.actor));
        break;
      case 'auto_fix_failed':{
        const job=event.job;
        const detail=[fixFailureReason(job),job.progress?`Last step · ${job.progress}`:''].filter(Boolean).join('\n');
        items.push(timelineItem('Fixing','Automatic fix failed',detail,
          job.engine?`${metadata} · ${aiEngineLabel(job.engine)}`:metadata,{failed:true}));
        break;
      }
      case 'reopened':
        items.push(timelineItem('Fixing','Reopened',event.message,metadata+' · '+event.actor));
        break;
      case 'transition':
        items.push(timelineItem('Fixing',event.message,'',metadata+' · '+event.actor));
        break;
      case 'status_returned':
        if(stages.includes(destination))items.push(timelineItem(destination,event.message,'',metadata+' · '+event.actor));
        break;
    }
  }
  return items.join('');
}
function bindFilters(update=render) {
  const search=document.querySelector('#search');
  if(search)search.oninput=()=>{filters.text=search.value;update();if(!search.isConnected)document.querySelector('#search')?.focus();};
  const status=document.querySelector('#status-filter');if(status)status.onchange=()=>{filters.status=status.value;update();};
  const owner=document.querySelector('#owner-filter');if(owner)owner.onchange=()=>{filters.owner=owner.value;update();};
}
function bindInbox() {
  bindFilters(updateInboxList);
  app.querySelector('#inbox-approval-filter').onclick=()=>{
    filters.approvalsOnly=!filters.approvalsOnly;
    updateInboxList();
  };
  updateInboxList();
}
function renderBoard() {
  const items=state.tickets.filter(t=>(filters.status==='All'||t.status===filters.status)&&(filters.owner==='All'||(t.owner_name||'Unassigned')===filters.owner)&&[qaId(t.id),t.title].join(' ').toLowerCase().includes(filters.text.toLowerCase()));
  return '<div class="row between"><h1>Board</h1>'+filterTools(true)+'</div><div class="board">'+stages.map(status=>{
    const column=items.filter(t=>t.status===status);
    return '<section class="column" data-status="'+status+'" aria-label="'+status+' column"><div class="row between">'+badge(status)+'<b>'+column.length+'</b></div>'+column.map(t=>
      '<article class="ticket '+(t.id===selectedTicket?'target':'')+'" draggable="true" data-ticket="'+t.id+'"><div class="row between"><small>⠿ '+qaId(t.id)+'</small><span class="avatar" title="'+esc(t.owner_name||'Unassigned')+'">'+esc((t.owner_name||'?').split(' ').map(s=>s[0]).join('').slice(0,2))+'</span></div>'+
      '<h3>'+linkButton(esc(t.title),'ticket',t.id,'card-title')+'</h3><div class="row between"><small>'+t.feedback_count+' feedback</small>'+
      (status==='Fixing'?'<small class="muted">In progress</small>':linkButton('Evidence','ticket',t.id,'link'))+'</div>'+
      '<div class="tools">'+statusButton(t)+'</div></article>').join('')+
      (!column.length?'<p class="drop-hint">'+(status==='Fixed'?'Passed tickets appear here':'Drop a ticket here')+'</p>':'')+'</section>';
  }).join('')+'</div>';
}
function statusButton(t) {
  if(t.status==='New')return linkButton('Confirm issue','confirm',t.id);
  if(t.status==='Confirmed')return linkButton('Start fixing','fix',t.id);
  if(t.status==='Fixing'&&autoFixInProgress(t))return '<button type="button" disabled>Move to Testing</button>';
  if(t.status==='Fixing')return linkButton('Move to Testing','move-to-testing',t.id);
  if(t.status==='Testing')return linkButton('Back to Fixing','fix',t.id,'link return-to-fixing');
  return linkButton('Reopen','reopen',t.id);
}
function autoFixInProgress(t) {
  const enabled=state.browser_config?.auto_fix_enabled??state.codex_settings?.auto_fix_enabled;
  return enabled&&['queued','running'].includes(state.auto_fixes?.[t.id]?.status);
}
function bindBoard() {
  bindFilters();
  for(const card of document.querySelectorAll('[data-ticket]')) {
    card.ondragstart=e=>{e.dataTransfer.setData('text/plain',card.dataset.ticket);e.dataTransfer.effectAllowed='move';card.classList.add('dragging');};
    card.ondragend=()=>{card.classList.remove('dragging');document.querySelectorAll('.over').forEach(el=>el.classList.remove('over'));};
  }
  for(const column of document.querySelectorAll('[data-status]')) {
    column.ondragover=e=>{e.preventDefault();column.classList.add('over');};
    column.ondragleave=e=>{if(!column.contains(e.relatedTarget))column.classList.remove('over');};
    column.ondrop=e=>{e.preventDefault();column.classList.remove('over');const id=Number(e.dataTransfer.getData('text/plain'));moveTicket(id,column.dataset.status).catch(()=>{});};
  }
}
async function moveTicket(id,status) {
  const t=ticket(id);if(!t||status===t.status)return;
  selectedTicket=t.id;
  if(status==='Confirmed'&&t.status==='New'){confirmDialog(t);return;}
  if(status==='Fixing'&&t.status==='Testing'){
    formDialog('Back to Fixing?',`<p>Move ${qaId(t.id)} from Testing back to Fixing?</p>`,async()=>{
      await mutate('/tickets/'+t.id+'/transition',{status,version:t.version},qaId(t.id)+' · '+status);
    },'Back to Fixing',true);
    return;
  }
  if((status==='Testing'&&t.status==='Fixing') ||
     (status==='Fixing'&&['Confirmed','Fixed'].includes(t.status)) ||
     (t.status==='Confirmed'&&status==='New') ||
     (t.status==='Fixing'&&['Confirmed','New'].includes(status))) {
    if(status==='Testing'&&autoFixInProgress(t)){notify('The automatic fix is still in progress.');return;}
    if(status==='Testing')viewedTestResult=null;
    await mutate('/tickets/'+t.id+'/transition',{status,version:t.version},qaId(t.id)+' · '+status);return;
  }
  notify(status==='Fixed'?'Move the issue to Testing and verify the fix.':'Use the next workflow step or reopen a fixed ticket.');
}
function toolToggle(id, expanded, label) {
  return `<button type="button" data-action="toggle-tool" aria-controls="${id}"
    aria-label="${expanded?'Hide':'Show'} details for ${label}" data-panel-label="${label}"
    aria-expanded="${expanded}">${expanded?'Hide details':'Show details'}</button>`;
}
function setToolExpanded(button, expanded) {
  const content=document.getElementById(button?.getAttribute('aria-controls'));
  if(!content)return;
  content.hidden=!expanded;
  button.setAttribute('aria-expanded', String(expanded));
  button.setAttribute('aria-label', (expanded?'Hide':'Show')+' details for '+button.dataset.panelLabel);
  button.textContent=expanded?'Hide details':'Show details';
}
function aiPanel(t) {
  const job=(state.jobs||[]).find(job=>job.ticket_id===t.id);
  const id='ai-analysis-'+t.id;
  const active=['queued','running'].includes(job?.status);
  const jobStatus={succeeded:'Review ready',failed:'Review failed',queued:'Review queued',running:'Review in progress…'};
  const status=jobStatus[job?.status]||'Unknown status';
  const tone=jobStatus[job?.status]?job.status:'unknown';
  let result=job?.result;
  if(typeof result==='string'){
    try{result=JSON.parse(result);}catch{result={summary:result};}
  }
  const hasDetails=Boolean(result||job?.error);
  const expanded=hasDetails&&!(document.getElementById(id)?.hidden??false);
  const rows=[
    ['Summary', result?.summary?`<p>${esc(result.summary)}</p>`:''],
    ['Missing information', result?.missing_info?.length?`<ul>${result.missing_info.map(item=>`<li>${esc(item)}</li>`).join('')}</ul>`:''],
    ['Suggested reproduction steps', result?.reproduction_steps?.length?`<ol>${result.reproduction_steps.map(item=>`<li>${esc(item)}</li>`).join('')}</ol>`:''],
    ['Possible related tickets', result?.duplicate_candidates?.length?`<div class="tools">${result.duplicate_candidates.map(id=>linkButton(qaId(id),'ticket',id,'link')).join('')}</div>`:'']
  ];
  return `<section class="panel detail-tool" aria-labelledby="analysis-heading">
    <div class="row between detail-tool-header">
      <div class="row">
        <h2 id="analysis-heading">AI feedback review</h2>
        ${job?`<span class="analysis-status row" ${active?'role="status"':''}>
          <span class="status-dot ${tone}" aria-hidden="true"></span>
          <small>${status}</small>
        </span>`:''}
      </div>
      <div class="tools">
        ${state.ai_configured&&!active?`<button type="button" data-action="analyze" data-id="${t.id}" aria-describedby="ai-review-purpose">Review with AI</button>`:''}
        ${hasDetails?toolToggle(id, expanded, 'AI feedback review'):''}
      </div>
    </div>
    <p class="muted" id="ai-review-purpose">Summarizes the report, identifies missing details and suggests steps to check.</p>
    ${!state.ai_configured?'<p class="muted">'+analysisSetupHint()+'</p>':''}
    ${hasDetails?`<div class="detail-tool-body" id="${id}" ${expanded?'':'hidden'}>
      ${job?.error?`<p class="error">${esc(job.error)}</p>`:''}
      ${job?.stale&&result?'<p class="warning">This analysis used an earlier ticket or project version.</p>':''}
      ${rows.filter(([,item])=>item).map(([label,item])=>`<div class="analysis-row"><h3>${label}</h3>${item}</div>`).join('')}
      ${result?'<small>Suggestions require verification.</small>':''}
    </div>`:''}
  </section>`;
}
function evidenceSource(event) {
  const source=event?.data?.source;
  if(source==='codex_source')return 'AI source review';
  if(source==='local_check')return 'AI local runtime check';
  return source==='browser'||source==='automated'?'Automated browser run':'Team verification';
}
function browserStepLabels(step) {
  if(typeof step==='string')return [step];
  if(step?.description||step?.summary)return [step.description||step.summary];
  const action=step?.action||step?.type;
  const label=typeof step?.name==='string'?step.name:typeof step?.selector?.name==='string'?step.selector.name:typeof step?.label==='string'?step.label:typeof step?.target==='string'?step.target:'';
  if(action==='precondition')return ['Check starting condition'+(step.expected?': '+step.expected:'')+(step.passed===false?' · not satisfied':'')];
  if(action==='inspect_link')return ['Read the link destination'+(label?' for '+label:'')];
  if(action==='inspect_content')return ['Compare the text on the page with the requested text'];
  if(action==='check_result'&&step.goal)return [step.goal+' · '+(step.completed?'Verified':'Unverified')];
  if(action==='click')return ['Click'+(label?' '+label:' the selected control')];
  if(action==='fill'||action==='type')return ['Fill'+(label?' '+label:' the selected field')];
  if(action==='select')return ['Select an option'+(label?' in '+label:'')];
  if(action==='navigate'||action==='goto')return ['Open the test page'];
  if(action==='reload')return ['Reload the page'];
  if(action==='login')return ['Sign in with the saved test account'];
  if(action==='observe'||action==='inspect')return ['Inspect the current page'];
  if(action==='press')return ['Use the selected keyboard action'];
  if(action==='assert'&&step.expected&&typeof step.expected==='object')return [
    'Expected '+(typeof step.expected.value==='string'?step.expected.value:'result')+': '+(step.expected_observed===true?'observed':'not observed'),
    ...(step.bug&&typeof step.bug==='object'?['Reported issue '+(step.bug.kind==='text_absent'?'missing message "':'')+(typeof step.bug.value==='string'?step.bug.value:'result')+(step.bug.kind==='text_absent'?'"':'')+': '+(step.bug_observed===true?'observed':'not observed')]:[])
  ];
  if(action==='assert'&&step.expected_text)return [
    'Expected '+step.expected_text+': '+(step.expected_visible===true?'observed':'not observed'),
    ...(step.bug_text?[step.bug_text+': '+(step.bug_visible===true?'observed':'not observed')]:[])
  ];
  return ['Browser check'];
}
const goalTestingUnavailable='Restart the CheckFixTest AI server to enable end-to-end testing.';
const aiAutoCheckRequired='Enable “Auto-check in Testing” under Project setup → AI connection.';
function showAiAutoCheckNotice() {
  notify(`Enable stage ${stages.indexOf('Testing')+1} Auto-check under Project setup → AI connection.`,
    {duration:2000,centered:true});
}
function testActionIcon(action,label,id,icon,tooltip,primary=false) {
  return `<button type="button" class="test-action-icon test-action-${icon}${primary?' primary':''}" data-action="${action}"
    data-id="${id}" aria-label="${label}" data-tooltip="${tooltip}"></button>`;
}
function browserRunPanel(t) {
  const config=state.browser_config||{};
  const runs=(state.browser_runs||[]).filter(r=>r.ticket_id===t.id).sort((a,b)=>b.id-a.id);
  const active=runs.find(r=>['queued','running'].includes(r.status));
  const settings=state.browser_settings||{};
  const loginReady=settings.auth_mode!=='form'||settings.has_credentials;
  const ambiguous=config.target_source==='folder_ambiguous';
  const targetReady=Boolean(config.target_url || (ambiguous&&reports(t).some(report=>report.page_url)));
  const ready=config.enabled&&config.runtime_ready&&loginReady&&targetReady;
  const isNew=t.status==='New';
  const isTesting=t.status==='Testing';
  const canReproduce=ready&&config.ai_configured&&!active&&isNew;
  const enteredTesting=t.history.find(event=>event.kind==='testing_started');
  const testingRun=runs.find(item=>item.mode==='retest'&&(!enteredTesting||item.created_at>=enteredTesting.at));
  const verification=t.history.find(event=>event.kind==='verification'&&(!enteredTesting||event.id>enteredTesting.id));
  const localTest=state.auto_fixes?.[t.id];
  const localStatus=isTesting&&localTest?.verification_current?localTest.verification_status:'';
  const localActive=['queued','running'].includes(localStatus);
  const retry=isTesting?retryLabel(localTest,'Testing'):'';
  const queueNote=t.history.find(event=>event.kind==='browser_queue'&&enteredTesting&&event.id>enteredTesting.id);
  const setupNeeded=!active&&!localActive&&isTesting&&(testingRun?.setup_required||
    /test website url|test account|saved test credentials/i.test(testingRun?.error||(!testingRun&&(queueNote?.data?.reason||queueNote?.message))||''));
  const selected=viewedTestResult?.ticketId===t.id?viewedTestResult:null;
  const previousRun=selected?.run;
  const selectedVerification=selected?.verification||(!selected&&!localActive&&verification?.data?.source==='local_check'&&
    (!testingRun||Date.parse(verification.at)>=Date.parse(testingRun.created_at))?verification:null);
  const run=selectedVerification?null:runs.find(item=>item.id===previousRun?.id)||previousRun||(isTesting?testingRun:isNew?runs[0]:null);
  const canAnswerRun=run&&run.id===runs[0]?.id&&!active&&run.ticket_version===t.version&&
    run.environment_version===settings.version&&run.project_version===state.project.version;
  let hint='';
  if(active?.phase==='preparing')hint='Preparing the test environment…';
  else if(active)hint=active.mode==='retest'?(active.status==='queued'?'Test queued…':'Testing the current build…'):
    (active.status==='queued'?'Reproduction queued…':'Reproducing the reported issue…');
  else if(localActive)hint=localStatus==='queued'?(retry||'Local verification queued…'):
    localTest.verification_progress||retry||'Verifying the repair build…';
  else if(localStatus==='inconclusive'&&!selectedVerification&&localTest.verification_progress)hint=localTest.verification_progress;
  else if(isTesting&&!testingRun&&!verification)hint=queueNote?.message||'Run the test to verify the requested outcome.';
  else if(isNew) {
    if(!config.enabled)hint='Browser testing is unavailable for this project.';
    else if(!targetReady)hint=ambiguous?'Multiple test websites are running. Leave only the website for this issue running.':
      'CheckFixTest AI could not find a running test website for this project.';
    else if(!config.runtime_ready)hint='Ask your administrator to set up the browser runtime.';
    else if(!loginReady)hint='Complete the test account to open the test website.';
    else if(!config.ai_configured)hint=analysisSetupHint();
  }
  const needsPage=isTesting&&!active&&!localActive&&!testingRun?.stale&&testingRun?.test_page_required;
  if(needsPage)hint='CheckFixTest AI could not find the test page in the project.';
  else if(setupNeeded)hint=testingRun?.error||testingRun?.summary||hint;
  const repairBuild=state.auto_fixes?.[t.id]?.build_version;
  if(isTesting&&!active&&!localActive&&repairBuild&&testingRun?.build_version===repairBuild&&
     (testingRun.status==='failed'||['inconclusive','reproduced'].includes(testingRun.outcome))) {
    const reason=testingRun.error||testingRun.summary;
    if(reason)hint=shortText(reason,200);
  }
  if(hint.startsWith('The browser reached a sign-in page.'))hint='A test account is needed to sign in.';
  const canProvidePage=needsPage&&state.user.role==='admin';
  return `<section class="panel detail-tool browser-run-panel" aria-labelledby="browser-testing-heading">
    <div class="row between detail-tool-header">
      <h2 id="browser-testing-heading">${t.status==='Fixed'?'Test results':localActive||selectedVerification?.data?.source==='local_check'?'Testing':'Browser testing'}</h2>
      <div class="tools test-actions" role="group" aria-label="Test actions">
        ${canReproduce?testActionIcon('run-reproduction','Run reproduction',t.id,'run','Run browser reproduction',true):''}
        ${isTesting&&!active&&!localActive?linkButton('AI Test','run-end-to-end',t.id,config.ai_auto_check===false?'ai-test-off':'primary'):''}
        ${testActionIcon('run-history','Run history',t.id,'history','View previous test runs')}
        ${isTesting&&!active&&!localActive?testActionIcon('retest','Record result',t.id,'record','Record a test result manually'):''}
      </div>
    </div>
    ${hint?`<p class="${active||localActive?'run-live':'muted'}" ${active||localActive?'role="status"':''}>${esc(hint)}</p>`:''}
    ${canProvidePage?`<form class="stack test-page-form" data-test-page-form data-ticket-id="${t.id}">
      <label class="field">Test page URL<input type="url" name="test_page_url" placeholder="http://localhost:5173/page" maxlength="2000" required></label>
      <div><button type="submit" class="primary">Send &amp; rerun</button></div>
      <p class="error" role="alert" hidden></p>
    </form>`:''}
    ${run?.approval_origin&&(!localActive||selected)?renderWebsiteApproval(run,canAnswerRun):''}
    ${selected||selectedVerification?`<div class="detail-tool-body">${selectedVerification?renderVerificationResult(selectedVerification,t.id):renderBrowserResult(run)}</div>`:''}
  </section>`;
}
function renderVerificationResult(event,ticketId) {
  const {outcome,evidence,build_version:build,local_checks:checks}=event.data;
  return `<article class="browser-result" aria-labelledby="browser-result-title">
    <div class="row between browser-result-header">
      <h3 id="browser-result-title">${esc(outcome)}</h3>
      <small>${esc(date(event.at))}${build?' · Build '+esc(build):''}</small>
    </div>
    <p class="verification-evidence">${esc(evidence||event.message)}</p>
    ${checks?.length?renderLocalChecks(ticketId,checks):''}
    <small>Source · ${esc(evidenceSource(event))}</small>
  </article>`;
}
function browserObservedClick(run) {
  return run.observation_complete || run.steps?.at(-1)?.observation_complete;
}
function browserRunLabel(run) {
  const name=run.mode==='retest'?'Test':'Reproduction';
  if(run.status!=='succeeded')return name+' · '+run.status;
  if(run.outcome==='inconclusive' && browserObservedClick(run))return 'Browser observation recorded';
  if(run.approval_origin) {
    return name+' · '+(run.approval_decision==='deny'?'Website denied':run.approval_decision?'Website approved':'Website approval required');
  }
  const outcomes={
    reproduced:run.mode==='retest'?'Bug still present':'Issue reproduced',
    passed:run.mode==='retest'?'Passed':'Expected behavior observed',
    inconclusive:'Inconclusive'
  };
  return name+' · '+(outcomes[run.outcome]||run.status);
}
function renderWebsiteApproval(run,isCurrent) {
  const resolved={
    always:'Website approved for this project.',
    once:'Approved for this test only.',
    deny:'Access denied.'
  };
  const canDecide=isCurrent&&!run.stale&&state.user.role==='admin'&&!run.approval_decision;
  const note=resolved[run.approval_decision]||
    (isCurrent?'A project administrator can approve this website to retry the test.':'This request belongs to an earlier run.');
  const button=(label,value,style='')=>`<button type="button" class="${style}" data-action="website-approval" data-id="${run.id}" data-decision="${value}">${label}</button>`;
  return `<section class="website-approval" aria-label="Browser website access">
    <div><strong>${run.approval_decision?note:'Website approval required'}</strong> <code>${esc(run.approval_origin)}</code></div>
    ${canDecide?`<p>Allow this website to restart the test.</p>
      <div class="tools">
        ${button('Always allow this website','always','primary')}
        ${button('Allow once','once')}
        ${button('Don’t allow','deny')}
      </div>`:run.approval_decision?'':`<p>${note}</p>`}
  </section>`;
}
function renderBrowserResult(run) {
  const screenshots=(run.screenshots||[]).filter(shot=>typeof shot.url==='string'&&shot.url.startsWith('/api/'));
  const steps=(run.steps||[]).flatMap(browserStepLabels);
  return `<article class="browser-result" aria-labelledby="browser-result-title">
    <div class="row between browser-result-header">
      <h3 id="browser-result-title">${esc(browserRunLabel(run))}</h3>
      <small>Run #${run.id} · ${esc(date(run.created_at))}${run.build_version?' · Build '+esc(run.build_version):''}</small>
    </div>
    ${run.approval_origin?pageSearchFinding(run):(run.summary||run.error||run.page_search?browserFinding(run):'')}
    ${renderWebsiteErrors(run)}
    ${renderSourceContext(run)}
    ${run.stale?'<p class="warning">This run used an earlier ticket or project revision. It did not update the workflow.</p>':run.applied?'<p class="run-applied">Evidence applied to this ticket.</p>':''}
    <div class="browser-result-grid">
      ${steps.length?`<div><h4>Test steps</h4><ol class="run-steps">${steps.map(step=>`<li>${esc(step)}</li>`).join('')}</ol></div>`:''}
      ${screenshots.length?`<div><h4>Screenshots</h4><div class="run-shots">${screenshots.map(shot=>`<a href="${esc(shot.url)}" target="_blank" rel="noopener"><img loading="lazy" src="${esc(shot.url)}" alt="Browser evidence: ${esc(shot.name)}"><span>${esc(shot.name)}</span></a>`).join('')}</div></div>`:''}
    </div>
    <small>Source · Automated browser execution</small>
  </article>`;
}
async function openBrowserHistory(t) {
  dialog('Run history · '+qaId(t.id),'<div id="run-history-list" aria-busy="true"><p>Loading test history…</p></div>');
  const list=modal.querySelector('#run-history-list');
  try{
    const runs=await api('/tickets/'+t.id+'/browser-runs');
    if(!list.isConnected||!modal.open)return;
    const currentId=viewedTestResult?.ticketId===t.id?viewedTestResult.id:null;
    const verifications=t.history.filter(event=>event.kind==='verification'&&['manual','local_check'].includes(event.data?.source));
    const verificationEntries=verifications.map(event=>({id:'verification-'+event.id,at:event.at,
      label:event.data.outcome,build:event.data.build_version,verification:event}));
    const results={passed:'Passed',reproduced:'Bug still present',inconclusive:'Inconclusive'};
    const runStates={failed:'Failed',queued:'Queued',running:'Running'};
    const runEntries=runs.map(run=>({id:'run-'+run.id,runId:run.id,at:run.created_at,build:run.build_version,
      label:(run.status==='succeeded'?results[run.outcome]:runStates[run.status])||'Inconclusive'}));
    const entries=[...verificationEntries,...runEntries].sort((a,b)=>Date.parse(b.at)-Date.parse(a.at));
    list.innerHTML=entries.length?`<ul role="list">${entries.map(entry=>`<li>
      <button type="button" data-history-id="${esc(entry.id)}" data-outcome="${esc(entry.label)}" ${entry.id===currentId?'aria-current="true"':''}>
        <strong>${esc(entry.label)}</strong>
        <small>${entry.runId?'Run #'+entry.runId+' · ':''}${esc(date(entry.at))}${entry.build?' · Build '+esc(entry.build):''}</small>
      </button></li>`).join('')}</ul><p class="error" role="alert" hidden></p>`:'<p>No test history yet.</p>';
    list.querySelector('button')?.focus();
    list.onclick=async event=>{
      const entry=entries.find(item=>item.id===event.target.closest('[data-history-id]')?.dataset.historyId);
      if(!entry||list.getAttribute('aria-busy')==='true')return;
      const errorBox=list.querySelector('[role=alert]');
      errorBox.hidden=true;
      list.setAttribute('aria-busy','true');
      try{
        const run=entry.runId?await api('/browser-runs/'+entry.runId):null;
        if(!list.isConnected||!modal.open||route!=='detail'||selectedTicket!==t.id)return;
        if(run&&run.ticket_id!==t.id)throw new Error('This run belongs to another ticket.');
        viewedTestResult={id:entry.id,ticketId:t.id,run,verification:entry.verification};
        const panel=app.querySelector('.browser-run-panel');
        if(panel)panel.outerHTML=browserRunPanel(ticket(t.id));
        modal.close();
      }catch(error){
        errorBox.textContent=error.message;
        errorBox.hidden=false;
      }finally{list.removeAttribute('aria-busy');}
    };
  }catch(error){
    list.innerHTML='<p class="error" role="alert">'+esc(error.message)+'</p>';
  }finally{list.removeAttribute('aria-busy');}
}
app.addEventListener('submit',async event=>{
  const form=event.target;
  if(!form.hasAttribute('data-test-page-form'))return;
  event.preventDefault();
  const t=ticket(form.dataset.ticketId);
  if(busy||t?.status!=='Testing')return;
  if(state.browser_config?.ai_auto_check===false){showAiAutoCheckNotice();return;}
  const submit=form.querySelector('button');
  const errorBox=form.querySelector('[role=alert]');
  busy=submit.disabled=true;
  errorBox.hidden=true;
  try {
    if(!state.browser_config?.goal_testing)throw new Error(goalTestingUnavailable);
    await api('/tickets/'+t.id+'/browser-runs',{method:'POST',body:{version:t.version,mode:'retest',goal_test:true,
      test_page_url:form.elements.test_page_url.value.trim()}});
    viewedTestResult=null;
    await refresh();
    notify('End-to-end test queued');
  }catch(error){
    if(error.status===409)await refresh(false);
    if(error.message===aiAutoCheckRequired){showAiAutoCheckNotice();return;}
    errorBox.textContent=error.message;
    errorBox.hidden=false;
  }finally{busy=submit.disabled=false;}
});
function captureSetupDrafts(excludeId='') {
  if(route!=='setup')return [];
  return ['project-form','ai-settings-form','codex-settings-form'].filter(id=>id!==excludeId).map(id=>{
    const form=document.getElementById(id);if(!form)return null;
    return {id,version:form.dataset.version,fields:[...form.elements].filter(el=>el.name && (!el.hasAttribute('data-ai-key') || el.hasAttribute('data-key-edited'))).map(el=>({name:el.name,value:el.value,checked:el.checked,type:el.type})),details:[...form.querySelectorAll('details')].map(el=>el.open)};
  }).filter(Boolean);
}
function restoreSetupDrafts(drafts) {
  for(const draft of drafts||[]) {
    const form=document.getElementById(draft.id);if(!form)continue;
    if(draft.version)form.dataset.version=draft.version;
    for(const item of draft.fields){
      const el=form.elements.namedItem(item.name);
      if(!el)continue;
      if(item.type==='radio'){if(item.checked)el.value=item.value;continue;}
      if(el.hasAttribute('data-ai-key'))el.dataset.keyEdited='true';
      if(item.type==='checkbox')el.checked=item.checked;else el.value=item.value;
    }
    [...form.querySelectorAll('details')].forEach((el,i)=>{el.open=!!draft.details[i];});
  }
  const aiForm=document.getElementById('ai-settings-form');
  if(aiForm)syncSetupAI(aiForm);
}
function latestFixResult(t) {
  if(!['Fixing','Testing','Fixed'].includes(t.status))return null;
  const last=(t.history||[]).find(event=>['ai_fix_result','reopened','transition','status_returned'].includes(event.kind));
  return last?.kind==='ai_fix_result'?last:null;
}
function fixResultFields(event) {
  const data=event.data || {};
  let pr;
  try {pr=new URL(data.pr_url);} catch {}
  const prLink=pr?.protocol==='https:'&&!pr.username&&!pr.password
    ?`<a href="${esc(pr.href)}" target="_blank" rel="noopener">Open pull request</a>`:'';
  return `<div class="inbox-field"><h3>Fix summary</h3><p>${esc(data.summary)}</p></div>
    <div class="inbox-field"><h3>Developer tests</h3><p>${esc(data.tests)}</p></div>
    <div class="row"><strong>Reported build</strong><span>${esc(data.build_version)}</span>${prLink}</div>`;
}
function renderFixResult(t) {
  const job=state.auto_fixes?.[t.id];
  const retry=retryLabel(job,t.status);
  const report=t.status==='Fixing'&&retry?null:latestFixResult(t);
  if(!report&&!job)return '';
  const verification=report&&t.history.find(event=>event.kind==='verification'&&event.data?.repair_result_id===report.id);
  const matchingResult=report&&job?.build_version&&report.data.build_version===job.build_version;
  const showJob=job&&(!report||matchingResult);
  const targetProject=showJob?job.target_project_name:'';
  const progress={queued:'Queued',running:'In progress',failed:'Failed',succeeded:'Completed',cancelled:'Cancelled'};
  const status=retry||(verification?`Test ${verification.data.outcome.toLowerCase()}`:
    matchingResult&&t.status==='Testing'?'Awaiting test result':(showJob&&progress[job.status])||
    (t.status==='Testing'?'Awaiting test result':'No test linked'));
  return `<section class="panel stack ai-fix-result" aria-labelledby="fix-result-heading">
    <div class="row between"><h2 id="fix-result-heading">${showJob?'Automatic fix':'AI fix result'}</h2>
      <strong role="status">${status}</strong></div>
    ${targetProject?`<div class="row"><strong>Target project</strong><span>${esc(targetProject)}</span></div>`:''}
    ${showJob&&job.status==='failed'&&job.error?`<p class="error">${esc(job.error)}</p>`:''}
    ${showJob&&job.progress&&['queued','running'].includes(job.status)?`<p class="muted">${esc(job.progress)}</p>`:''}
    ${report?`
      <p class="muted">${[report.actor,report.data.connection_label,date(report.at)].filter(Boolean).map(esc).join(' · ')}</p>
      ${fixResultFields(matchingResult&&job.summary?{data:{...report.data,summary:job.summary,tests:job.tests}}:report)}`:`
      ${job.summary?`<p>${esc(job.summary)}</p>`:''}
      ${job.tests?`<div class="inbox-field"><h3>Developer tests</h3><p>${esc(job.tests)}</p></div>`:''}
      ${job.build_version?`<div class="row"><strong>Reported build</strong><span>${esc(job.build_version)}</span></div>`:''}`}
    ${showJob&&job.worktree?`<div class="inbox-field"><h3>Worktree</h3><p><code>${esc(job.worktree)}</code></p></div>`:''}
  </section>`;
}
function detailStorageKey() {
  return `qa-pilot:last-ticket:${state.user.id}:${state.project.id}`;
}
function openTicket(id) {
  if(!ticket(id))return;
  if(selectedTicket!==id)viewedTestResult=null;
  selectedTicket=id;
  try {sessionStorage.setItem(detailStorageKey(),String(id));}catch {}
  navigate('detail');
}
app.addEventListener('change',event=>{
  if(event.target.id==='ticket-picker')openTicket(Number(event.target.value));
});
function renderDetail() {
  if(!ticket()){
    try {selectedTicket=ticket(sessionStorage.getItem(detailStorageKey()))?.id??null;}catch {}
  }
  const t=ticket();
  if(!t)return `<section class="ticket-detail panel stack"><h1>Ticket detail</h1>
    ${state.tickets.length?`<label class="field ticket-picker">Choose a ticket
      <select id="ticket-picker"><option value="" selected disabled>Select a ticket</option>
        ${[...state.tickets].sort((a,b)=>b.id-a.id).map(item=>
          `<option value="${item.id}">${qaId(item.id)} · ${esc(shortText(item.title,76))}</option>`).join('')}
      </select></label>`:'<p>No tickets yet.</p>'}
  </section>`;
  const working=t.status==='Fixing';
  const ticketReports=reports(t).sort((a,b)=>a.id-b.id);
  const [original,...related]=ticketReports;
  const photoCount=ticketReports.filter(report=>report.photo_url).length;
  const generatedTitle=original?.description.startsWith(t.title);
  const reportTitle=generatedTitle?original.description:t.title;
  const review=state.codex_reviews?.[t.id];
  const action=generatedTitle&&reportTitle.length>100&&review?.status==='succeeded'?
    review.summary?.split(/\r?\n/).map(line=>line.replace(/^\s*[-*]\s+/,'').replaceAll('`','')).find(line=>
      /^(只调整|只改|需要|应将|修改|调整|add\b|include\b|update\b|change\b)/i.test(line)):'';
  const titleText=action||reportTitle;
  const completeSentence=titleText.slice(0,94).match(/^.{24,}(?:[。！？]|[.!?](?=\s|$))/u)?.[0];
  const title=reportTitle.length>100?(completeSentence||shortText(titleText,94)):reportTitle;
  const fullReport=original&&original.description!==title;
  const reportDetails=original?`
    ${fullReport?`<p class="ticket-report-detail">${esc(original.description)}</p>`:''}
    ${original.expected?`<div class="ticket-report-detail"><h2>Expected outcome</h2><p>${esc(original.expected)}</p></div>`:''}
    ${reportContext(original)}`:'';
  const hasBrowserHistory=state.reproduction_ticket_ids?.includes(t.id)||state.browser_runs?.some(run=>run.ticket_id===t.id);
  const showBrowserPanel=['New','Testing'].includes(t.status)||(t.status==='Fixed'&&(hasBrowserHistory||t.history.some(event=>event.kind==='verification')));
  return `<div class="ticket-detail stack">
    <section class="panel stack">
      <div class="row between">
        <span class="row"><strong>${qaId(t.id)}</strong>${badge(t.status)}</span>
        <div class="tools detail-actions" role="group" aria-label="Ticket actions">
          ${photoCount?`<button type="button" class="ticket-photo-button" data-action="ticket-photos" data-id="${t.id}"
            aria-label="View attached photos (${photoCount})" data-tooltip="View attached photos" aria-haspopup="dialog">
            <span class="ticket-photo-icon" aria-hidden="true"></span>${photoCount>1?`<span aria-hidden="true">${photoCount}</span>`:''}
          </button>`:''}
          ${linkButton('Activity','activity',t.id)+linkButton('Copy for AI','copy-ai',t.id,'copy-ai-button')}
        </div>
      </div>
      <h1>${esc(title)}</h1>
      ${original?`<small>${esc(original.user_name)} · ${fbId(original.id)} · ${esc(date(original.created_at))}</small>`:''}
      ${original&&fullReport?`<details class="ticket-related-reports">
        <summary>Full report</summary><div class="stack ticket-report-content">${reportDetails}</div>
      </details>`:reportDetails}
      ${!original&&t.title!==title?historyDisclosure('Full title',`<p>${esc(t.title)}</p>`):''}
      ${related.length?`<details class="ticket-related-reports"><summary>Related reports (${related.length})</summary>
        ${related.map(report=>`<article class="ticket-report-detail">
          <p>${esc(report.description)}</p>
          ${report.expected?`<p><strong>Expected outcome</strong> · ${esc(report.expected)}</p>`:''}
          ${reportContext(report)}
          <small>${esc(report.user_name)} · ${fbId(report.id)} · ${esc(date(report.created_at))}</small>
        </article>`).join('')}
      </details>`:''}
    </section>
    <div class="detail-columns">
      ${showBrowserPanel?browserRunPanel(t):''}
      <section class="panel detail-issue${working?' detail-issue-wide':''}" aria-labelledby="detail-history">
        <div class="row between detail-actions">
          <h2 id="detail-history">Issue history</h2>
          <div class="tools">${t.status==='Testing'?'':statusButton(t)}${issueActivityButton(t)}</div>
        </div>
        ${issueProgress(t.status,t.id)}
        ${t.status==='Testing'?`<div class="issue-secondary-actions">${statusButton(t)}</div>`:''}
      </section>
    </div>
    ${['New','Confirmed'].includes(t.status)?aiPanel(t):''}
    ${['Testing','Fixed'].includes(t.status)||state.auto_fixes?.[t.id]?renderFixResult(t):''}
  </div>`;
}
function openTicketPhotos(t) {
  const photos=reports(t).filter(report=>report.photo_url).sort((a,b)=>a.id-b.id);
  if(!photos.length)return;
  dialog('Photos · '+qaId(t.id),`<ul class="ticket-photo-gallery" role="list">
    ${photos.map(report=>`<li><figure>
      <a href="${esc(report.photo_url)}" target="_blank" rel="noopener" aria-label="Open full-size photo from ${fbId(report.id)}">
        <img src="${esc(report.photo_url)}" alt="Photo attached to ${fbId(report.id)}" loading="lazy">
      </a>
      <figcaption>${fbId(report.id)} · ${esc(date(report.created_at))}</figcaption>
    </figure></li>`).join('')}
  </ul>`);
}
function renderActivity(t) {
  return (t.history||[]).map(event=>`<li>
    <small>${esc(date(event.at))} · ${esc(event.actor)}</small>
    ${historyNote(event.message,true,'Read more')}
    ${historyNote(event.data?.evidence,event.kind!=='confirmation')}
    ${event.kind==='ai_fix_result'?historyDisclosure('View fix details',fixResultFields(event)):''}
  </li>`).join('')||'<li class="muted">No activity yet.</li>';
}
function openTicketActivity(t) {
  dialog('Activity · '+qaId(t.id),`
    <form id="comment-form" class="stack">
      <label class="field">Comment
        <textarea name="message" rows="2" maxlength="4000" required>${esc(commentDrafts.get(t.id))}</textarea>
      </label>
      <p class="error" role="alert" hidden></p>
      <div class="row"><small role="status"></small><button class="primary">Save comment</button></div>
    </form>
    <ul id="activity-history" class="activity-history" role="list">${renderActivity(t)}</ul>`);
  const form=modal.querySelector('#comment-form');
  const input=form.elements.message;
  input.oninput=()=>commentDrafts.set(t.id,input.value);
  const history=modal.querySelector('#activity-history');
  const button=form.querySelector('button');
  const errorBox=form.querySelector('[role=alert]');
  const status=form.querySelector('[role=status]');
  let version=t.version;
  form.onsubmit=async event=>{
    event.preventDefault();
    const message=input.value.trim();
    if(busy||!message)return;
    button.disabled=true;
    input.readOnly=true;
    errorBox.hidden=true;
    status.textContent='';
    try{
      const updated=await mutate('/tickets/'+t.id+'/comment',{message,version});
      version=updated.version;
      history.innerHTML=renderActivity(updated);
      if(commentDrafts.get(t.id)?.trim()===message)commentDrafts.delete(t.id);
      input.value='';
      status.textContent='Comment saved.';
    }catch(error){
      if(error.status===409){
        const latest=ticket(t.id);
        if(latest){
          version=latest.version;
          history.innerHTML=renderActivity(latest);
        }
      }
      errorBox.textContent=error.message;
      errorBox.hidden=false;
    }finally{
      button.disabled=false;
      input.readOnly=false;
    }
  };
}
async function copyForAI(t,button) {
  if(!t||busy)return;
  busy=true;
  const label=button.innerHTML;
  button.disabled=true;button.textContent='Preparing…';
  try {
    const result=await api('/tickets/'+t.id+'/ai-handoff');
    try {
      if(!navigator.clipboard?.writeText)throw new Error('Clipboard unavailable');
      await navigator.clipboard.writeText(result.prompt);
      notify(qaId(t.id)+' prompt copied · paste into your coding AI');
    } catch {
      dialog('Copy for AI · '+qaId(t.id),'<div class="stack"><p>Clipboard access is unavailable. Select and copy the prompt below.</p><label class="field">AI repair prompt<textarea id="ai-repair-prompt" readonly rows="14" spellcheck="false"></textarea></label></div>');
      const field=document.querySelector('#ai-repair-prompt');
      field.value=result.prompt;field.focus();field.select();
    }
  } finally {busy=false;button.disabled=false;button.innerHTML=label;}
}
async function openMcpConnections() {
  const path='/mcp-connections';
  const admin=state.user.role==='admin';
  const exampleTicket='QA-123';
  dialog('Connect an AI tool',`<div class="stack" data-mcp-dialog>
    <p>Connect a tool to read this project’s tickets and screenshots. A project administrator can grant a connection permission to submit fix results.</p>
    <label class="field">MCP server URL<input readonly data-mcp-endpoint spellcheck="false"></label>
    <p class="muted">In your tool’s MCP settings, choose Streamable HTTP and add the URL. Enter the generated token as a Bearer token in the tool’s authentication settings.</p>
    <div class="tools"><a href="https://code.claude.com/docs/en/mcp" target="_blank" rel="noopener">Claude Code</a>
      <a href="https://code.visualstudio.com/docs/agent-customization/mcp-servers" target="_blank" rel="noopener">VS Code</a>
      <a href="https://docs.lovable.dev/integrations/custom-mcp" target="_blank" rel="noopener">Lovable</a></div>
    <form class="stack" data-mcp-create>
      <label class="field">Connection name<input name="label" required maxlength="80" placeholder="e.g. Claude Code on my Mac"></label>
      ${admin?'<label class="check-field"><input type="checkbox" name="allow_fix_result"> Allow submitting fix results</label>':''}
      <div><button type="submit" class="primary" disabled>Create connection</button></div>
    </form>
    <div class="stack" data-mcp-new hidden>
      <label class="field">Connection token<input readonly spellcheck="false" autocomplete="off" data-mcp-token></label>
      <small>Copy the token now. It is shown once. Keep it in your tool’s private settings.</small>
      <div><button type="button" data-mcp-copy>Copy token</button></div>
    </div>
    <p class="error" role="alert" hidden></p>
    <p data-mcp-status role="status">Loading connections…</p>
    <ul class="stack mcp-connection-list" data-mcp-list></ul>
    <details class="browser-advanced" data-mcp-setup hidden><summary>Ask your AI to set it up</summary>
      <div class="stack"><label class="field">Setup prompt<textarea rows="4" readonly data-mcp-instructions></textarea></label>
      <div><button type="button" data-copy-mcp-instructions>Copy setup prompt</button></div></div>
    </details>
    <small data-mcp-example></small>
  </div>`);
  const panel=modal.querySelector('[data-mcp-dialog]');
  const form=panel.querySelector('[data-mcp-create]');
  const create=form.querySelector('button');
  const token=panel.querySelector('[data-mcp-token]');
  const instructions=panel.querySelector('[data-mcp-instructions]');
  const status=panel.querySelector('[data-mcp-status]');
  const errorBox=panel.querySelector('[role=alert]');
  const list=panel.querySelector('[data-mcp-list]');
  const example=panel.querySelector('[data-mcp-example]');
  const active=()=>panel.isConnected&&modal.open;
  let connections=[];
  let saving=false;
  const error=message=>{errorBox.textContent=message;errorBox.hidden=!message;};
  function renderConnections() {
    list.innerHTML=connections.map(item=>{
      const id=Number(item.id);
      const action=item.allow_fix_result?'Remove fix submission access':'Allow fix submissions';
      return `<li class="row between"><div><strong>${esc(item.label)}</strong>
        <small class="block muted">${item.is_owner===false?esc(item.owner_name)+' · ':''}${item.allow_fix_result?'Read and submit fixes':'Read only'} · Expires ${esc(date(item.expires_at))}</small></div>
        <div class="tools">${admin&&typeof item.allow_fix_result==='boolean'?`<button type="button" data-mcp-permission="${id}" aria-label="${action} for ${esc(item.label)}">${action}</button>`:''}
        ${item.is_owner!==false?`<button type="button" data-mcp-revoke="${id}" aria-label="Revoke ${esc(item.label)}">Revoke</button>`:''}</div></li>`;
    }).join('');
    const canSubmit=connections.some(item=>item.is_owner!==false&&item.allow_fix_result);
    example.textContent=canSubmit?`In your AI tool: “Submit the fix summary, tests and build version to ${exampleTicket} in CheckFixTest AI.”`:
      `In your AI tool: “Read ${exampleTicket} from CheckFixTest AI and summarize the reproduction steps.”`;
  }
  async function change(action,button) {
    if(saving)return;
    saving=true;button.disabled=true;error('');
    try {await action();}
    catch(failure) {if(active())error(failure.message);}
    finally {saving=false;if(active())button.disabled=false;}
  }
  modal.addEventListener('close',()=>{token.value='';panel.querySelector('[data-mcp-new]').hidden=true;},{once:true});
  form.onsubmit=event=>{
    event.preventDefault();
    change(async()=>{
      const body={label:form.elements.label.value.trim()};
      if(form.elements.allow_fix_result?.checked)body.allow_fix_result=true;
      const result=await api(path,{method:'POST',body});
      if(!active())return;
      form.reset();
      connections.unshift(result.connection);
      token.value=result.token;
      token.dataset.connectionId=result.connection.id;
      panel.querySelector('[data-mcp-new]').hidden=false;
      renderConnections();status.textContent='Connection created.';
      token.focus();token.select();
    },create);
  };
  async function copy(field,label) {
    try {await navigator.clipboard.writeText(field.value);status.textContent=`${label} copied.`;}
    catch {field.focus();field.select();status.textContent=`${label} selected. Copy it to your clipboard.`;}
  }
  panel.querySelector('[data-mcp-copy]').onclick=()=>copy(token,'Token');
  panel.querySelector('[data-copy-mcp-instructions]').onclick=()=>copy(instructions,'Setup prompt');
  list.onclick=event=>{
    const permission=event.target.closest('[data-mcp-permission]');
    if(permission) {
      const id=Number(permission.dataset.mcpPermission);
      const connection=connections.find(item=>item.id===id);
      if(!connection)return;
      change(async()=>{
        const result=await api(`${path}/${id}`,{method:'PATCH',body:{allow_fix_result:!connection.allow_fix_result}});
        if(!active())return;
        connections=connections.map(item=>item.id===id?result.connection:item);
        renderConnections();
        status.textContent=result.connection.allow_fix_result?'Fix submission access granted. Reconnect the AI tool to refresh its tools.':'Fix submission access removed.';
        list.querySelector(`[data-mcp-permission="${id}"]`)?.focus();
      },permission);
      return;
    }
    const button=event.target.closest('[data-mcp-revoke]');
    if(!button)return;
    const id=button.dataset.mcpRevoke;
    change(async()=>{
      await api(`${path}/${id}`,{method:'DELETE'});
      if(!active())return;
      connections=connections.filter(item=>String(item.id)!==id);
      if(token.dataset.connectionId===id) {
        token.value='';panel.querySelector('[data-mcp-new]').hidden=true;
      }
      renderConnections();status.textContent='Connection revoked.';create.focus();
    },button);
  };
  try {
    const saved=await api(path);
    if(!active())return;
    panel.querySelector('[data-mcp-endpoint]').value=saved.endpoint;
    instructions.value=`Add a Streamable HTTP MCP server named CheckFixTest AI at ${saved.endpoint}. Configure it to use a bearer token and show me where to enter the token privately. Once connected, verify that the get_ticket tool is available.`;
    panel.querySelector('[data-mcp-setup]').hidden=false;
    connections=saved.connections;
    renderConnections();create.disabled=false;
    status.textContent=connections.length?(admin?'Active project connections':'Your active connections'):'No active connections.';
  } catch(failure) {if(active()){status.textContent='';error(failure.message);}}
}
function formDialog(title,body,submit,submitLabel='Save',showCancel=false) {
  const submitButton='<button type="submit" class="primary">'+esc(submitLabel)+'</button>';
  dialog(title,`<form id="action-form" class="stack">${body}<p id="dialog-error" class="error" role="alert" hidden></p>
    ${showCancel?`<div class="row modal-actions"><button type="button" data-modal-cancel>Cancel</button>${submitButton}</div>`:submitButton}</form>`);
  const form=modal.querySelector('#action-form');
  if(showCancel)form.querySelector('[data-modal-cancel]').onclick=()=>modal.close();
  const button=form.querySelector('[type="submit"]');
  const box=form.querySelector('#dialog-error');
  form.onsubmit=async e=>{
    e.preventDefault();
    if(button.disabled||busy)return;
    button.disabled=true;
    try {
      await submit(Object.fromEntries(new FormData(form)));
      if(form.isConnected&&modal.open)modal.close();
    } catch(error) {
      box.hidden=false;
      box.textContent=error.message+(error.status===409?' Close this dialog and review the refreshed issue before trying again.':'');
      button.disabled=error.status===409;
    }
  };
}
function confirmDialog(t) {
  formDialog('Confirm '+qaId(t.id),'<p>Describe what you verified and reference the supporting evidence.</p><label class="field">Confirmation evidence<textarea name="evidence" rows="4" maxlength="5000" required></textarea></label>',async data=>{
    if(!data.evidence.trim())throw Error('Enter confirmation evidence.');
    await mutate('/tickets/'+t.id+'/transition',{status:'Confirmed',evidence:data.evidence.trim(),version:t.version},'Issue confirmed');
  });
}
function retestDialog(t) {
  formDialog('Record test result · '+qaId(t.id),'<p class="muted">Record an actual check performed by your team.</p><label class="field">Build or version<input name="build_version" maxlength="100" required></label>'+
    '<label class="field">Outcome<select name="outcome" required><option value="" disabled selected>Select result</option><option>Passed</option><option>Failed</option></select></label>'+
    '<label class="field">Actual result and evidence<textarea name="evidence" rows="4" maxlength="5000" required></textarea></label>',async data=>{
      if(!data.evidence.trim()||!data.build_version.trim())throw Error('Build and evidence are required.');
      await mutate('/tickets/'+t.id+'/verify',{...data,version:t.version},data.outcome==='Passed'?'Test passed · Fixed':'Test failed · Testing');
    });
  modal.querySelector('[name="build_version"]').value=latestFixResult(t)?.data?.build_version ||
    t.history.find(event=>event.kind==='testing_started')?.data?.build_version || '';
}
const setupSections = [
  ['project', 'Project details'], ['connections', 'Report connections'], ['ai', 'AI connection'],
  ['team', 'Team access']
];
const sectionParam=query.get('setup_section');
const requestedSetupSection=({widget:'project', browser:'ai'})[sectionParam] || sectionParam;
let setupSection = setupSections.some(([key])=>key===requestedSetupSection)?requestedSetupSection:'project';
let onboarding = query.get('onboarding')==='1';

function setupIcon(name) {
  const paths = {
    project:'M3 7l9-5 9 5v10l-9 5-9-5z M3 7l9 5 9-5 M12 12v10',
    connections:'M9 7h6 M7 4v6 M17 14v6 M5 10h4v3a4 4 0 0 0 4 4h4 M15 14h4',
    folder:'M3 7V5h6l2 2h10v12H3z',
    widget:'M7 7l-5 5 5 5 M17 7l5 5-5 5 M14 4l-4 16',
    ai:'M3 7l9-5 9 5-9 5z M3 12l9 5 9-5 M3 17l9 5 9-5',
    team:'M8 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8z M1 21v-2a7 7 0 0 1 14 0v2 M16 5a3.5 3.5 0 0 1 0 7 M17 15q5 0 5 6',
    access:'M5 10h14v11H5z M8 10V7a4 4 0 1 1 8 0v3',
    automation:'M14 2L4 14h7l-1 8 10-13h-7z',
    outgoing:'M4 12h15 M13 6l6 6-6 6 M4 5v14',
    incoming:'M20 12H5 M11 6l-6 6 6 6 M20 5v14',
    history:'M4 3v6h6 M4.8 8a8 8 0 1 1-.5 7 M12 8v5l3 2'
  };
  return '<svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"><path d="'+paths[name]+'"/></svg>';
}

function aiSettingsForm() {
  const settings=state.ai||{};
  return `<form id="ai-settings-form" class="setup-group setup-ai-group" data-version="${Number(settings.version||1)}">
    <h3 id="setup-ai-engine-heading">${setupIcon('ai')}AI engine</h3>
    <div class="stack">
      ${aiEngineOptions(settings,'setup-ai-engine-heading')}
      <div class="stack setup-api-fields" data-ai-provider-fields ${settings.engine==='api'?'':'hidden'}>
        ${aiConnectionFields(settings,{compact:true})}
        <div><button type="submit" class="primary" data-save-api>Save API settings</button></div>
      </div>
      <div data-cli-engine-status hidden><small class="muted"><span data-claude-status></span>
        <a href="https://code.claude.com/docs/en/setup" target="_blank" rel="noopener">Claude Code setup</a></small></div>
      <div data-switch-engine hidden><button type="submit" class="primary">Use Codex</button></div>
      <p class="error" role="alert" hidden></p>
    </div>
  </form>`;
}
function aiSetupPanel() {
  const guide=onboarding?`<div class="setup-onboarding">
    <div><h3>Set up ${esc(state.project.name)}</h3><p>Choose an AI engine and connect your source code. You can open the Inbox and collect reports at any time.</p></div>
    <button type="button" data-onboarding-done>Open Inbox</button>
  </div>`:'';
  return '<section id="setup-ai" class="panel stack"><h2>AI connection</h2>'+
    guide+aiSettingsForm()+'<div data-codex-controls>'+codexSettingsForm()+'</div>'+
    sourceFolderPanel()+externalAIToolSettings()+'</section>';
}
function externalAIToolSettings() {
  return `<section class="setup-group setup-ai-group"><h3>${setupIcon('connections')}External AI tools</h3><div class="stack">
    <p>Connect Codex or another coding tool to read project tickets and submit fix results with permission.</p>
    <div>${linkButton('Connect AI tool','connect-mcp')}</div>
  </div></section>`;
}
function automationStageNumber(stage) {
  return `<span class="stage-number automation-stage-number ${stage.toLowerCase()}" title="${stage}" aria-hidden="true">${stages.indexOf(stage)+1}</span>`;
}
function codexSettingsForm() {
  const settings=state.codex_settings;
  if(!settings)return '';
  return `<form class="setup-group setup-ai-group" id="codex-settings-form" aria-labelledby="setup-codex-heading">
    <h3 id="setup-codex-heading">${setupIcon('automation')}Automation</h3><div class="setup-switches">
    <label class="check-field automation-setting">
      ${automationStageNumber('New')}
      <input type="checkbox" role="switch" name="enabled" aria-label="Auto-check in New" aria-describedby="auto-check-new-help" ${settings.enabled?'checked':''}>
      <span>Auto-check</span>
      <span id="auto-check-new-help" hidden>Checks new reports and tickets returned to New.</span>
    </label>
    <label class="check-field automation-setting">
      ${automationStageNumber('Confirmed')}
      <input type="checkbox" role="switch" name="auto_confirm_enabled" aria-describedby="auto-confirm-help" ${settings.auto_confirm_enabled?'checked':''}>
      <span>Auto-confirm</span>
      <span id="auto-confirm-help" hidden>Confirms tickets with sufficient evidence and automatically moves newly confirmed tickets to Fixing.</span>
    </label>
    <label class="check-field automation-setting">
      ${automationStageNumber('Fixing')}
      <input type="checkbox" role="switch" name="auto_fix_enabled" ${settings.auto_fix_enabled?'checked':''} ${state.ai_engine==='api'&&!settings.auto_fix_enabled?'disabled title="Select Codex or Claude Code to use Auto-fix."':''}>
      <span>Auto-fix</span>
    </label>
    <label class="check-field automation-setting">
      ${automationStageNumber('Testing')}
      <input type="checkbox" role="switch" name="testing_enabled" aria-label="Auto-check in Testing" aria-describedby="auto-check-testing-help" ${settings.testing_enabled?'checked':''}>
      <span>Auto-check</span>
      <span id="auto-check-testing-help" hidden>Checks tickets moved to Testing and enables AI Test.</span>
    </label>
    <p class="error" role="alert" hidden></p>
    </div></form>`;
}
function syncAutomationState(settings) {
  const cli=state.ai_engine!=='api';
  state.browser_config.auto_fix_enabled=cli&&Boolean(settings.auto_fix_enabled);
  state.browser_config.ai_auto_check=Boolean(settings.testing_enabled);
  state.browser_config.codex_managed=cli&&Boolean(settings.enabled);
}
function queueSettingChanges(form) {
  let pending=Promise.resolve();
  form.onsubmit=event=>event.preventDefault();
  form.onkeydown=event=>{
    if(event.key==='Enter' && event.target.matches('input:not([type=checkbox])')) {
      event.preventDefault();
      event.target.blur();
    }
  };
  return save=>{
    pending=pending.then(async()=>{
      form.setAttribute('aria-busy','true');
      try {await save();}
      finally {form.removeAttribute('aria-busy');}
    }).catch(error=>{if(form.isConnected)showError(error.message);});
  };
}
function bindCodexSettings(form=document.getElementById('codex-settings-form')) {
  if(!form)return;
  const enqueue=queueSettingChanges(form);
  const error=form.querySelector('[role=alert]');
  form.onchange=({target})=>{
    const checked=target.checked;
    enqueue(async()=>{
      const before=state?.codex_settings;
      if(!before)return;
      error.hidden=true;
      const body={[target.name]:checked};
      try {
        const saved=await api('/codex-settings',{method:'PUT',body});
        if(!state)return;
        const settings={...state.codex_settings,[target.name]:saved[target.name]};
        state.codex_settings=settings;
        syncAutomationState(settings);
        notify('Automation settings updated');
      }catch(exception) {
        if(target.checked===checked)target.checked=Boolean(before[target.name]);
        error.textContent=exception.message;error.hidden=false;
      }
    });
  };
}
function syncSetupAI(form) {
  syncAIConnection(form);
  const engine=form.elements.ai_engine.value;
  const active=state.ai_engine || 'codex';
  for(const label of form.querySelectorAll('[data-active-engine]'))label.hidden=label.dataset.activeEngine!==active;
  const switchEngine=form.querySelector('[data-switch-engine]');
  switchEngine.hidden=engine==='api'||engine===active;
  switchEngine.querySelector('button').textContent=`Use ${aiEngineLabel(engine)}`;
  form.querySelector('[data-cli-engine-status]').hidden=engine!=='claude';
  form.querySelector('[data-claude-status]').textContent=state.ai?.claude_cli_available===false
    ?'Claude Code is missing on the CheckFixTest AI server. Install it and sign in before running a check.'
    :'To run checks, sign in to Claude Code on the CheckFixTest AI server.';
  form.querySelector('[data-save-api]').textContent=active==='api'?'Save API settings':'Use API provider';
}
function bindAISettings() {
  const form=document.getElementById('ai-settings-form');
  bindAIKeyVisibility(form,id=>api('/ai-settings/'+id+'/reveal',{method:'POST'}));
  const enqueue=queueSettingChanges(form);
  form.onkeydown=null;
  const errorBox=form.querySelector('[role=alert]');
  const fail=message=>{errorBox.textContent=message;errorBox.hidden=false;};
  form.oninput=()=>{
    errorBox.hidden=true;
    syncSetupAI(form);
  };
  syncSetupAI(form);

  function saveChange(removeKey=false) {
    const before=state?.ai;
    if(!before || form.getAttribute('aria-busy')==='true')return;
    const draft=collectAIConnection(form,Number(form.dataset.version));
    const id=draft.active_profile;
    let profile=draft.engine==='api'?draft.profiles[id]:null;
    if(removeKey) {
      const {provider,base_url,model}=before.profiles[id];
      profile={provider,base_url,model,clear_api_key:true};
      draft.engine=before.engine;
      draft.active_profile=before.active_profile;
    } else if(draft.engine!=='api') {
      draft.active_profile=before.active_profile;
    } else {
      const key=form.elements.namedItem('ai_'+id+'_key');
      if(!profile?.base_url || !profile.model || !(profile.api_key || key?.dataset.hasSavedKey==='true')) {
        fail(id==='off'?'Choose an API provider.':'Enter the provider’s model, API base URL and key.');
        return;
      }
      delete profile.clear_api_key;
    }
    draft.profiles=profile?{[id]:profile}:{};
    enqueue(async()=>{
      errorBox.hidden=true;
      try {
        const saved=await api('/ai-settings',{method:'PUT',body:draft});
        if(!state)return;
        state.ai=saved;
        state.ai_engine=saved.engine;
        if(state.codex_settings)syncAutomationState(state.codex_settings);
        form.dataset.version=saved.version;
        applySavedAIProfiles(form,saved,draft);
        if(before.engine!==saved.engine && form.isConnected) {
          form.closest('#setup-ai').querySelector('[data-codex-controls]').innerHTML=codexSettingsForm();
          bindCodexSettings();
        }
        if(form.isConnected)syncSetupAI(form);
        notify('AI connection updated');
      }catch(error) {
        const message=profile?.api_key?error.message.split(profile.api_key).join('[redacted]'):error.message;
        fail(message);
      }
    });
  }
  form.onsubmit=event=>{
    event.preventDefault();
    saveChange();
  };
  form.addEventListener('click',event=>{
    if(event.target.closest('[data-remove-api-key]'))saveChange(true);
  });
}
function renderSetup() {
  if(state.user.role!=='admin')return `<div class="setup-workspace"><h1>Project setup</h1>
    <section id="setup-ai" class="panel stack"><h2>AI connection</h2>${externalAIToolSettings()}</section></div>`;
  const p=state.project;
  const snippet='<script src="'+location.origin+'/widget.js" data-project-id="'+Number(p.id)+'" data-version="1.0" defer><'+'/script>';
  const nav=setupSections.map(([key,label])=>'<button type="button" data-setup-section="'+key+'" aria-controls="setup-'+key+'">'+setupIcon(key)+label+'</button>').join('');
  return '<div class="setup-workspace"><h1>Project setup</h1><div class="setup-layout"><nav class="setup-nav" aria-label="Project settings">'+nav+'</nav><div class="setup-panels">'+
    `<section id="setup-project" class="panel stack"><h2>Project details</h2><form id="project-form" class="stack">
      <label class="field">Project name<input name="name" value="${esc(p.name)}" required maxlength="100"></label>
      <label class="field">Subject<input name="subject" value="${esc(p.subject||'')}" maxlength="160"></label>
      <label class="field">Rules · one per line<textarea name="rules" rows="4">${esc((p.rules||[]).join('\n'))}</textarea></label>
      <div class="setup-group"><h3>${setupIcon('widget')}Report issue widget</h3><div class="stack">
        <label class="field">Installation code<textarea readonly id="snippet" rows="3">${esc(snippet)}</textarea></label>
        <div class="tools">${linkButton('Copy snippet','copy')}<a class="button-link" href="/demo?project_id=${Number(p.id)}" target="_blank" rel="noopener">Open sample website ↗</a></div>
        <details class="browser-advanced"><summary>Advanced widget settings</summary><div class="stack">
          <label class="field">Allowed embed origins<textarea name="allowed_origins" rows="3" placeholder="https://your-site.example">${esc((p.allowed_origins||[]).join('\n'))}</textarea></label>
          <small>Enter each website that can embed this widget on a separate line.</small>
        </div></details>
      </div></div><div class="setup-save"><button type="submit" class="primary">Save project</button></div></form></section>`+
    '<section id="setup-connections" class="panel stack"><h2>Report connections</h2><div data-connections-body>Loading connections…</div></section>'+
    aiSetupPanel()+
    '<section id="setup-team" class="panel stack"><h2>Team access</h2><div class="team-list">'+state.users.map(u=>'<div class="row between"><div><b>'+esc(u.name)+'</b><small class="block">'+esc(u.email)+'</small></div><select aria-label="Role for '+esc(u.name)+'" data-user-role="'+u.id+'">'+['customer','staff','admin'].map(role=>'<option '+(role===u.role?'selected':'')+'>'+role+'</option>').join('')+'</select></div>').join('')+'</div></section></div></div></div>';
}
function sourceFolderPanel() {
  const settings=state.source_settings;
  if(!settings)return '';
  const {root,kind,name,file_count}=settings;
  const uploaded=kind==='upload';
  const label=name || root.split(/[\\/]/).filter(Boolean).pop();
  return `<section class="setup-group setup-ai-group" data-source-folder aria-labelledby="source-folder-heading">
    <h3 id="source-folder-heading">${setupIcon('folder')}Source code</h3>
    <div class="stack source-folder-body">
      <div class="source-primary">
        <div class="source-current row between">
          <div>
            <strong>${root?esc(uploaded?'Uploaded source'+sourceFileCount(file_count):label):'No source connected'}</strong>
            ${uploaded?'':`<small>${root?esc(root):'Choose your project folder or source files.'}</small>`}
          </div>
          <button type="button" class="${root?'':'primary'}" data-upload-source>Upload</button>
        </div>
        ${uploaded?'<div class="source-file-summary" data-source-file-list aria-busy="true"><small>Loading file names…</small></div>':''}
        ${root?`<label class="check-field source-share"><input type="checkbox" data-source-excerpts ${settings.ai_excerpts?'checked':''}>
          <span>Share source code with AI</span></label>`:''}
      </div>
      <input type="file" multiple webkitdirectory data-linked-directory hidden>
      ${state.source_links?renderLinkedProjects(state.source_links.linked_projects):''}
      <p role="status" data-source-status></p>
    </div>
  </section>`;
}
function sourceFileCount(count) {
  return count?` · ${Number(count)} ${count===1?'file':'files'}`:'';
}
const linkedSourceSettings = {
  'auto-approve': {
    enabled:'auto_approve_enabled', available:'auto_approve_available', label:'Auto-approve source requests',
    unavailable:'Share source code to enable automatic approval.',
  },
  repair: {
    enabled:'repair_enabled', available:'repair_available', label:'Allow AI fixes',
    unavailable:'Connect and share a local Git checkout to allow AI fixes.',
  },
};
function linkedSourceSwitch(project,kind) {
  const setting=linkedSourceSettings[kind];
  const checked=Boolean(project[setting.enabled]);
  const disabled=!project[setting.available]&&!checked;
  return `<label class="check-field source-linked-switch" ${disabled?`title="${esc(setting.unavailable)}"`:''}>
    <input type="checkbox" role="switch" data-linked-setting="${kind}" data-linked-project="${Number(project.project_id)}"
      aria-label="${esc(setting.label+' for '+project.name)}" ${checked?'checked':''}
      ${disabled?`disabled aria-description="${esc(setting.unavailable)}"`:''}>
  </label>`;
}
function renderLinkedProjects(projects=[]) {
  return `<section class="source-project-links stack" aria-labelledby="linked-projects-heading">
    <div class="row between">
      <h4 id="linked-projects-heading">Linked projects</h4>
      <button type="button" data-link-project>Add link</button>
    </div>
    ${projects.length?`<table class="source-project-table" aria-labelledby="linked-projects-heading">
      <colgroup><col><col class="source-permission-column"><col class="source-permission-column"><col class="source-unlink-column"></colgroup>
      <thead><tr><th scope="col" aria-label="Project"></th><th scope="col">Auto-approve</th>
        <th scope="col">Allow AI fixes</th><th scope="col" aria-label="Unlink"></th></tr></thead>
      <tbody>${projects.map(project=>`<tr>
        <th scope="row">${esc(project.name)}
          ${project.kind==='upload'?`<small>Imported source${sourceFileCount(project.file_count)}</small>`:''}
          ${project.ready===false?'<small class="source-link-paused">Sharing off</small>':''}
          <p class="error source-link-error" data-linked-setting-error role="alert" hidden></p>
        </th>
        <td>${linkedSourceSwitch(project,'auto-approve')}</td>
        <td>${project.project_id>0?linkedSourceSwitch(project,'repair'):'<small>Read-only</small>'}</td>
        <td><button type="button" class="source-unlink" data-unlink-project="${Number(project.project_id)}"
          aria-label="Unlink ${esc(project.name)}" title="Unlink ${esc(project.name)}"><span aria-hidden="true">×</span></button></td>
      </tr>`).join('')}</tbody>
    </table>`:'<small>Add another project if your reports need to reference its source.</small>'}
  </section>`;
}
function bindSourceFolder() {
  const panel=document.querySelector('[data-source-folder]');
  if(!panel)return;
  const status=panel.querySelector('[data-source-status]');
  const settings=state.source_settings;
  const filesList=panel.querySelector('[data-source-file-list]');
  for(const control of panel.querySelectorAll('[data-linked-setting]')){
    control.onchange=async()=>{
      const projectId=Number(control.dataset.linkedProject);
      const kind=control.dataset.linkedSetting;
      const setting=linkedSourceSettings[kind];
      const before=state?.source_links?.linked_projects?.find(project=>project.project_id===projectId);
      if(control.hasAttribute('aria-busy')){
        control.checked=control.dataset.pending==='true';
        return;
      }
      if(busy||!before){
        control.checked=Boolean(before?.[setting.enabled]);
        return;
      }
      const enabled=control.checked;
      const error=control.closest('tr').querySelector('[data-linked-setting-error]');
      error.hidden=true;
      busy=true;
      control.dataset.pending=String(enabled);
      control.setAttribute('aria-busy','true');
      control.setAttribute('aria-disabled','true');
      try {
        const saved=await api('/project-source/links/'+kind,{method:'PUT',body:{project_id:projectId,enabled}});
        if(!state)return;
        state.source_links=saved;
        const project=saved.linked_projects.find(project=>project.project_id===projectId);
        control.checked=Boolean(project?.[setting.enabled]);
        control.disabled=!project?.[setting.available]&&!control.checked;
        const status=control.checked?'enabled':'disabled';
        notify((kind==='auto-approve'?'Auto-approve':'AI fixes')+' '+status+' for '+before.name);
      }catch(exception){
        control.checked=Boolean(before[setting.enabled]);
        error.textContent=exception.message;
        error.hidden=false;
      }finally{
        delete control.dataset.pending;
        control.removeAttribute('aria-busy');
        control.removeAttribute('aria-disabled');
        busy=false;
      }
    };
  }
  if(filesList) {
    api('/project-source/files').then(({files})=>{
      if(!filesList.isConnected)return;
      filesList.innerHTML=files.length?`<ul class="source-file-list" role="list" aria-label="Uploaded source files" tabindex="0">
        ${files.map(path=>`<li>${esc(path)}</li>`).join('')}</ul>`:'<small>No uploaded files found.</small>';
    }).catch(()=>{
      if(filesList.isConnected)filesList.innerHTML='<small>Could not load file names.</small>';
    }).finally(()=>filesList.removeAttribute('aria-busy'));
  }

  function refreshPanel(focusSelector) {
    if(panel.isConnected) {
      panel.outerHTML=sourceFolderPanel();
      bindSourceFolder();
      const aiForm=app.querySelector('#ai-settings-form');
      if(aiForm)syncSetupAI(aiForm);
      document.querySelector('[data-source-folder]').querySelector(focusSelector)?.focus();
    }
  }
  function applySource(saved, focusSelector) {
    state.source_settings=saved;
    refreshPanel(focusSelector);
  }
  async function saveLink(projectId,linked) {
    state.source_links=await api('/project-source/links',{method:'PUT',body:{project_id:projectId,linked}});
    refreshPanel('[data-link-project]');
  }

  async function run(action,onError=error=>{status.textContent=error.message;}) {
    if(busy)return;
    busy=true;
    const controls=[...panel.querySelectorAll('button,input')].filter(el=>!el.disabled);
    controls.forEach(el=>{el.disabled=true;});
    status.textContent='';
    try {await action();}
    catch(error) {onError(error);}
    finally {
      controls.forEach(el=>{el.disabled=false;});
      busy=false;
    }
  }
  const upload=panel.querySelector('[data-upload-source]');
  upload.onclick=async()=>{
    await run(async()=>{
      let selected;
      try {
        selected=await api('/project-source/pick-source',{method:'POST'});
      } catch(error) {
        if(![400,403,404,503].includes(error.status))throw error;
        showBrowserSourcePicker(getEntries=>run(async()=>{
          const entries=await getEntries();
          const saved=await api('/project-source/upload',{method:'POST',body:sourceUploadForm(entries)});
          modal.close();
          applySource(saved,'[data-upload-source]');
          notify('Source uploaded');
        },error=>showLinkError(modal,error)));
        return;
      }
      if(selected.source) {
        applySource(selected.source,'[data-upload-source]');
        notify(selected.source.kind==='upload'?'Source uploaded':'Source folder connected');
      }
    });
    if(!modal.open && upload.isConnected)upload.focus();
  };
  const linkedDirectory=panel.querySelector('[data-linked-directory]');
  linkedDirectory.onchange=()=>{
    const files=Array.from(linkedDirectory.files);
    linkedDirectory.value='';
    if(!files.length)return;
    modal.close();
    run(async()=>{
      const entries=files.map(file=>({path:file.webkitRelativePath,file})).filter(entry=>isFolderUploadFile(entry.path));
      status.textContent='Uploading folder…';
      state.source_links=await api('/project-source/links/upload',{method:'POST',body:sourceUploadForm(entries)});
      refreshPanel('[data-link-project]');
      notify('Folder uploaded');
    });
  };
  const toggle=panel.querySelector('[data-source-excerpts]');
  if(toggle)toggle.onchange=()=>{
    if(busy){toggle.checked=settings.ai_excerpts;return;}
    run(async()=>{
      state.source_settings=await api('/project-source',{method:'PUT',body:{root:settings.root,ai_excerpts:toggle.checked}});
      refreshPanel('[data-source-excerpts]');
    },error=>{
      toggle.checked=settings.ai_excerpts;
      status.textContent=error.message;
    });
  };
  const link=panel.querySelector('[data-link-project]');
  if(link)link.onclick=()=>{
    if(busy)return;
    dialog('Add link',`<div class="source-action-list" data-link-choices>
      <button type="button" data-link-existing>Link existing project…</button>
      <button type="button" data-link-folder>Upload folder…</button>
      <p class="error" role="alert" hidden></p>
    </div>`);
    modal.addEventListener('close',()=>document.querySelector('[data-link-project]')?.focus(),{once:true});
    const choices=modal.querySelector('[data-link-choices]');
    choices.querySelector('[data-link-folder]').onclick=()=>{
      if(!busy)panel.querySelector('[data-linked-directory]').click();
    };
    choices.querySelector('[data-link-existing]').onclick=()=>run(async()=>{
      const {available_projects:options}=await api('/project-source/links');
      if(!modal.open || !choices.isConnected || !panel.isConnected)return;
      if(!options.length)throw Error('No other projects are available to link.');
      dialog('Link existing project',`<div class="source-action-list" id="link-project-select">
        ${options.map(project=>`<button type="button" data-source-project="${Number(project.project_id)}">${esc(project.name)}${project.ready===false?' · Source sharing off':''}</button>`).join('')}
        <p class="error" role="alert" hidden></p>
      </div>`);
      const picker=modal.querySelector('#link-project-select');
      const projects=picker.querySelectorAll('[data-source-project]');
      projects[0]?.focus();
      for(const button of projects)button.onclick=()=>run(async()=>{
        await saveLink(Number(button.dataset.sourceProject),true);
        modal.close();
      },error=>showLinkError(picker,error));
    },error=>showLinkError(choices,error));
  };
  for(const button of panel.querySelectorAll('[data-unlink-project]'))button.onclick=()=>{
    if(busy)return;
    const projectId=Number(button.dataset.unlinkProject);
    const project=state.source_links?.linked_projects?.find(item=>item.project_id===projectId);
    if(!project)return;
    formDialog('Unlink '+project.name,`<p>${project.kind==='upload'?'Remove this imported source folder from the project?':'Remove this project link?'}</p>`,
      ()=>run(()=>saveLink(projectId,false),error=>{throw error;}),'Unlink',true);
    modal.addEventListener('close',()=>{
      if(!button.isConnected&&!modal.open)document.querySelector('[data-link-project]')?.focus();
    },{once:true});
  };
}
function showLinkError(picker,error) {
  const message=picker.querySelector('[role=alert]');
  message.textContent=error.message;
  message.hidden=false;
}
function ignoredSourceDirectory(part) {
  return part.startsWith('.')||/^(node_modules|vendor|dist|build|coverage|target|__pycache__|venv|site-packages|pods)$/i.test(part);
}
function isFolderUploadFile(path) {
  const parts=path.split('/');
  const name=parts.pop();
  return !parts.slice(1).some(ignoredSourceDirectory)
    && !name.startsWith('.') && !/\.(?:map|lock|(?:bundle|min|generated)\.[mc]?js|zip|tar|gz|jpe?g|png|webp|mp[34]|mov|woff2?)$/i.test(name);
}
const sourceUploadLimit='Choose up to 500 files with a total upload under 13 MB.';
function sourceUploadForm(entries) {
  if(!entries.length)throw Error('No source files were found in the selection.');
  const paths=JSON.stringify(entries.map(({path})=>path));
  const bytes=entries.reduce((total,{file})=>total+file.size,0)+new TextEncoder().encode(paths).byteLength+512*entries.length;
  if(entries.length>500 || bytes>13*1024*1024)throw Error(sourceUploadLimit);
  const body=new FormData();
  for(const {file} of entries)body.append('files',file,file.name);
  body.append('paths',paths);
  return body;
}
function showBrowserSourcePicker(submit) {
  dialog('Upload source code',`<div class="stack" data-source-drop>
    <p>Drop source files or a folder here.</p>
    <div><button type="button">Choose files</button><input type="file" multiple hidden></div>
    <p class="error" role="alert" hidden></p>
  </div>`);
  const zone=modal.querySelector('[data-source-drop]');
  const input=zone.querySelector('input');
  zone.querySelector('button').onclick=()=>{if(!busy)input.click();};
  input.onchange=()=>{
    const entries=Array.from(input.files,file=>({file,path:file.name}));
    input.value='';
    if(entries.length)submit(()=>entries);
  };
  zone.ondragover=event=>event.preventDefault();
  zone.ondrop=event=>{
    event.preventDefault();
    const entries=Array.from(event.dataTransfer.items,item=>item.webkitGetAsEntry?.()).filter(Boolean);
    const files=Array.from(event.dataTransfer.files,file=>({file,path:file.name}));
    submit(()=>entries.length?readDroppedSource(entries):files);
  };
  modal.addEventListener('close',()=>app.querySelector('[data-upload-source]')?.focus(),{once:true});
}
async function readDroppedSource(entries) {
  const files=[];
  let bytes=0;
  async function read(entry,path) {
    if(entry.isDirectory) {
      if(ignoredSourceDirectory(entry.name))return;
      const reader=entry.createReader();
      for(;;) {
        const children=await new Promise((resolve,reject)=>reader.readEntries(resolve,reject));
        if(!children.length)return;
        for(const child of children)await read(child,path+'/'+child.name);
      }
    }
    if(entry.isFile && isFolderUploadFile(path)) {
      const file=await new Promise((resolve,reject)=>entry.file(resolve,reject));
      bytes+=file.size;
      if(files.length===500 || bytes>13*1024*1024)throw Error(sourceUploadLimit);
      files.push({file,path});
    }
  }
  for(const entry of entries)await read(entry,entry.name);
  return files;
}
function bindSetup() {
  if(state.user.role!=='admin')return;
  const sections=app.querySelectorAll('[data-setup-section]');
  function selectSection(key) {
    setupSection=key;
    if(key!=='ai') {
      const form=document.getElementById('ai-settings-form');
      hideAIKeys(form);
    }
    const connections=document.getElementById('setup-connections');
    if(key==='connections')mountConnections(connections,state.project.id,api,date,setupIcon);
    else hideReportSecrets(connections);
    for(const button of sections) {
      const active=button.dataset.setupSection===key;
      button.setAttribute('aria-current',active?'true':'false');
      document.getElementById(button.getAttribute('aria-controls')).hidden=!active;
    }
  }
  selectSection(setupSection);
  for(const button of sections)button.onclick=()=>selectSection(button.dataset.setupSection);
  const continueButton=app.querySelector('[data-onboarding-done]');
  if(continueButton)continueButton.onclick=()=>{
    onboarding=false;
    const url=new URL(location.href);
    url.searchParams.delete('onboarding');
    url.searchParams.delete('setup_section');
    history.replaceState(null,'',url);
    setupSection='project';
    navigate('inbox');
  };
  bindSourceFolder();
  bindAISettings();
  bindCodexSettings();
  document.querySelector('#project-form').onsubmit=async e=>{
    e.preventDefault();const data=Object.fromEntries(new FormData(e.currentTarget));
    const button=e.currentTarget.querySelector('[type=submit]');button.disabled=true;
    data.website=state.project.website||'';
    data.rules=data.rules.split('\n').map(x=>x.trim()).filter(Boolean);
    data.allowed_origins=data.allowed_origins.split('\n').map(x=>x.trim()).filter(Boolean);
    data.version=state.project.version;
    const drafts=captureSetupDrafts('project-form');
    try {await api('/project',{method:'PUT',body:data});await refresh();restoreSetupDrafts(drafts);notify('Project saved');}
    catch(error){showError(error.message);if(error.status===409)await refresh(false);button.disabled=false;}
  };
  for(const select of document.querySelectorAll('[data-user-role]'))select.onchange=async ()=>{
    select.disabled=true;
    const drafts=captureSetupDrafts();
    try {await api('/users/'+select.dataset.userRole,{method:'PATCH',body:{role:select.value}});await refresh();restoreSetupDrafts(drafts);notify('Role updated');}
    catch(error){showError(error.message);await refresh(false);select.disabled=false;select.value=state.users.find(u=>u.id===Number(select.dataset.userRole)).role;}
  };
}

document.addEventListener('click',async event=>{
  const button=event.target.closest('[data-action]');if(!button)return;
  const action=button.dataset.action,id=Number(button.dataset.id),t=ticket(id);
  try {
    switch(action) {
      case 'navigate':navigate(button.dataset.id);break;
      case 'history': {
        historyOpen=!historyOpen;
        const workspace=button.closest('.report-workspace');
        workspace.classList.toggle('with-history',historyOpen);
        workspace.querySelector('.my-reports-body').inert=!historyOpen;
        button.setAttribute('aria-expanded',historyOpen);
        break;
      }
      case 'logout':await api('/auth/logout',{method:'POST'});state=null;resetReportDraft();codexAnswerDrafts.clear();commentDrafts.clear();selectedFeedback=null;selectedTicket=null;viewedTestResult=null;authMode='login';if(!embedded&&!query.has('report_page'))location.replace('/?directory=1');else renderAuth();break;
      case 'feedback':await setFeedback(id);break;
      case 'ticket':openTicket(id);break;
      case 'ticket-photos':if(t)openTicketPhotos(t);break;
      case 'show-board':selectedTicket=id;filters.status='All';filters.owner='All';navigate('board');document.querySelector('.target')?.scrollIntoView({block:'nearest'});break;
      case 'confirm':confirmDialog(t);break;
      case 'fix':await moveTicket(id,'Fixing');break;
      case 'move-to-testing':await moveTicket(id,'Testing');break;
      case 'reopen':await moveTicket(id,'Fixing');break;
      case 'retest':retestDialog(t);break;
      case 'analyze':{
        if((state.jobs||[]).some(j=>j.ticket_id===id&&['queued','running'].includes(j.status))){notify('This analysis is already running.');break;}
        setToolExpanded(button.closest('.detail-tool').querySelector('[data-action="toggle-tool"]'),true);
        button.disabled=true;await mutate('/tickets/'+id+'/analyze',{},'Analysis queued');break;
      }
      case 'run-reproduction':
        viewedTestResult=null;
        button.disabled=true;await mutate('/tickets/'+id+'/browser-runs',{version:t.version,mode:'reproduce'},'Browser reproduction queued');break;
      case 'run-end-to-end':
        if(busy||t?.status!=='Testing')break;
        if(state.browser_config?.ai_auto_check===false){showAiAutoCheckNotice();break;}
        if(!state.browser_config?.goal_testing){notify(goalTestingUnavailable);break;}
        viewedTestResult=null;
        button.disabled=true;
        try {await mutate('/tickets/'+id+'/browser-runs',{version:t.version,mode:'retest',goal_test:true},'End-to-end test queued');}
        finally {button.disabled=false;}
        break;
      case 'run-history':if(t)await openBrowserHistory(t);break;
      case 'website-approval':{
        if(busy)break;
        const decision=button.dataset.decision;
        const controls=button.closest('.website-approval').querySelectorAll('button');
        controls.forEach(control=>{control.disabled=true;});
        viewedTestResult=null;
        try {
          await mutate('/browser-runs/'+id+'/website-approval',{decision},
            decision==='deny'?'Website access denied.':'Website approved. Retrying the test.');
        } finally {controls.forEach(control=>{control.disabled=false;});}
        break;
      }
      case 'cross-project-decision':{
        if(busy)break;
        const {decision,requestId}=button.dataset;
        const controls=button.closest('.cross-project-approval').querySelectorAll('button');
        const label=button.textContent;
        controls.forEach(control=>{control.disabled=true;});
        button.textContent=decision==='approve'?'Approving…':'Declining…';
        try {
          await mutate('/tickets/'+id+'/cross-project/decision',{request_id:requestId,decision},
            decision==='approve'?'Cross-project access approved.':'Cross-project access declined.');
          document.getElementById('cross-project-approval-title')?.focus();
        } finally {
          button.textContent=label;
          controls.forEach(control=>{control.disabled=false;});
        }
        break;
      }
      case 'toggle-tool':setToolExpanded(button,button.getAttribute('aria-expanded')!=='true');break;
      case 'stage-info':{
        const progress=button.closest('.issue-progress');
        for(const step of progress.querySelectorAll('.stage-step'))step.setAttribute('aria-pressed',String(step===button));
        updateStageDescription(progress,button.dataset.stage);
        break;
      }
      case 'stage-ai-details':{
        const stage=button.dataset.stage;
        if(t){
          dialog(`AI activity · ${qaId(id)}`,`<div class="stage-ai-details" data-stage-ai-details data-ticket-id="${id}" data-stage="${stage}">
            <p role="status"></p>
            ${stages.map((name,index)=>`<section class="ai-activity-stage" data-activity-stage="${name}" hidden>
              <button type="button" class="ai-activity-toggle" aria-expanded="false" aria-controls="ai-stage-${name}">
                <span class="stage-number ${name.toLowerCase()}" aria-hidden="true">${index+1}</span><strong>${name}</strong>
                <span class="ai-activity-state"></span><span class="ai-activity-chevron" aria-hidden="true"></span>
              </button>
              <div class="ai-activity-content" id="ai-stage-${name}" inert>
                <div><ol class="inbox-timeline" role="list" aria-label="${name} progress"></ol>
                  <p class="ai-activity-failure" hidden></p></div>
              </div>
            </section>`).join('')}
          </div>`);
          const details=modal.querySelector('[data-stage-ai-details]');
          details.onclick=event=>{
            const toggle=event.target.closest('.ai-activity-toggle');
            if(toggle)setAIStageExpanded(toggle,toggle.getAttribute('aria-expanded')!=='true');
          };
          updateStageAIDialog(details);
        }
        break;
      }
      case 'issue-activity':if(t){
        const content=renderIssueTimeline(t);
        dialog('Issue history · '+qaId(t.id),`<ol class="inbox-timeline" data-issue-timeline="${t.id}" role="list">${content}</ol>`);
        modal.querySelector('[data-issue-timeline]').dataset.content=content;
      }break;
      case 'activity':if(t)openTicketActivity(t);break;
      case 'retry-codex':
        button.disabled=true;await mutate('/tickets/'+id+'/codex-review/retry',{},'AI analysis queued');break;
      case 'copy-ai':await copyForAI(t,button);break;
      case 'connect-mcp':await openMcpConnections();break;
      case 'copy':await navigator.clipboard.writeText(document.querySelector('#snippet').value);notify('Install snippet copied');break;
      case 'close':postParent({type:'qa-pilot-close'});break;
    }
  } catch(error) {if(!document.querySelector('#action-error'))showError(error.message);button.disabled=false;}
});
function allowedParent(origin) {
  if(!state)return false;
  return origin===location.origin||(embedConfig?.allowed_origins||state.project.allowed_origins||[]).includes(origin);
}
function restoreStandaloneContext() {
  if(embedded||!query.has('report_page'))return;
  // Standalone fallback context is reporter-supplied and uses the project allowlist.
  try {
    const page=new URL(query.get('report_page'));
    if(['http:','https:'].includes(page.protocol)&&!page.username&&!page.password&&allowedParent(page.origin)) {
      page.search='';page.hash='';
      context={page_url:page.toString(),version:String(query.get('report_version')||'').slice(0,100)};
    }else context=null;
  }catch{context=null;}
}
function postParent(message) {
  const origin=query.get('parent_origin');
  if(embedded&&origin&&allowedParent(origin))window.parent.postMessage(message,origin);
}
window.addEventListener('message',event=>{
  if(event.source!==window.parent||!allowedParent(event.origin)||event.data?.type!=='qa-pilot-context')return;
  try {
    const url=new URL(event.data.page_url);
    if(url.origin!==event.origin)return;
    url.search='';url.hash='';
    context={page_url:url.toString(),version:String(event.data.version||'').slice(0,100)};
    if(route==='report')render();
  } catch {}
});
window.addEventListener('hashchange',()=>{
  if(embedded)return;
  const next=workspaceRoute();
  if(next!==route){route=next;render();}
});
function unavailableProject(message) {
  state = null;
  document.body.classList.remove('report-page');
  header.innerHTML = '<a href="'+projectDirectory+'" class="brand">'+brandWordmark+'</a>';
  app.innerHTML = '<section class="panel"><h1>Project unavailable</h1><p>'+esc(message)+'</p><a href="'+projectDirectory+'">Back to projects</a></section>';
}
async function boot() {
  try {
    if (directoryEntry && !query.has('directory')) {location.replace(projectDirectory); return;}
    if (embedded || query.has('report_page')) embedConfig=await api('/embed-config');
    const status=await api('/auth/status');
    if(status.needs_setup){authMode='setup';renderAuth();return;}
    if(directoryEntry) {
      try {await api('/auth/me'); location.replace(projectDirectory);}
      catch(error) {if(error.status===401)renderAuth();else throw error;}
      return;
    }
    try {
      await refresh();
      postParent({type:'qa-pilot-ready'});
    }
    catch(error){if(error.status===401)renderAuth();else throw error;}
  }catch(error){if(error.status===404||error.status===403){unavailableProject(error.message);return;}app.innerHTML='<section class="panel"><h1>Unable to connect</h1><p>'+esc(error.message)+'</p><button onclick="location.reload()">Retry</button></section>';}
}
setInterval(async ()=>{
  if(!state||busy||polling)return;
  if(route!=='inbox'&&!modal.querySelector('[data-stage-ai-details]')?.closest('dialog[open]')&&Date.now()-lastPollAt<5000)return;
  polling=true;
  lastPollAt=Date.now();
  try {
    const previous=JSON.stringify({...state,ai_activity:null,ai_activity_history:null,activityHistoryTicketId:null});
    await refresh(false);
    const changed=previous!==JSON.stringify({...state,ai_activity:null,ai_activity_history:null,activityHistoryTicketId:null});
    if(changed)pendingRender=true;
    if(busy)return;
    const editing=['INPUT','TEXTAREA','SELECT'].includes(document.activeElement?.tagName)||
      document.activeElement?.closest('[data-codex-answer-form], #inbox-approval-filter, #inbox-report-list, .stage-ai-control');
    if(pendingRender&&!editing&&!modal.open&&route!=='setup') {
      render();pendingRender=false;
    } else if(pendingRender&&route==='detail') {
      const panel=document.querySelector('.browser-run-panel');
      if(panel&&!panel.contains(document.activeElement)&&ticket())panel.outerHTML=browserRunPanel(ticket());
    } else if(pendingRender&&route==='inbox') {
      if(changed&&app.querySelector('#inbox-report-list'))updateInboxList();
      const report=state.feedback.find(item=>item.id===selectedFeedback);
      const current=report&&ticket(report.ticket_id);
      if(current)updateInboxCheck(current);
    }
    updateStageAI();
    const timeline=modal.open&&modal.querySelector('[data-issue-timeline]');
    const timelineTicket=timeline&&ticket(Number(timeline.dataset.issueTimeline));
    if(timelineTicket){
      const content=renderIssueTimeline(timelineTicket);
      if(timeline.dataset.content!==content){
        timeline.innerHTML=content;
        timeline.dataset.content=content;
      }
    }
  }catch(error) {
    if(error.status===404||error.status===403){unavailableProject(error.message);return;}
    if(error.status!==401){const banner=document.querySelector('#connection');banner.hidden=false;banner.textContent='Connection interrupted. Updates will resume when the server is available.';}
  }finally{polling=false;}
},1500);
boot();
