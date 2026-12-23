(target)=>{
  const ref=new URL(target), owner=ref.pathname.split('/')[1];
  const clean=value=>{
    if(!value||typeof value!=='string')return '';
    try {
      const u=new URL(value,location.origin);
      if(u.origin!==ref.origin||u.username||u.password||u.hash)return '';
      const q=u.searchParams;
      if(['comment_id','reply_comment_id','multi_permalinks','fbid'].some(k=>q.has(k)))return '';
      let path=u.pathname.replace(/\/$/,'');
      if(path==='/permalink.php' && q.getAll('story_fbid').length===1 && q.getAll('id').length===1)
        path='/'+q.get('id')+'/posts/'+q.get('story_fbid');
      else if(q.has('story_fbid'))return '';
      return /^\/[\w.-]+\/posts\/(?:pfbid\w{15,200}|\d+)$/.test(path)?path:'';
    } catch {return ''}
  };
  const targetPath=clean(target);
  if(!targetPath||clean(location.href)!==targetPath)return {error:'target_changed'};
  const canon=[...new Set([...document.querySelectorAll('link[rel=canonical],meta[property="og:url"]')].map(n=>clean(n.href||n.content)).filter(Boolean))];
  const ds=[...document.querySelectorAll('[role=dialog]')].filter(d=>d.getClientRects().length);
  const top=ds.filter(n=>!ds.some(d=>d!==n&&n.contains(d)));
  if(top.length>1)return {error:'multiple_dialogs'};
  const scope=top[0]||document, ids=new Set([targetPath,...canon]);
  const visible=a=>a.getClientRects().length&&getComputedStyle(a).visibility!=='hidden';
  for(const a of scope.querySelectorAll('a[href]')){
    const p=clean(a.href); if(p&&visible(a)&&p.split('/')[1]===owner)ids.add(p);
  }
  const snippets=[],owners=new Map(),found=new Map(),children=[],stats=new Map();
  let budget=210000,limited=false,docs=0;
  for(const tag of document.querySelectorAll('script[type="application/json"][data-sjs]')){
    const txt=tag.textContent||'';
    if(!txt.includes('post_id')&&!txt.includes('comment_id')&&!txt.includes('"Comment"')&&!txt.includes('"Story"'))continue;
    if(txt.length>8200000||++docs>72){limited=true;break}
    let todo;try{todo=[JSON.parse(txt)]}catch{continue}
    while(todo.length&&--budget>0){
      let x=todo.pop();if(!x||typeof x!=='object')continue;
      for(const y of Object.values(x))if(y&&typeof y==='object')todo.push(y);
      // A fragment may have the same feedback ID as the full Story. Only
      // use explicit fields for that ID, never the size of a partial edges array.
      if(typeof x.id==='string' && (!x.__typename||x.__typename==='Feedback') &&
          (typeof x.can_viewer_comment==='boolean'||x.comment_count!=null||x.total_comment_count!=null||
            x.comment_rendering_instance?.comments?.total_count!=null)){
        if(!stats.has(x.id))stats.set(x.id,{counts:new Set(),permissions:new Set()});
        const f=stats.get(x.id);
        for(const count of [x.comment_count?.total_count,x.comment_count?.total,x.comment_count,
                             x.total_comment_count,x.comment_rendering_instance?.comments?.total_count])
          if(Number.isSafeInteger(count)&&count>=0)f.counts.add(count);
        if(typeof x.can_viewer_comment==='boolean')f.permissions.add(x.can_viewer_comment);
      }
      if(x.__typename==='Comment'&&children.length<250){
        const l=String(x.legacy_fbid||x.comment_id||'');
        if(/^\d+$/.test(l))children.push([l,String(x.feedback_target?.id||x.parent_feedback?.id||''),String(x.parent_comment?.legacy_fbid||'')]);
      }
      if(typeof x.id!=='string'||x.id.length>200||x.comment_id||x.reply_comment_id||x.is_reshare===true||
         (x.__typename&&x.__typename!=='Story'))continue;
      const post=String(x.post_id||''),href=clean(x.permalink_url||x.url);
      if(!href&&!/^\d+$/.test(post)&&!x.creation_time&&!x.message?.text)continue;
      const actor=x.actors?.length===1?x.actors[0]:null;
      const summary={post:/^\d+$/.test(post)?post:'',href,owner:actor?.name||'',actor:String(actor?.id||''),
        time:Number.isInteger(x.creation_time)?x.creation_time:0,feedback:String(x.feedback?.id||''),
        body:typeof x.message?.text==='string'&&x.message.text.length<=16000?x.message.text:''};
      if(href&&(ids.has(href)||href.split('/')[1]===owner)&&post)owners.set(x.id,true);
      if(!found.has(x.id))found.set(x.id,[]);
      found.get(x.id).push(summary);
    }
    if(todo.length){limited=true;break}
  }
  for(const id of owners.keys()){
    const list=found.get(id);
    let values=k=>[...new Set(list.map(x=>x[k]).filter(Boolean))];
    const links=values('href');
    if(!links.some(h=>ids.has(h)||h.split('/')[1]===owner))continue;
    const feedback=values('feedback');
    const key=values('post');
    if(key.length!==1||snippets.length>=8){limited=true;continue}
    const linked=children.filter(x=>feedback.includes(x[1])).map(x=>[x[0],x[2]]);
    const f=feedback.length===1?stats.get(feedback[0]):null;
    snippets.push({post:key[0],links,authors:values('owner').slice(0,3),actors:values('actor').slice(0,3),
       feedback_count:feedback.length,totals:f?[...f.counts].slice(0,3):[],permissions:f?[...f.permissions]:[],
       clocks:values('time').slice(0,3),messages:values('body').slice(0,2),comment_ids:linked.slice(0,50)});
  }
  return {canon,docs,limited,stories:snippets,dialogs:top.length};
}
