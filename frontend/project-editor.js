import {deliveryFields,collectDelivery,syncDelivery,bindTrelloPicker,bindReportSecrets,hideReportSecrets} from './report-connections.js';
import {testAccessFields,syncTestAccount,collectTestAccess} from './test-access.js';
import {aiEngineOptions, aiConnectionFields, bindAIKeyVisibility, collectAIConnection, hideAIKeys, syncAIConnection} from './ai-connection.js?v=checkfixtest-brand';

const sections = [
  ['details', 'Project details'],
  ['connections', 'Report connections'],
  ['ai', 'AI connection'],
  ['team', 'Team access'],
];

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function field(name,label,value='',attributes='',hint='') {
  return '<label class="editor-field"><span>'+label+'</span><input name="'+name+'" value="'+esc(value)+'" '+attributes+'>'+(hint?'<small>'+hint+'</small>':'')+'</label>';
}
function area(name,label,values,hint,placeholder='') {
  return '<label class="editor-field"><span>'+label+'</span><textarea name="'+name+'" rows="3" placeholder="'+esc(placeholder)+'">'+esc((values||[]).join('\n'))+'</textarea><small>'+hint+'</small></label>';
}
function section(key,title,description,content) {
  return '<section class="editor-section" id="settings-'+key+'" aria-labelledby="heading-'+key+'"><div class="editor-section-head"><h2 id="heading-'+key+'">'+title+'</h2><p>'+description+'</p></div><div class="editor-section-body">'+content+'</div></section>';
}
function identityFields(s) {
  return '<div class="field-pair">'+field('name','Project name <em>Required</em>',s.name,'required maxlength="100" autocomplete="off" placeholder="e.g. Member Hub"')+
    field('subject','Subject',s.subject,'maxlength="160" placeholder="e.g. Membership website"')+'</div>';
}
function detailsView(s,id) {
  return section('details','Project details','Identify this project in the directory.',
    identityFields(s)+area('rules','Project rules',s.rules,'Write one requirement per line.')+widgetView(s,id));
}
function widgetView(s,id) {
  const snippet = '<script src="'+location.origin+'/widget.js" data-project-id="'+id+'" data-version="1.0" defer></'+'script>';
  const installation = '<div class="snippet"><div><b>Installation code</b><button type="button" data-copy>Copy code</button></div><textarea name="snippet" aria-label="Widget installation code" readonly rows="3">'+esc(snippet)+'</textarea></div>';
  return '<h3>Report issue widget</h3>'+installation+'<details class="advanced"><summary>Advanced widget settings</summary><div class="advanced-body">'+
    area('embed_origins','Allowed embed origins',s.allowed_origins,'Enter each website that can embed this widget on a separate line.','https://staff.example.com')+'</div></details>';
}
function aiView(ai,settings,id) {
  return section('ai','AI connection','Choose how CheckFixTest AI analyzes reports.',
    aiEngineOptions(ai)+'<div class="editor-section-body" data-ai-provider-fields>'+aiConnectionFields(ai)+'</div>'+
    '<details class="advanced editor-browser-access"><summary>Browser access and test login</summary><div class="advanced-body">'+testAccessFields(settings)+'</div></details>'+
    '<a href="/?project_id='+Number(id)+'&amp;setup_section=ai#setup">Connect external AI tools in Project setup</a>');
}
function teamView(s) {
  const byUser = new Map((s.members||[]).map(m=>[Number(m.user_id),m.role]));
  const rows = (s.users||[]).map(u=>{
    const id=Number(u.id);
    const name=esc(u.name || u.email);
    const role=byUser.get(id)||'';
    const choices=[['','No access'],['customer','Customer'],['staff','Staff'],['admin','Project admin']];
    const access = u.role==='admin' ? '<span class="admin-role">Workspace admin</span>' :
      '<select aria-label="Project role for '+name+'" data-member="'+id+'">'+choices.map(([value,label])=>'<option value="'+value+'" '+(value===role?'selected':'')+'>'+label+'</option>').join('')+'</select>';
    return '<div class="member"><div><strong>'+name+'</strong><small>'+esc(u.email)+'</small></div>'+access+'</div>';
  }).join('');
  return section('team','Team access','Choose who can open this project and what they can do.',
    '<div class="member-list">'+(rows||'<p class="field-note">No accounts available.</p>')+'</div>');
}
function lines(value) {
  return value.split('\n').map(part=>part.trim()).filter(Boolean);
}
function collect(form,s) {
  const el = name=>form.elements.namedItem(name);
  const value = name=>el(name).value.trim();
  const ai = collectAIConnection(form,s.ai?.version||1);
  const browser=collectTestAccess(form,s.browser_settings||{});
  const members=[...form.querySelectorAll('[data-member]')].filter(select=>select.value).map(select=>({user_id:Number(select.dataset.member),role:select.value}));
  return {name:value('name'),subject:value('subject'),website:s.website||'',version:s.version||1,
    allowed_origins:lines(value('embed_origins')),rules:lines(value('rules')),delivery:collectDelivery(form,s.delivery),ai,browser_settings:browser,members};
}

