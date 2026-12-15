import {secretEye} from './secret-eye.js';

// Keep each provider's draft in its own form controls until the project is saved.
const providers = {
  openai: {label:'OpenAI', url:'https://api.openai.com/v1', model:'gpt-4.1-mini'},
  gemini: {label:'Google Gemini', url:'https://generativelanguage.googleapis.com/v1beta/openai', model:'gemini-3.5-flash-lite'},
  custom: {label:'Custom (OpenAI-compatible)', url:'', model:''},
};

const savedKeyMask='••••••••••••';
const engines = {
  codex: {label:'Codex', description:'Uses Codex on the CheckFixTest AI server'},
  claude: {label:'Claude Code', description:'Uses Claude Code on the CheckFixTest AI server'},
  api: {label:'API provider', description:'Uses a provider and API key'},
};

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

export function aiEngineOptions(settings={}, headingId='') {
  const active=settings.engine || 'codex';
  const heading=headingId?' aria-labelledby="'+esc(headingId)+'"':'';
  const options=Object.entries(engines).map(([id,engine])=>`<label>
    <input type="radio" name="ai_engine" value="${id}" ${id===active?'checked':''}>
    <span><strong>${engine.label}</strong><small>${engine.description}</small></span>
    <small class="ai-engine-active" data-active-engine="${id}" ${id===active?'':'hidden'}>In use</small>
  </label>`).join('');
  return `<fieldset class="ai-engine-options"${heading}>${headingId?'':'<legend>AI engine</legend>'}<div class="ai-engine-choices">${options}</div></fieldset>`;
}

export function aiEngineLabel(engine) {
  return engines[engine]?.label || 'AI';
}

export function aiConnectionFields(settings={}, {compact=false}={}) {
  const active=settings.active_profile || 'off';
  const options=Object.entries(providers).map(([id, preset])=>
    `<option value="${id}" ${id===active?'selected':''}>${preset.label}</option>`).join('');
  const panels=Object.entries(providers).map(([id,preset])=>{
    const saved=settings.profiles?.[id] || {};
    const input=(name,label,value,attrs='',hint='')=>
      `<label class="field editor-field"><span>${label}</span><input name="ai_${id}_${name}" value="${esc(value)}" ${attrs}>${hint&&!compact?'<small>'+hint+'</small>':''}</label>`;
    return `<div class="stack editor-section-body" data-ai-profile="${id}" data-can-reveal="${settings.can_reveal_key === true}" ${id===active?'':'hidden'}>
      ${id==='custom'?input('provider','Provider name',saved.provider,'maxlength="120" placeholder="e.g. Local model server"'):''}
      ${input('model','Model',saved.model || (id===active || saved.has_api_key ? '' : preset.model),'maxlength="300" spellcheck="false" placeholder="Model ID"')}
      ${input('base_url','API base URL',preset.url || saved.base_url,`type="url" maxlength="2000" spellcheck="false" ${preset.url?'data-ai-fixed-url readonly disabled':'placeholder="https://provider.example/v1"'}`,id==='custom'?'Paste the base URL or the full Chat Completions endpoint.':'')}
      <div class="field editor-field"><label for="ai-${id}-key">API key</label>
        <div class="ai-key-control">
          <input id="ai-${id}-key" name="ai_${id}_key" type="password" autocomplete="new-password" spellcheck="false" maxlength="8192" data-ai-key data-has-saved-key="${Boolean(saved.has_api_key)}" value="${saved.has_api_key?savedKeyMask:''}" placeholder="Paste your API key">
          ${secretEye('data-ai-eye','API key')}
        </div>
        ${compact?'<div class="tools" data-remove-key-actions '+(saved.has_api_key?'':'hidden')+'><button type="button" data-remove-api-key>Remove saved key</button></div>':
          '<small>'+(saved.has_api_key?'Clear this field and save to remove the saved key.':'The key is stored on the server for this project.')+'</small>'}
        <span role="status" data-key-status></span></div>
      ${compact?'':'<small class="muted field-note" data-ai-incomplete>To use this API provider, enter its model, base URL and key.</small>'}
    </div>`;
  }).join('');
  return `<label class="field editor-field"><span>API provider</span>
    <select name="ai_active_profile"><option value="off" ${active==='off'?'selected':''}>Select a provider</option>${options}</select></label>
    ${panels}`;
}

function setVisibility(panel, visible) {
  const button=panel.querySelector('[data-ai-eye]');
  button.setAttribute('aria-pressed',String(visible));
  button.title=visible?'Hide API key':'Show API key';
  button.setAttribute('aria-label',button.title);
}

function holdsSavedKey(input) {
  return input.dataset.hasSavedKey==='true' && !input.hasAttribute('data-key-edited');
}

function hideKey(panel) {
  delete panel.dataset.revealRequest;
  const input=panel.querySelector('[data-ai-key]');
  input.type='password';
  if(holdsSavedKey(input))input.value=savedKeyMask;
  panel.querySelector('[data-key-status]').textContent='';
  setVisibility(panel,false);
}

export function hideAIKeys(form) {
  form.querySelectorAll('[data-ai-profile]').forEach(hideKey);
}

