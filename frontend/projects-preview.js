import {showProjectEditor} from './project-editor.js?v=checkfixtest-brand';

const main = document.querySelector('#main');
const menu = document.querySelector('#project-menu');
const removeDialog = document.querySelector('#remove-dialog');
let directoryState = {projects:[], can_manage:false};
let search = '';
let trigger = null;
let removal = null;
let routeVersion = 0;
let noticeTimer;
let disposeEditor;
const pendingFavorites = new Set();
const paths = {
  layers:'<path d="m12 3 9 5-9 5-9-5z M3 12l9 5 9-5 M3 16l9 5 9-5"/>',
  storefront:'<path d="M4 10v10h16V10 M3 10l2-6h14l2 6 M3 10c0 3 4 3 4 0 0 3 5 3 5 0 0 3 5 3 5 0 0 3 4 3 4 0 M10 20v-5h4v5"/>',
  gift:'<path d="M3 9h18v4H3z M5 13v8h14v-8 M12 9v12 M12 9C5 10 5 3 8 3c2 0 4 4 4 6 0-2 2-6 4-6 3 0 3 7-4 6z"/>',
  book:'<path d="M3 5q5-2 9 1 4-3 9-1v14q-5-2-9 1-4-3-9-1z M12 6v14"/>',
  folder:'<path d="M3 7V5h6l2 2h10v12H3z"/>',
  inbox:'<path d="m3 14 3-9h12l3 9v5H3z M3 14h5l2 3h4l2-3h5"/>',
  search:'<circle cx="10" cy="10" r="6.5"/><path d="m15 15 5 5"/>',
  star:'<path d="m12 3 2.8 5.8 6.4.9-4.6 4.6 1.1 6.4-5.7-3-5.7 3 1.1-6.4L2.8 9.7l6.4-.9z"/>',
  plus:'<path d="M12 5v14 M5 12h14"/>',
};
function icon(name) {
  return '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'+(paths[name] || paths.folder)+'</svg>';
}
function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
async function api(path, method='GET', body) {
  const options = {method, credentials:'same-origin', headers:{Accept:'application/json'}, cache:'no-store'};
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const response = await fetch('/api' + path, options);
  if (response.status === 401) {
    location.replace('/?directory=1');
    throw new Error('Sign in to continue.');
  }
  if (!response.ok) {
    const result = await response.json().catch(() => ({}));
    const detail = result.detail;
    const message = Array.isArray(detail) ? detail.map(e => e.msg).join(' ') : detail;
    const error = new Error(message || 'Unable to complete this request. Please try again.');
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? null : response.json();
}

function notify(message) {
  const box = document.querySelector('#notice');
  box.textContent = message;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => {box.textContent = '';}, 4500);
}