function bindProjectSubmit(form,makePayload,save) {
  const name=form.elements.namedItem('name');
  const submit=form.querySelector('[type="submit"]');
  const errorBox=form.querySelector('[role="alert"]');
  name.addEventListener('input',()=>name.setCustomValidity(''));
  form.addEventListener('submit',async event=>{
    event.preventDefault();
    if(form.getAttribute('aria-busy')==='true') return;
    if(!name.value.trim()) {
      name.setCustomValidity('Enter a project name.');
      name.reportValidity();
      return;
    }
    const label=submit.textContent;
    submit.disabled=true; submit.textContent='Saving…'; form.setAttribute('aria-busy','true'); errorBox.hidden=true;
    try {await save(makePayload());}
    catch(error) {
      let message=error.message;
      for(const input of form.querySelectorAll('input[type="password"],input[name="username"]')) {
        const secret=input.value;
        if(secret) message=message.split(secret).join('[redacted]');
      }
      const stale=error.status===409 && /changed|version|reload/i.test(message);
      errorBox.textContent=message+(stale?' Your changes are still here. Reopen the editor to load the current settings.':'');
      submit.disabled=false; submit.textContent=label; form.removeAttribute('aria-busy');
      errorBox.hidden=false;
    }
  });
}

function showProjectCreator(main,save) {
  main.innerHTML=`<div class="editor-heading project-create-heading">
    <h1 id="create-project-title" tabindex="-1">New project</h1>
    <p>Name your project. Next, you can choose a source folder and what AI can access, or skip setup.</p>
  </div>
  <form class="editor-section project-create-form" id="project-editor" aria-labelledby="create-project-title" autocomplete="off">
    ${identityFields({})}
    <p role="alert" class="error" hidden></p>
    <div class="editor-actions"><a href="#projects">Cancel</a><button class="primary" type="submit">Create project</button></div>
  </form>`;
  const form=main.querySelector('form');
  bindProjectSubmit(form,()=>({
    name:form.elements.namedItem('name').value.trim(),
    subject:form.elements.namedItem('subject').value.trim()
  }),save);
  main.querySelector('#create-project-title').focus({preventScroll:true});
}

export function showProjectEditor(main, settings, id, save, loadTrello, revealAIKey, revealReportCredential) {
  if(!id)return showProjectCreator(main,save);
  main.innerHTML='<div class="editor-heading"><h1>Edit project</h1><p>'+esc(settings.name)+'</p></div>'+
    '<div class="editor-layout"><nav class="section-nav" aria-label="Setup sections">'+sections.map(([key,label])=>'<button type="button" data-section="'+key+'">'+label+'</button>').join('')+'</nav>'+
    '<form class="project-form" id="project-editor" autocomplete="off">'+detailsView(settings,id)+
    section('connections','Report connections','Choose where new reports are sent.',
      deliveryFields(settings.delivery)+'<a href="/?project_id='+Number(id)+'&amp;setup_section=connections#setup">Manage incoming API keys and delivery history</a>')+aiView(settings.ai||{},settings.browser_settings||{},id)+teamView(settings)+
    '<div class="editor-save"><p role="alert" class="error" hidden></p><div class="editor-actions"><a href="#projects">Cancel</a><button class="primary" type="submit">Save changes</button></div></div></form></div>';
  const form = main.querySelector('form');
  bindTrelloPicker(form,loadTrello);
  bindReportSecrets(form,revealReportCredential);
  bindAIKeyVisibility(form,revealAIKey);
  const nav = main.querySelector('.section-nav');
  const initial=collect(form,settings);
  const cleanups = new AbortController();

  function syncConditions() {
    syncDelivery(form);
    syncTestAccount(form,settings.browser_settings||{});
    syncAIConnection(form);
  }
  function highlightSection() {
    const threshold=window.innerWidth <= 760 ? nav.getBoundingClientRect().bottom+18 : 110;
    const cards=[...form.querySelectorAll('.editor-section')];
    const active=cards.filter(card=>card.getBoundingClientRect().top<=threshold).pop()||cards[0];
    for(const button of nav.querySelectorAll('button')) {
      if('settings-'+button.dataset.section===active.id) button.setAttribute('aria-current','location');
      else button.removeAttribute('aria-current');
    }
  }
  syncConditions(); highlightSection();
  window.addEventListener('scroll',highlightSection,{passive:true,signal:cleanups.signal});
  nav.addEventListener('click',event=>{
    const section=event.target.closest('[data-section]');
    if(section) {
      if(section.dataset.section!=='ai')hideAIKeys(form);
      const card=main.querySelector('#settings-'+section.dataset.section);
      card.scrollIntoView({block:'start'});
      const heading=card.querySelector('h2');
      heading.tabIndex=-1; heading.focus({preventScroll:true});
    }
  });
  form.addEventListener('change',syncConditions);
  form.addEventListener('input',event=>{
    if(event.target.closest('.advanced-body'))syncTestAccount(form,settings.browser_settings||{});
    if(event.target.closest('[data-ai-profile]'))syncAIConnection(form);
  });
  form.addEventListener('invalid',event=>{
    for(let disclosure=event.target.closest('details');disclosure;disclosure=disclosure.parentElement.closest('details')) {
      disclosure.open=true;
    }
  },true);
  form.querySelector('[data-copy]')?.addEventListener('click',async event=>{
    const button=event.currentTarget, snippet=form.elements.snippet;
    try {
      await navigator.clipboard.writeText(snippet.value);
      button.textContent='Copied';
      setTimeout(()=>{button.textContent='Copy code';},1800);
    } catch {snippet.focus();snippet.select();}
  });
  bindProjectSubmit(form,()=>{
    hideAIKeys(form);
    hideReportSecrets(form);
    const payload=collect(form,settings);
    // Keep unchanged configuration untouched, including inherited credentials.
    for(const key of ['ai','browser_settings','members','delivery']) if(JSON.stringify(initial[key])===JSON.stringify(payload[key])) delete payload[key];
    return payload;
  },save);
  return ()=>cleanups.abort();
}
