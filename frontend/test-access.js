function escapeAttribute(value) {
  return String(value || '').replace(/[&<>"']/g, char => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[char]));
}

export function testAccessFields(settings) {
  const active=settings.auth_mode==='form';
  return `<label class="field editor-field">Test website URL (optional)
    <input type="url" name="test_website_url" maxlength="2000" placeholder="http://127.0.0.1:5173/" value="${escapeAttribute(settings.test_website_url)}">
    <small>Leave blank to let CheckFixTest AI find the test website from the project.</small>
    </label>
    <label class="check-field"><input type="checkbox" name="allow_writes" ${settings.allow_writes?'checked':''}> Allow changes to test data</label>
    <small>Allow browser checks to submit forms and update test records.</small>
    <label class="field editor-field" data-isolated-test-origin ${settings.allow_writes?'':'hidden'}>
      <span>Isolated test site origin <small>(optional)</small></span>
      <input type="url" name="isolated_test_origin" maxlength="2000" placeholder="https://test.example.com" value="${escapeAttribute(settings.isolated_test_origin)}" ${settings.allow_writes?'':'disabled'}>
      <small>Saving this exact origin confirms that test transactions here affect isolated test records only.</small>
    </label>
    <details class="browser-advanced advanced"><summary data-test-account-summary="primary">Test account (optional)${active&&settings.has_credentials?' · Saved':''}</summary>
    <div class="stack advanced-body">
      <label class="field editor-field">Login page<input type="url" name="login_url" maxlength="2000" placeholder="https://example.com/login" value="${escapeAttribute(active?settings.login_url:'')}"></label>
      <small>The saved credentials can only be used on the login website you enter here.</small>
      <div class="settings-pair field-pair">
        <label class="field editor-field">Test username<input name="username" autocomplete="off" spellcheck="false" maxlength="1000"></label>
        <label class="field editor-field">Test password<input name="password" type="password" autocomplete="new-password" maxlength="4000"></label>
      </div>
      ${settings.has_credentials?`<small>Leave both credentials blank to keep the saved login.</small><label class="check-field"><input type="checkbox" name="clear_credentials"> ${settings.has_alternate_credentials?'Remove both saved test accounts':'Remove saved test login'}</label>`:''}
      <details class="browser-advanced"><summary data-test-account-summary="alternate">Alternate test account (optional)${settings.has_alternate_credentials?' · Saved':''}</summary>
        <div class="stack advanced-body">
          <small>Use a separate approved test account on the same login website to compare account conditions.</small>
          <label class="field editor-field">Account label<input name="alternate_label" maxlength="80" placeholder="No active membership" value="${escapeAttribute(settings.alternate_label)}"></label>
          <div class="settings-pair field-pair">
            <label class="field editor-field">Alternate username<input name="alternate_username" autocomplete="off" spellcheck="false" maxlength="1000"></label>
            <label class="field editor-field">Alternate password<input name="alternate_password" type="password" autocomplete="new-password" maxlength="4000"></label>
          </div>
          ${settings.has_alternate_credentials?'<small>Leave both credentials blank to keep the saved account.</small><label class="check-field"><input type="checkbox" name="clear_alternate_credentials"> Remove alternate test account</label>':''}
        </div>
      </details>
    </div></details>`;
}

export function syncTestAccount(form, settings) {
  const {login_url, username, password, clear_credentials, allow_writes, isolated_test_origin,
    alternate_label, alternate_username, alternate_password, clear_alternate_credentials}=form.elements;
  const remove=Boolean(clear_credentials?.checked);
  const useLogin=Boolean(login_url.value.trim() || username.value || password.value || settings.auth_mode==='form');
  let sameOrigin=false;
  try { sameOrigin=new URL(login_url.value).origin===new URL(settings.login_url).origin; } catch {}
  const needsCredentials=useLogin && !(settings.has_credentials && sameOrigin && settings.auth_mode==='form');
  for(const input of [login_url, username, password]) input.disabled=remove;
  login_url.required=useLogin && !remove;
  username.required=password.required=needsCredentials && !remove;
  const removeAlternate=Boolean(clear_alternate_credentials?.checked);
  const alternateDisabled=remove || removeAlternate || !useLogin;
  const needAlternatePair=Boolean(alternate_username.value || alternate_password.value ||
    (settings.has_alternate_credentials && !sameOrigin));
  for(const input of [alternate_label, alternate_username, alternate_password])input.disabled=alternateDisabled;
  alternate_username.required=alternate_password.required=needAlternatePair && !alternateDisabled;
  if(clear_alternate_credentials)clear_alternate_credentials.disabled=remove;
  isolated_test_origin.disabled=!allow_writes.checked;
  isolated_test_origin.closest('[data-isolated-test-origin]').hidden=!allow_writes.checked;
}

export function collectTestAccess(form, settings) {
  const {test_website_url, login_url, username, password, allow_writes, clear_credentials, isolated_test_origin,
    alternate_label, alternate_username, alternate_password, clear_alternate_credentials}=form.elements;
  const remove=Boolean(clear_credentials?.checked);
  const login=login_url.value.trim();
  const body={version:settings.version||1, enabled:true, allow_writes:allow_writes.checked,
    test_website_url:test_website_url.value.trim(),
    isolated_test_origin:allow_writes.checked?isolated_test_origin.value.trim():'',
    auth_mode:!remove && (login || username.value || password.value || settings.auth_mode==='form')?'form':'none',
    login_url:remove?'':(login || settings.login_url || '')};
  // Keep existing replay limits and custom login selectors when editing access.
  for(const key of ['auto_reproduce','max_steps','timeout_seconds','username_selector','password_selector','submit_selector','login_success_text']) {
    if(settings[key]!==undefined) body[key]=settings[key];
  }
  if(remove) body.clear_credentials=true;
  else {
    if(username.value) body.username=username.value;
    if(password.value) body.password=password.value;
    if(clear_alternate_credentials?.checked)body.clear_alternate_credentials=true;
    else if(body.auth_mode==='form') {
      body.alternate_label=alternate_label.value.trim();
      if(alternate_username.value)body.alternate_username=alternate_username.value;
      if(alternate_password.value)body.alternate_password=alternate_password.value;
    }
  }
  return body;
}