const themes = [
  ['ice', 'layers'], ['slate', 'storefront'], ['powder', 'gift'], ['blue', 'book'],
];
function theme(project) {
  return themes[(Number(project.id) - 1) % themes.length] || themes[0];
}
function mark(project) {
  const [color, symbol] = theme(project);
  return '<span class="mark '+color+'">'+icon(symbol)+'</span>';
}
function link(project) {
  const route = ['staff','admin'].includes(project.role) ? 'inbox' : 'report';
  return '/?project_id='+encodeURIComponent(project.id)+'#'+route;
}
function buttons(project, place) {
  const id = Number(project.id);
  const name = esc(project.name);
  const label = (project.favorite ? 'Remove from favorites' : 'Add to favorites')+' — '+name;
  return '<div class="project-actions"><button type="button" class="star" data-star="'+id+'" data-place="'+place+'" aria-pressed="'+Boolean(project.favorite)+'" aria-label="'+label+'" title="'+label+'" '+(pendingFavorites.has(id)?'disabled':'')+'>'+icon('star')+'</button>'+
    ((directoryState.can_manage || project.role==='admin') ? '<button class="icon-button more" type="button" data-menu="'+id+'" data-place="'+place+'" aria-expanded="false" aria-controls="project-menu" aria-label="Actions for '+name+'" title="Project actions">•••</button>' : '')+'</div>';
}
function tile(project) {
  return '<article class="tile '+theme(project)[0]+'"><div class="print" aria-hidden="true"></div><a class="tile-link" href="'+link(project)+'">'+mark(project)+'<strong>'+esc(project.name)+'</strong><span>'+esc(project.subject||project.website)+'</span></a>'+buttons(project,'tile')+'</article>';
}
function directory() {
  const term = search.trim().toLowerCase();
  const visible = directoryState.projects.filter(p => [p.name,p.subject,p.website].some(v => String(v||'').toLowerCase().includes(term)));
  const rows = visible.map(p => '<div class="directory-row"><a class="project-link" href="'+link(p)+'">'+mark(p)+'<span><strong>'+esc(p.name)+'</strong><small>'+esc(p.subject||p.website)+'</small></span></a><span class="metric" aria-label="'+Number(p.feedback_count)+' requests">'+Number(p.feedback_count)+'</span><span class="metric" aria-label="'+Number(p.rules_count)+' requirements">'+Number(p.rules_count)+'</span>'+buttons(p,'row')+'</div>').join('');
  const empty = directoryState.projects.length ? 'No matching projects.' : directoryState.can_manage ? 'Create your first project to get started.' : 'Your administrator can give you access to a project.';
  return '<div class="directory-head" aria-hidden="true"><span>Project name</span><span>Requests</span><span>Requirements</span><span></span></div>'+ (rows || '<p class="empty">'+empty+'</p>');
}
function home() {
  const favorites = directoryState.projects.filter(p => p.favorite);
  main.innerHTML = '<div class="hero"><div><h1>Projects</h1><p>Select a project to open its QA workspace.</p></div>'+
    (directoryState.can_manage ? '<a class="primary" id="new-project" href="#new">'+icon('plus')+'New project</a>' : '')+'</div>'+
    '<section><div class="section-head"><h2>Favorites</h2><span class="count">'+favorites.length+'</span></div><div class="tiles">'+(favorites.map(tile).join('') || '<p class="favorite-empty">'+icon('star')+'Star a project below to keep it here.</p>')+'</div></section>'+
    '<section><div class="section-head all-head"><h2>All projects</h2><span class="count">'+directoryState.projects.length+'</span><label class="search">'+icon('search')+'<input id="search" aria-label="Search projects" placeholder="Search projects" type="search" value="'+esc(search)+'"></label></div><div class="directory" id="directory">'+directory()+'</div></section>';
}
function accountView() {
  const name = directoryState.user?.name || '';
  const initials = name.split(/\s+/).filter(Boolean).slice(0,2).map(word=>word[0]).join('').toUpperCase();
  document.querySelector('#account').innerHTML='<span class="avatar" aria-hidden="true">'+esc(initials)+'</span><span class="account-name">'+esc(name)+'</span><button type="button" id="sign-out">Sign out</button>';
}
function closeMenu(restore=false) {
  if (menu.matches(':popover-open')) menu.hidePopover();
  if (trigger) {
    trigger.setAttribute('aria-expanded','false');
    if (restore) trigger.focus({preventScroll:true});
    trigger=null;
  }
}
function openMenu(button) {
  const same = trigger === button;
  closeMenu();
  if (same) return;
  trigger = button;
  const id = Number(button.dataset.menu);
  menu.innerHTML='<button type="button" data-edit="'+id+'">Edit project</button>'+
    (directoryState.can_manage ? '<button type="button" class="remove" data-remove="'+id+'">Remove project</button>' : '');
  button.setAttribute('aria-expanded','true');
  menu.showPopover();
  const r = button.getBoundingClientRect();
  const left = Math.max(8, Math.min(r.right-menu.offsetWidth, innerWidth-menu.offsetWidth-8));
  const top = r.bottom+menu.offsetHeight+8 > innerHeight ? Math.max(8,r.top-menu.offsetHeight-4) : r.bottom+4;
  Object.assign(menu.style,{left:left+'px',top:top+'px'});
  menu.querySelector('button').focus({preventScroll:true});
}
async function renderPage() {
  const version = ++routeVersion;
  disposeEditor?.();
  disposeEditor = null;
  const hash = location.hash.slice(1);
  closeMenu();
  document.querySelector('#current').textContent = '';
  const edit = /^edit\/(\d+)$/.exec(hash);
  const editor = hash === 'new' || Boolean(edit);
  const title = editor ? edit ? 'Edit project' : 'New project' : 'Projects';
  document.title=title+' · CheckFixTest AI';
  main.innerHTML='<p class="empty" role="status">Loading '+(editor?'settings':'projects')+'…</p>';
  try {
    const listing = await api('/projects');
    if (version !== routeVersion) return;
    directoryState = listing;
    accountView();
    if (!editor) {home(); return;}
    const id = edit ? Number(edit[1]) : null;
    const allowed = listing.can_manage || (id && listing.projects.some(p=>p.id===id && p.role==='admin'));
    if (!allowed) {location.replace('#projects'); return;}
    const settings = id ? await api('/projects/'+id+'/settings') : null;
    if (version !== routeVersion) return;
    document.querySelector('#current').textContent = '/  '+title;
    disposeEditor = showProjectEditor(main, settings, id, async payload => {
      const project=await api(id ? '/projects/'+id : '/projects',id?'PUT':'POST',payload);
      if (version !== routeVersion) return;
      search='';
      if(!id) {
        location.replace('/?project_id='+encodeURIComponent(project.id)+'&setup_section=ai&onboarding=1#setup');
        return;
      }
      location.hash='projects';
      notify('Project settings saved.');
    }, body=>api('/report-connections/trello-destinations'+(id?'?project_id='+id:''),'POST',
      id?body:{...body,new_project:true}), profile=>api('/ai-settings/'+profile+'/reveal?project_id='+id,'POST'),
      name=>api('/report-connections/credentials/'+name+'/reveal?project_id='+id,'POST'));
  } catch(error) {
    if (version === routeVersion) {
      main.innerHTML='<p role="alert" class="error">'+esc(error.message)+'</p><div class="load-actions"><button type="button" data-retry>Try again</button>'+(editor?'<a href="#projects">Back to projects</a>':'')+'</div>';
    }
  }
}
document.addEventListener('click', async event => {
  const target = event.target;
  const menuButton = target.closest('[data-menu]');
  if (menuButton) {openMenu(menuButton); return;}
  if (!menu.contains(target)) closeMenu();
  const command = target.closest('[data-edit],[data-remove]');
  if (command) {
    const anchor = trigger;
    closeMenu();
    if(command.hasAttribute('data-edit')) {
      location.hash='edit/'+command.dataset.edit;
    } else {
      const project=directoryState.projects.find(p=>p.id===Number(command.dataset.remove));
      if (!project) return;
      removal={project,anchor};
      document.querySelector('#remove-description').textContent='“'+project.name+'” will be removed from the project list for all its members. Its tickets and history will be archived.';
      document.querySelector('#remove-error').hidden=true;
      removeDialog.showModal();
    }
    return;
  }
  const favorite = target.closest('[data-star]');
  if (favorite) {
    const id = Number(favorite.dataset.star);
    if (pendingFavorites.has(id)) return;
    const project = directoryState.projects.find(p=>p.id===id);
    if(!project) return;
    const version = routeVersion;
    pendingFavorites.add(id);
    favorite.disabled=true;
    try {
      await api('/projects/'+id+'/favorite','PUT',{favorite:!project.favorite});
      if(version!==routeVersion) return;
      project.favorite=!project.favorite;
    } catch(error) {notify(error.message);}
    finally {
      pendingFavorites.delete(id);
      if(version===routeVersion) {
        home();
        const matched=main.querySelector('[data-star="'+id+'"][data-place="'+favorite.dataset.place+'"]')||main.querySelector('[data-star="'+id+'"]');
        matched?.focus({preventScroll:true});
      }
    }
    return;
  }
  if (target.closest('#sign-out')) {
    try {await api('/auth/logout','POST'); location.replace('/?directory=1');} catch(error) {notify(error.message);}
  }
  if (target.closest('[data-retry]')) renderPage();
  if (target.closest('#cancel-remove')) removeDialog.close();
});
document.addEventListener('keydown', event => {
  if (!trigger) return;
  if(event.key==='Escape') {event.preventDefault();closeMenu(true);}
  if(menu.contains(event.target) && ['ArrowUp','ArrowDown'].includes(event.key)) {
    event.preventDefault();
    const buttons=[...menu.querySelectorAll('button')];
    buttons[(buttons.indexOf(document.activeElement)+1)%buttons.length].focus();
  }
});
document.addEventListener('focusin', e => { if(trigger && e.target!==trigger && !menu.contains(e.target)) closeMenu(); });
window.addEventListener('resize', ()=>closeMenu());
window.addEventListener('scroll', ()=>closeMenu(), {passive:true});
main.addEventListener('input', e => {
  if(e.target.id==='search') {search=e.target.value; document.querySelector('#directory').innerHTML=directory();}
});
removeDialog.addEventListener('cancel', event=>{
  if (document.querySelector('#remove-form').getAttribute('aria-busy')==='true') event.preventDefault();
});
removeDialog.addEventListener('close', () => {removal?.anchor?.focus({preventScroll:true}); removal=null;});
document.querySelector('#remove-form').onsubmit=async event => {
  event.preventDefault();
  if(!removal) return;
  const form=event.currentTarget;
  if(form.getAttribute('aria-busy')==='true') return;
  const project=removal.project, submit=form.querySelector('[type="submit"]');
  form.setAttribute('aria-busy','true');
  submit.disabled=true;
  form.querySelector('#cancel-remove').disabled=true;
  try {
    await api('/projects/'+project.id+'?version='+encodeURIComponent(project.version),'DELETE');
    removeDialog.close();
    await renderPage();
    notify('Project removed.');
  } catch(error) {
    const box=document.querySelector('#remove-error');
    box.hidden=false; box.textContent=error.message;
    if(error.status===409) {
      removeDialog.close();
      await renderPage();
      notify(error.message);
    }
  } finally {
    form.removeAttribute('aria-busy');
    submit.disabled=false;
    form.querySelector('#cancel-remove').disabled=false;
  }
};
window.addEventListener('hashchange', ()=>{window.scrollTo(0,0);renderPage();});
window.addEventListener('pageshow', event=>{if(event.persisted) renderPage();});
renderPage();
