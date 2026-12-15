(() => {
  'use strict';
  const script=document.currentScript;
  const base=new URL(script.src).origin;
  const version=script.dataset.version||'';
  const project=encodeURIComponent(script.dataset.projectId || '1');
  if(document.querySelector('#qa-pilot-widget'))return;
  const host=document.createElement('div');host.id='qa-pilot-widget';
  const root=host.attachShadow({mode:'open'});
  root.innerHTML='<style>:host{position:fixed;bottom:20px;right:20px;z-index:2147483000;font:14px system-ui}button,a{font:inherit}button{border:1px solid var(--qa-line,#c7d8e7);border-radius:9px;padding:12px 17px;background:var(--qa-action,#426f96);color:#fff;cursor:pointer;box-shadow:0 5px 24px #0002}button:focus-visible,a:focus-visible{outline:3px solid var(--qa-focus,#426f96);outline-offset:3px}.panel{position:absolute;right:0;bottom:58px;width:min(540px,calc(100vw - 32px));height:min(700px,calc(100dvh - 110px));border:1px solid var(--qa-line,#c7d8e7);border-radius:12px;background:var(--qa-surface,#fcfdff);box-shadow:0 12px 50px #0003;overflow:hidden}.bar{display:flex;align-items:center;justify-content:space-between;padding:8px 12px;border-bottom:1px solid var(--qa-line-subtle,#dfeaf3)}.bar button{padding:5px 10px;background:var(--qa-surface,#fcfdff);color:var(--qa-ink,#243749);border:0;box-shadow:none}.bar a{color:var(--qa-title,#38698e);font-size:12px}iframe{display:block;width:100%;height:calc(100% - 43px);border:0}[hidden]{display:none}</style><div class="panel" hidden><div class="bar"><a target="_blank" rel="noopener">Open in new window ↗</a><button aria-label="Close report issue">×</button></div><iframe title="Report an issue"></iframe></div><button class="launch" aria-expanded="false">Report issue</button>';
  document.body.append(host);
  const panel=root.querySelector('.panel'),frame=root.querySelector('iframe'),launch=root.querySelector('.launch');
  const url=base+'/?embed=1&project_id='+project+'&parent_origin='+encodeURIComponent(location.origin);
  function updateFallback(){root.querySelector('a').href=base+'/?project_id='+project+'&report_page='+encodeURIComponent(location.origin+location.pathname)+'&report_version='+encodeURIComponent(version)+'#report';}
  updateFallback();
  function sendContext(){updateFallback();frame.contentWindow?.postMessage({type:'qa-pilot-context',page_url:location.origin+location.pathname,version},base);}
  function close(){panel.hidden=true;launch.setAttribute('aria-expanded','false');launch.focus();}
  launch.onclick=()=>{panel.hidden=!panel.hidden;launch.setAttribute('aria-expanded',String(!panel.hidden));if(!panel.hidden&&!frame.src){frame.src=url;frame.onload=sendContext;}else if(!panel.hidden)sendContext();};
  root.querySelector('.bar button').onclick=close;
  window.addEventListener('message',e=>{if(e.origin!==base||e.source!==frame.contentWindow)return;if(e.data?.type==='qa-pilot-close')close();if(e.data?.type==='qa-pilot-ready')sendContext();});
  root.addEventListener('keydown',e=>{if(e.key==='Escape')close();});
})();
