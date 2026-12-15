(() => {
  'use strict';
  const button=document.querySelector('#claim-voucher');
  const result=document.querySelector('#claim-result');
  const version=document.querySelector('#demo-version');
  const projectId = new URLSearchParams(location.search).get('project_id');
  const configUrl = '/api/demo-config'+(projectId ? '?project_id='+encodeURIComponent(projectId) : '');
  fetch(configUrl,{credentials:'same-origin',cache:'no-store'})
    .then(response=>{if(!response.ok)throw new Error('Demo configuration is unavailable.');return response.json();})
    .then(config=>{
      if(!['buggy','fixed'].includes(config.mode)||typeof config.version!=='string')throw new Error('Demo configuration is invalid.');
      version.textContent=config.version;
      document.querySelector('#demo-mode').textContent=config.mode==='fixed'?'Fixed version':'Buggy version';
      button.disabled=false;
      button.onclick=()=>{
        result.hidden=false;
        result.textContent=config.mode==='fixed'?'Claim blocked':'Voucher claimed';
        result.className=config.mode==='fixed'?'error':'success';
      };
      const widget=document.createElement('script');
      widget.src='/widget.js';widget.dataset.version=config.version;
      if(projectId) widget.dataset.projectId=projectId;
      document.body.append(widget);
    })
    .catch(error=>{version.textContent='Demo unavailable';result.hidden=false;result.textContent=error.message;result.className='error';});
})();
