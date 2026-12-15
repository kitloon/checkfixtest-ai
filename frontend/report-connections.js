import {secretEye} from './secret-eye.js';

const destinations = {off:'Off',trello:'Trello',webhook:'Custom API (JSON webhook)'};
const secretLabels = {trello_key:'Trello API key',trello_token:'Trello token',webhook_token:'bearer token'};
const revealRequests = new WeakMap();

function esc(value) {
  return String(value??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
}

function field(name,label,value,options='') {
  return `<label class="field editor-field"><span>${label}</span><input name="delivery_${name}" value="${esc(value)}" ${options}></label>`;
}
function secret(name,label,saved) {
  const remove=saved && name==='webhook_token'?`<label><input type="checkbox" name="delivery_clear_${name}"> Remove saved bearer token</label>`:'';
  return `<div class="field editor-field" data-report-secret="${name}" data-secret-label="${label}">
    <label for="delivery-${name}">${label}</label>
    <div class="ai-key-control">
      <input id="delivery-${name}" name="delivery_${name}" type="password" maxlength="8192" autocomplete="new-password" spellcheck="false"
        placeholder="${saved?'••••••••••••':'Enter '+label.toLowerCase()}">
      ${saved?`<input data-saved-credential aria-label="Saved ${label}" type="text" readonly autocomplete="off" spellcheck="false" hidden>`:''}
      ${secretEye('data-report-eye',label)}
    </div>
    <small role="status" data-key-status></small>
  </div>`+remove;
}

function updateEye(control, shown) {
  const button=control.querySelector('[data-report-eye]');
  const label=(shown?'Hide ':'Show ')+control.dataset.secretLabel;
  button.setAttribute('aria-pressed',String(shown));
  button.setAttribute('aria-label',label);
  button.title=label;
}

function hideSecret(control) {
  revealRequests.delete(control);
  const input=control.querySelector('input');
  input.type='password';
  input.hidden=false;
  const saved=control.querySelector('[data-saved-credential]');
  if(saved) {
    saved.value='';
    saved.hidden=true;
  }
  control.querySelector('[data-key-status]').textContent='';
  updateEye(control,false);
}

export function hideReportSecrets(container) {
  container.querySelectorAll('[data-report-secret]').forEach(hideSecret);
}

export function bindReportSecrets(container, reveal) {
  container.addEventListener('click',async event=>{
    const button=event.target.closest('[data-report-eye]');
    if(!button)return;
    const control=button.closest('[data-report-secret]');
    if(button.getAttribute('aria-pressed')==='true') {
      hideSecret(control);
      return;
    }
    const input=control.querySelector('input');
    const saved=control.querySelector('[data-saved-credential]');
    updateEye(control,true);
    if(input.value || !saved) {
      input.type='text';
      return;
    }
    const request={};
    revealRequests.set(control,request);
    const status=control.querySelector('[data-key-status]');
    status.textContent='Loading saved credential…';
    try {
      const {value}=await reveal(control.dataset.reportSecret);
      if(!control.isConnected || revealRequests.get(control)!==request)return;
      revealRequests.delete(control);
      if(input.value || input.disabled || control.closest('[hidden], details:not([open])')) {
        hideSecret(control);
        return;
      }
      saved.value=value;
      saved.hidden=false;
      input.hidden=true;
      status.textContent='';
    } catch {
      if(revealRequests.get(control)!==request)return;
      revealRequests.delete(control);
      updateEye(control,false);
      status.textContent='Could not show the saved credential.';
    }
  });
  container.addEventListener('toggle',event=>{
    if(event.target.matches('details:not([open])'))hideReportSecrets(event.target);
  },true);
}
function trelloFields(s) {
  const boardOption=s.trello_board_id?selectedOption(s.trello_board_id,s.trello_board_name||s.trello_board_id):'';
  const listOption=s.trello_list_id?selectedOption(s.trello_list_id,s.trello_list_name||s.trello_list_id):'';
  return `<div class="field editor-field">
      <label for="delivery-trello-board">Trello board</label>
      <div class="trello-board-row">
        <select id="delivery-trello-board" name="delivery_trello_board" disabled>
          <option value="">Choose a board</option>${boardOption}
        </select>
        <button type="button" data-trello-load aria-label="Load boards" title="Load or refresh Trello boards">
          <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
            <path d="M20 4v5h-5 M4 20v-5h5 M20 9a8.5 8.5 0 0 0-14-3 M4 15a8.5 8.5 0 0 0 14 3"/>
          </svg>
        </button>
      </div>
    </div>
    <label class="field editor-field"><span>Trello list</span><select name="delivery_trello_list" disabled>
      <option value="">Choose a list</option>${listOption}</select></label>
    <small role="status" aria-live="polite" data-trello-status></small>
    <details><summary>Enter a list ID manually</summary>
      ${field('trello_list_id','Trello list ID',s.trello_list_id,'spellcheck="false" maxlength="24"')}
    </details>`;
}
function selectedOption(id,name) {
  return `<option value="${esc(id)}" selected>${esc(name)}</option>`;
}
export function deliveryFields(s={}, icon) {
  const saved=Object.entries(secretLabels).filter(([name])=>s['has_'+name]);
  const outgoing=`<div class="stack editor-section-body" data-delivery-fields>
    <label class="field editor-field"><span>Send new reports to</span><select name="delivery_mode">${Object.entries(destinations).map(([id,label])=>
      `<option value="${id}" ${id===s.mode?'selected':''}>${label}</option>`).join('')}</select></label>
    <div class="stack editor-section-body" data-destination="trello">
      ${trelloFields(s)}
    </div>
    <div class="stack editor-section-body" data-destination="webhook">
      ${field('webhook_url','HTTPS endpoint',s.webhook_url,'type="url" placeholder="https://example.com/feedback"')}
      ${secret('webhook_token','Bearer token',s.has_webhook_token)}
      <small>CheckFixTest AI sends a JSON POST for each new report. The bearer token is optional.</small>
    </div>
    ${saved.length?`<details data-destination="off"><summary>Manage saved credentials</summary>
      ${saved.map(([name,label])=>`<label class="block"><input type="checkbox" name="delivery_forget_${name}"> Remove saved ${label}</label>`).join('')}
    </details>`:''}
  </div>`;
  const credentials=`<div class="stack editor-section-body">
    ${secret('trello_key','Trello API key',s.has_trello_key)}
    ${secret('trello_token','Trello token',s.has_trello_token)}
    <small>Use a Trello token with read and write access to the destination board.</small>
  </div>`;
  if(icon) {
    return `<section class="setup-group">
      <h3>${icon('outgoing')}Outgoing reports</h3>${outgoing}
    </section>
    <section class="setup-group" data-destination="trello">
      <h3>${icon('access')}Trello credentials</h3>${credentials}
    </section>`;
  }
  return outgoing+`<section class="trello-credentials stack" data-destination="trello">
    <h3>Trello credentials</h3>${credentials}
  </section>`;
}

export function bindTrelloPicker(form,load) {
  const board=form.elements.delivery_trello_board;
  const list=form.elements.delivery_trello_list;
  const manual=form.elements.delivery_trello_list_id;
  const group=board.closest('[data-destination]');
  const status=group.querySelector('[data-trello-status]');
  const button=group.querySelector('[data-trello-load]');
  let revision=0;

  function options(select,placeholder,items,selected='') {
    select.replaceChildren(new Option(placeholder,''));
    for(const item of items)select.add(new Option(item.name,item.id,false,item.id===selected));
    select.disabled=!items.length;
  }
  function credentials() {
    const data={};
    for(const key of ['trello_key','trello_token']) {
      const value=form.elements['delivery_'+key].value.trim();
      if(value)data[key]=value;
    }
    return data;
  }
  async function loadLists(boardId,listId='') {
    const current=++revision;
    options(list,'Choose a list',[]);
    status.textContent='Loading lists…';
    try {
      const {lists}=await load({...credentials(),board_id:boardId});
      if(current!==revision)return;
      options(list,'Choose a list',lists,listId);
      if(listId && !list.value) {
        status.textContent='The saved list is unavailable. Choose a new list to change the destination.';
      } else {
        status.textContent=lists.length?'':'This board has no open lists.';
      }
    } catch(error) {
      if(current===revision)status.textContent=error.message;
    }
  }
  button.onclick=async ()=>{
    const current=++revision;
    const boardId=board.value,listId=manual.value.trim();
    board.disabled=true;
    list.disabled=true;
    button.disabled=true;
    status.textContent='Loading boards…';
    try {
      const {boards}=await load(credentials());
      if(current!==revision)return;
      options(board,'Choose a board',boards,boardId);
      let selectedBoard=board.value;
      if(!boardId && listId && boards.length) {
        try {
          const saved=await load({...credentials(),list_id:listId});
          if(current!==revision)return;
          board.value=saved.board_id;
          selectedBoard=board.value;
        } catch {
          if(current!==revision)return;
        }
      }
      if(selectedBoard) {
        await loadLists(selectedBoard,listId);
      } else {
        status.textContent=boards.length?'Choose the board that should receive reports.':'This account has no open boards.';
      }
    } catch(error) {
      if(current===revision)status.textContent=error.message;
    } finally {
      if(button.isConnected)button.disabled=false;
    }
  };
  board.onchange=()=>{
    manual.value='';
    if(board.value)loadLists(board.value);
    else {
      revision++;
      options(list,'Choose a list',[]);
      status.textContent='';
    }
  };
  list.onchange=()=>{manual.value=list.value;status.textContent='';};
  manual.oninput=()=>{
    revision++;
    board.value='';
    options(list,'Choose a list',[]);
    status.textContent='';
  };
  for(const key of ['trello_key','trello_token']) {
    form.elements['delivery_'+key].oninput=()=>{
      revision++;
      manual.value='';
      options(board,'Choose a board',[]);
      options(list,'Choose a list',[]);
      status.textContent='Use the refresh icon next to Trello board to load boards, or enter a list ID.';
    };
  }
}
export function syncDelivery(form) {
  const mode=form.elements.delivery_mode.value;
  for(const group of form.querySelectorAll('[data-destination]')){
    group.hidden=group.dataset.destination!==mode;
    for(const input of group.querySelectorAll('input'))input.disabled=group.hidden;
    if(group.hidden)hideReportSecrets(group);
  }
  for(const name of Object.keys(secretLabels)){
    const field=form.elements['delivery_'+name];
    const control=field.closest('[data-report-secret]');
    if(form.elements['delivery_clear_'+name]?.checked) {
      field.disabled=true;
      hideSecret(control);
    }
    control.querySelector('[data-report-eye]').disabled=field.disabled;
  }
}
export function collectDelivery(form,s={}) {
  const el=name=>form.elements['delivery_'+name];
  const mode=el('mode').value;
  const data={version:s.version||1,mode};
  if(mode==='trello'){
    data.trello_list_id=el('trello_list_id').value.trim();
    const board=el('trello_board'),list=el('trello_list');
    if(board.value && list.value && list.value===data.trello_list_id) {
      data.trello_board_id=board.value;
      data.trello_board_name=board.selectedOptions[0].text;
      data.trello_list_name=list.selectedOptions[0].text;
    }
  }
  if(mode==='webhook')data.webhook_url=el('webhook_url').value.trim();
  for(const name of Object.keys(secretLabels)){
    if(mode==='off' && el('forget_'+name)?.checked)data['clear_'+name]=true;
    if(!name.startsWith(mode+'_'))continue;
    if(el('clear_'+name)?.checked)data['clear_'+name]=true;
    else if(el(name).value)data[name]=el(name).value.trim();
  }
  return data;
}

function recentDeliveries(items,formatDate) {
  if(!items?.length)return '<p class="muted">No deliveries yet.</p>';
  return `<ul class="delivery-log">${items.map(item=>`<li>
    <div class="row between"><strong>FB-${Number(item.feedback_id)} · ${esc(destinations[item.mode])}</strong><span>${esc(item.status)}</span></div>
    <small>${esc(formatDate(item.updated_at))}</small>${item.error?`<p>${esc(item.error)}</p>`:''}
    ${item.retryable?`<button type="button" data-retry-delivery="${Number(item.id)}">Retry delivery</button>`:''}
  </li>`).join('')}</ul>`;
}

export async function mountConnections(panel,pid,api,formatDate,icon) {
  if(panel.dataset.loaded)return;
  panel.dataset.loaded='true';
  const body=panel.querySelector('[data-connections-body]');
  try {
    const settings=await api('/report-connections');
    if(!panel.isConnected)return;
    body.innerHTML=`<div class="stack connection-sections">
      <form class="stack" data-outgoing></form>
      <section class="setup-group">
        <h3>${icon('history')}Delivery history</h3>
        <details><summary>Recent deliveries</summary><div data-delivery-list></div><button type="button" data-update-log>Refresh deliveries</button><p role="status" data-history-result></p></details>
      </section>
      <section class="setup-group">
        <h3>${icon('incoming')}Incoming reports</h3>
        <div class="stack">
          <p class="muted">Give an external system a submit-only key to create feedback in this project.</p>
          <label class="field">POST endpoint<input readonly value="${esc(location.origin+'/api/incoming/'+pid+'/reports')}"></label>
          <details><summary>Request format</summary><pre>Authorization: Bearer YOUR_PROJECT_KEY
Content-Type: application/json

{"external_id":"CRM-123","description":"Login fails","expected":"Dashboard opens"}</pre>
          <small>Reuse the external ID when retrying the same report. Imported reports appear in Inbox and Board and are excluded from outgoing deliveries and automatic browser checks.</small></details>
          <div class="row" data-intake></div>
          <div data-key-output></div><p role="status" data-intake-result></p>
        </div>
      </section>
    </div>`;
    const form=body.querySelector('[data-outgoing]');
    bindReportSecrets(body,name=>api('/report-connections/credentials/'+name+'/reveal',{method:'POST',headers:{'X-Project-ID':pid}}));
    function showDelivery(){
      form.innerHTML=deliveryFields(settings.delivery,icon)+
        '<div class="setup-save connection-save"><p role="status" data-outgoing-result></p><button class="primary" type="submit">Save destination</button></div>';
      syncDelivery(form);
      bindTrelloPicker(form,body=>api('/report-connections/trello-destinations',{method:'POST',body}));
    }
    function showIntake(){
      body.querySelector('[data-intake]').innerHTML=settings.intake.enabled?
        '<span>Intake key active</span> <button type="button" data-key="revoke">Revoke key</button>':
        '<button type="button" data-key="issue">Create intake key</button>';
    }
    function showLog(){
      body.querySelector('[data-delivery-list]').innerHTML=recentDeliveries(settings.delivery.recent,formatDate);
    }
    async function refreshLog(){
      const current=await api('/report-connections');
      settings.delivery.recent=current.delivery.recent;
      showLog();
    }
    showDelivery();showIntake();showLog();
    form.onchange=()=>syncDelivery(form);
    form.onsubmit=async event=>{
      event.preventDefault();
      const button=form.querySelector('[type="submit"]');if(button.disabled)return;
      hideReportSecrets(form);
      button.disabled=true;
      try {
        settings.delivery=await api('/report-connections',{method:'PUT',body:collectDelivery(form,settings.delivery)});
        showDelivery();
        showLog();
        form.querySelector('[type="submit"]').focus();
        form.querySelector('[data-outgoing-result]').textContent='Destination saved.';
      }catch(error){form.querySelector('[data-outgoing-result]').textContent=error.message;}
      finally{button.disabled=false;}
    };
    body.onclick=async event=>{
      const button=event.target.closest('[data-key],[data-retry-delivery],[data-update-log]');
      if(!button||button.disabled)return;
      const result=body.querySelector(button.dataset.key?'[data-intake-result]':'[data-history-result]');
      button.disabled=true;result.textContent='';
      try{
        if(button.dataset.key){
          const version=settings.intake.version;
          const revoke=button.dataset.key==='revoke';
          settings.intake=await api('/report-connections/intake-key'+(revoke?'?version='+version:''),revoke?{method:'DELETE'}:{method:'POST',body:{version}});
          showIntake();
          const output=body.querySelector('[data-key-output]');
          output.replaceChildren();
          if(!revoke){
            output.innerHTML=`<div class="field" data-report-secret data-secret-label="new intake key">
              <label for="new-intake-key">New intake key</label>
              <div class="ai-key-control"><input id="new-intake-key" type="password" readonly autocomplete="off">
                ${secretEye('data-report-eye','new intake key')}</div>
              <small>Copy this key now. It is shown only after creation.</small>
              <small role="status" data-key-status></small></div>`;
            output.querySelector('input').value=settings.intake.token;
            delete settings.intake.token;
          }
          result.textContent=revoke?'Intake key revoked.':'Key created. Store it with the external system.';
        }else{
          if(button.dataset.retryDelivery)await api('/report-deliveries/'+button.dataset.retryDelivery+'/retry',{method:'POST'});
          await refreshLog();
        }
      }catch(error){result.textContent=error.message;}
      finally{button.disabled=false;}
    };
  }catch(error){
    body.textContent=error.message;
    delete panel.dataset.loaded;
  }
}