export function bindAIKeyVisibility(form, reveal) {
  let sequence=0;
  // The mask represents the whole stored key. The first edit replaces it in full.
  form.addEventListener('beforeinput',event=>{
    const input=event.target;
    if(input.matches('[data-ai-key]') && holdsSavedKey(input) && input.type==='password')input.select();
  });
  form.addEventListener('input',event=>{
    const input=event.target;
    if(!input.matches('[data-ai-key]'))return;
    input.dataset.keyEdited='true';
    const panel=input.closest('[data-ai-profile]');
    if(panel.dataset.revealRequest)hideKey(panel);
    panel.querySelector('[data-key-status]').textContent='';
  });
  form.addEventListener('click',async event=>{
    const button=event.target.closest('[data-ai-eye]');
    if(!button)return;
    const panel=button.closest('[data-ai-profile]');
    if(button.getAttribute('aria-pressed')==='true') {
      hideKey(panel);
      return;
    }
    const id=panel.dataset.aiProfile;
    const input=form.elements.namedItem('ai_'+id+'_key');
    setVisibility(panel,true);
    if(!holdsSavedKey(input)) {
      input.type='text';
      return;
    }
    const request=String(++sequence);
    panel.dataset.revealRequest=request;
    const status=panel.querySelector('[data-key-status]');
    status.textContent='Loading saved key…';
    try {
      const result=await reveal(id);
      if(!panel.isConnected || panel.dataset.revealRequest!==request)return;
      if(!holdsSavedKey(input) || panel.closest('[hidden]')) {
        hideKey(panel);
        return;
      }
      delete panel.dataset.revealRequest;
      input.value=result.api_key;
      input.type='text';
      status.textContent='';
    } catch {
      if(panel.dataset.revealRequest!==request)return;
      hideKey(panel);
      status.textContent='Could not show the saved key.';
    }
  });
}

export function syncAIConnection(form) {
  const active=form.elements.ai_active_profile.value;
  const providerFields=form.querySelector('[data-ai-provider-fields]');
  providerFields.hidden=form.elements.ai_engine.value!=='api';
  for(const panel of form.querySelectorAll('[data-ai-profile]')) {
    const id=panel.dataset.aiProfile;
    panel.hidden=id!==active || providerFields.hidden;
    for(const input of panel.querySelectorAll('input')) input.disabled=panel.hidden || input.hasAttribute('data-ai-fixed-url');
    const field=name=>form.elements.namedItem('ai_'+id+'_'+name);
    if(panel.hidden)hideKey(panel);
    const key=field('key');
    const eye=panel.querySelector('[data-ai-eye]');
    const restricted=holdsSavedKey(key) && panel.dataset.canReveal!=='true';
    eye.disabled=panel.hidden || restricted;
    eye.title=restricted?'Administrator access is required to view the saved key.':eye.getAttribute('aria-label');
    const hasKey=holdsSavedKey(key) || Boolean(key.value.trim());
    const incomplete=panel.querySelector('[data-ai-incomplete]');
    if(incomplete)incomplete.hidden=Boolean(hasKey && field('model').value.trim() && field('base_url').value.trim());
  }
}

export function collectAIConnection(form, version) {
  const active=form.elements.ai_active_profile.value;
  const profiles={};
  for(const [id,preset] of Object.entries(providers)) {
    const field=name=>form.elements.namedItem('ai_'+id+'_'+name);
    const input=field('key');
    const key=holdsSavedKey(input)?'':input.value.trim();
    const clear=input.dataset.hasSavedKey==='true' && !holdsSavedKey(input) && !key;
    const dirty=['model','base_url','provider'].some(name=>{
      const input=field(name);
      return input && input.value!==input.defaultValue;
    });
    if(id!==active && !dirty && !key && !clear)continue;
    const profile={provider:field('provider')?.value.trim() || preset.label, base_url:field('base_url').value.trim(), model:field('model').value.trim()};
    if(clear)profile.clear_api_key=true;
    else if(key)profile.api_key=key;
    profiles[id]=profile;
  }
  return {version,engine:form.elements.ai_engine.value,active_profile:active,profiles};
}


export function applySavedAIProfiles(form, settings, submitted) {
  for(const panel of form.querySelectorAll('[data-ai-profile]')) {
    const id=panel.dataset.aiProfile;
    const saved=settings.profiles[id];
    const edit=submitted.profiles[id] || {};
    const input=panel.querySelector('[data-ai-key]');
    const keyIsDraft=input.hasAttribute('data-key-edited') && input.value.trim()!==(edit.api_key||'');
    input.dataset.hasSavedKey=String(saved.has_api_key);
    if(!keyIsDraft) {
      delete input.dataset.keyEdited;
      input.value=saved.has_api_key?savedKeyMask:'';
      hideKey(panel);
    }
    panel.querySelector('[data-remove-key-actions]').hidden=!saved.has_api_key;
    for(const name of ['provider','base_url','model']) {
      const field=form.elements.namedItem('ai_'+id+'_'+name);
      if(field && edit[name]!==undefined && field.value.trim()===edit[name])field.value=saved[name];
    }
  }
  syncAIConnection(form);
}
