  function exactOriginal(targetUrl) {
    const wanted=new URL(targetUrl), here=new URL(location.href);
    const clean=u=>u.pathname.replace(/\/$/,"");
    const detail=u=>["reply_comment_id","comment_id","multi_permalinks","story_fbid","fbid"].some(k=>u.searchParams.has(k));
    const same=u=>u.origin==="https://www.facebook.com" && clean(u)===clean(wanted) && !detail(u);
    if (!same(here) || !same(wanted) || !/\/(?:posts|permalink|reel)\/[a-z0-9]+$/i.test(clean(wanted))) return null;
    const view=n=>n.getClientRects().length && getComputedStyle(n).visibility!=="hidden";
    const row=n=>n.closest('[role="article"],article');
    const abs=s=>{try{return new URL(s,location.href);}catch{return null;}};
    const canonical=[...document.querySelectorAll('link[rel="canonical"],meta[property="og:url"]')].map(n=>abs(n.href||n.content));
    if(canonical.some(u=>!u||!same(u)))return null;
    const anchors=[...document.querySelectorAll("a[href]")].filter(view).filter(n=>{const u=abs(n.href);return u && same(u);});
    const cards=[...new Set(anchors.map(row).filter(Boolean))];
    if (cards.length>1) return null;
    const mains=[...document.querySelectorAll('main,[role="main"]')].filter(view);
    const fallback=canonical.length && mains.length===1 && !mains[0].querySelector('article,[role="article"],[contenteditable="true"],[role="dialog"]') &&
      [...mains[0].querySelectorAll("video")].filter(view).length<=1 ? mains[0] : null;
    const card=cards[0] || fallback;
    const val=n=>(n.innerText||n.textContent||"").trim();
    const unique=values=>{
      const v=[...new Set(values.filter(Boolean))];
      return v.length===1?v[0]:null;
    };
    const meta=name=>unique([...document.querySelectorAll('meta[property="'+name+'"]')].map(n=>n.content));
    const visible=sel=>card?[...card.querySelectorAll(sel)].filter(n=>view(n)&&(row(n)===card || (card===fallback && !row(n)))&&!n.closest('[contenteditable="true"],form')):[];
    if (card && visible('a[href]').some(n=>{
      const u=abs(n.href);
      return u && (detail(u) || (/\/(?:posts|permalink|reel)\//.test(u.pathname) && !same(u)));
    })) return null;
    const text=unique(visible('[data-ad-preview="message"],[data-ad-comet-preview="message"],[data-testid="post_message"]').map(val));
    const iso=s=>s && /(?:Z|[+-]\d\d:\d\d)$/.test(s) && Number.isFinite(Date.parse(s)) ? s : null;
    const date=unique([...anchors.flatMap(n=>[...n.querySelectorAll('time[datetime]')].map(t=>iso(t.getAttribute('datetime')))),
                       canonical.length?iso(meta("article:published_time")):null]);
    const author=unique(visible('h2 a[href],h3 a[href],strong a[role="link"]').map(val));
    const description=canonical.length?meta("og:description"):null;
    if(!text && !date && !description && !author)return null;
    return {url:targetUrl,source:"exact_original",body:text?.slice(0,4000)||null,
      description_hint:description?.slice(0,1800)||null,author:author?.slice(0,160)||null,
      published:date,displayed_time:unique(anchors.map(n=>n.getAttribute("aria-label")||n.title))?.slice(0,120)||null};
  }

  // Shared by the registered Chrome and Tabbit readers. Only inspect public
  // metadata already loaded on the exact Reel. Never return page JSON or IDs.
  function reelPublication(target, base) {
    const wanted = new URL(target), id = wanted.pathname.match(/^\/reel\/(\d+)\/?$/)?.[1];
    if (!id || wanted.origin !== "https://www.facebook.com") return base;
    const same = href => {
      if (!href || typeof href !== "string") return false;
      try {
        const u = new URL(href, wanted.origin);
        return u.origin === wanted.origin && !u.username && !u.password && !u.hash &&
          u.pathname.replace(/\/$/,"") === wanted.pathname.replace(/\/$/,"") &&
          !["comment_id","reply_comment_id","fbid","story_fbid","multi_permalinks"].some(k=>u.searchParams.has(k));
      } catch { return false; }
    };
    if (!same(location.href) || !same(target)) return null;
    const references = href => {
      if (same(href)) return true;
      if (typeof href !== "string" || !href.includes("/videos/")) return false;
      try {
        const u = new URL(href, wanted.origin);
        return u.origin===wanted.origin && !u.username && !u.password && !u.search && !u.hash &&
          u.pathname.match(/^\/(?:[\w.-]+\/)?videos\/(\d+)\/?$/)?.[1]===id;
      } catch { return false; }
    };
    const diag = {revision:"reel-story-v2", documents:0, matching_videos:0, matching_stories:0,
      bound_fragments:0, limited:false, conflict:false};
    const times=new Set(), storyIds=new Set(), clocks=[], seeds=new Set(), fragments=[];
    // Keep only the fields of the linked original. Never read a message
    // from a descendant comment, a recommended video or the audio track.
    const stories=[], messages=new Set(), authors=new Set(), rights=new Set();
    const feedbackKeys=new Set(),feedbackRows=[];
    // The exact story and its feedback permission may be in separate
    // fragments. Join only on the original's one opaque feedback ID.
    function collectFeedback(f) {
      if (!f || typeof f!=="object" || (f.__typename && f.__typename!=="Feedback")) return;
      if (typeof f.id==="string" && f.id) feedbackKeys.add(f.id);
      if (typeof f.can_viewer_comment==="boolean") rights.add(f.can_viewer_comment);
    }
    let explicitEmpty=false;
    function addStoryFields(s) {
      if (!allowedStory(s) || !seeds.has(s.id) || s.is_reshare===true ||
          (s.post_id && !posts.has(s.post_id)) ||
          (s.attachments && !ownsMedia(s)) || (s.video && s.video.id!==id)) return;
      if (Array.isArray(s.actors) && s.actors.length===1 && typeof s.actors[0]?.name==="string")
        authors.add(s.actors[0].name.trim());
      const caption=s.message?.text;
      if (typeof caption==="string" && caption.trim()) messages.add(caption.trim());
      if (s.message===null || caption==="") explicitEmpty=true;
      const ctx=s.feedback_context?.feedback_target_with_context;
      for(const feedback of [s.feedback,ctx?.feedback,ctx?.ufi_renderer?.feedback,
             ctx?.comet_ufi_summary_and_actions_renderer?.feedback,
             s.comet_sections?.feedback?.story?.id===s.id?s.comet_sections.feedback.story.feedback:null])
        collectFeedback(feedback);
    }
    function add(v) {
      const at = (typeof v==="number" || typeof v==="string") && /^\d{10}$/.test(String(v)) ? Number(v)*1000 :
        typeof v==="string" && /^\d{4}-\d\d-\d\dT.*(?:Z|[+-]\d\d:\d\d)$/.test(v) ? Date.parse(v) : NaN;
      if (Number.isFinite(at) && at>=Date.UTC(2004,0,1) && at<=Date.now()) times.add(Math.floor(at/1000));
    }
    const allowedStory = s => s && typeof s==="object" && (!s.__typename || s.__typename==="Story") &&
      !s.is_reshare && !s.comment_id && !s.reply_comment_id &&
      (!s.permalink_url || references(s.permalink_url)) && (!s.url || references(s.url));
    function rememberStory(story) {
      if (!allowedStory(story)) return;
      diag.matching_stories++;
      add(story.creation_time);
      const header=story.comet_sections?.timestamp?.story;
      if (story.id && typeof story.id==="string") {
        storyIds.add(story.id);
        if (header?.id===story.id && allowedStory(header)) add(header.creation_time);
      }
    }
    // The creation story, its permalink and its publication clock can be
    // three separate untyped result.data objects. Never join on video alone.
    const ownsMedia = s => {
      if (!Array.isArray(s?.attachments) || s.attachments.length!==1) return false;
      const v=s.attachments[0]?.media;
      return v?.__typename==="Video" && v.id===id && (!v.permalink_url || references(v.permalink_url));
    };
    function collect(data) {
      if (!data || typeof data!=="object") return;
      const video=data.video, seed=video?.creation_story;
      if (video?.id===id && (!video.__typename || video.__typename==="Video") &&
          allowedStory(seed) && typeof seed.id==="string" && seed.id && ownsMedia(seed) &&
          references(seed.attachments[0].media.permalink_url)) seeds.add(seed.id);
      if (typeof data.id==="string" && data.id && typeof data.post_id==="string" &&
          /^\d+$/.test(data.post_id) && (data.creation_time!=null || video?.id===id)) fragments.push(data);
    }
    const urls=[...document.querySelectorAll('link[rel=canonical],meta[property="og:url"]')].map(n=>n.href||n.content);
    if (urls.length && urls.every(same)) {
      for (const n of document.querySelectorAll('meta[property="video:release_date"],meta[property="article:published_time"],meta[itemprop="uploadDate"]')) add(n.content);
    }
    if (base?.url===target && base.source==="exact_original") add(base.published);
    let remaining=250000;
    for (const tag of document.querySelectorAll('script[type="application/ld+json"],script[type="application/json"][data-sjs]')) {
      const text=tag.textContent || "";
      if (!text.includes(id)) continue;
      if (text.length>8000000 || ++diag.documents>64) {diag.limited=true;break;}
      let stack;
      try { stack=[JSON.parse(text)]; } catch {continue;}
      let budget=75000;
      while(stack.length && --budget && --remaining>0) {
        const x=stack.pop();
        if (!x || typeof x!=="object") continue;
        if (x.__bbox?.result?.data) collect(x.__bbox.result.data);
        if (typeof x.id==="string" && typeof x.can_viewer_comment==="boolean" &&
            (!x.__typename || x.__typename==="Feedback") && !x.comment_id && !x.reply_comment_id &&
            feedbackRows.length<4096) feedbackRows.push(x);
        if (typeof x.id==="string" && (x.message!==undefined || x.actors || x.feedback || x.feedback_context) &&
            stories.length<4096) stories.push(x);
        if (x["@type"]==="VideoObject" && references(x.url || x["@id"])) add(x.uploadDate || x.datePublished);
        if (String(x.id)===id && (x.__typename==="Video" || references(x.permalink_url))
            && (!x.permalink_url || references(x.permalink_url))) {
          diag.matching_videos++;
          add(x.publish_time);
          if (x.__typename==="Video") rememberStory(x.creation_story);
        }
        if (x.__typename==="Story" || x.comet_sections?.timestamp?.story) {
          if (references(x.permalink_url || x.url)) rememberStory(x);
          if (x.id && x.__typename==="Story" && x.creation_time && allowedStory(x)) clocks.push([x.id,x.creation_time]);
        }
        for (const v of Object.values(x)) if (v && typeof v==="object") stack.push(v);
      }
      if (stack.length) {diag.limited=true;break;}
    }
    for (const [story,at] of clocks) if (storyIds.has(story)) add(at);
    const posts=new Set();
    if (seeds.size>1) diag.conflict=true;
    for (const f of fragments) {
      if (!seeds.has(f.id)) continue;
      if (!allowedStory(f) || !ownsMedia(f) || (f.video && f.video.id!==id)) {diag.conflict=true;continue;}
      if (f.video?.id===id && same(f.url)) posts.add(f.post_id);
    }
    if (posts.size>1) diag.conflict=true;
    if (posts.size===1 && seeds.size===1) {
      for (const f of fragments) {
        if (!seeds.has(f.id)) continue;
        if (!posts.has(f.post_id)) {diag.conflict=true;continue;}
        if (f.creation_time!=null && allowedStory(f) && ownsMedia(f) && f.is_reshare===false) {
          diag.bound_fragments++;
          add(f.creation_time);
        }
      }
      if (diag.bound_fragments) diag.matching_stories++;
    }
    diag.distinct_times=times.size;
    if (times.size>1) diag.conflict=true;
    const result={...(base||{}),url:target,source:"exact_original",clock_diagnostics:diag};
    delete result.published;
    delete result.time_source;
    if (times.size===1 && !diag.limited && !diag.conflict) Object.assign(result,{
      published:new Date([...times][0]*1000).toISOString(),
      time_source:diag.bound_fragments?"exact_reel_creation_story":"exact_reel_publication"});
    if (result.published && diag.bound_fragments && seeds.size===1 && posts.size===1 && stories.length<4096) {
      for(const story of stories) addStoryFields(story);
      let permissionIncomplete=false;
      if(feedbackKeys.size===1) {
        const key=[...feedbackKeys][0];
        // Permission-only fragments need not contain the numeric video ID.
        let budget=80000;
        for(const node of document.querySelectorAll('script[type="application/json"][data-sjs]')) {
          const raw=node.textContent||"";
          if(raw.includes(id)||!raw.includes("can_viewer_comment")||!raw.includes(key))continue;
          if(raw.length>8000000 || budget<=0) {permissionIncomplete=true;break;}
          let stack;
          try{ stack=[JSON.parse(raw)]; }catch{permissionIncomplete=true;break;}
          while(stack.length && (budget--)>0) {
            const item=stack.pop();
            if (!item || typeof item!=="object")continue;
            if(item.id===key && !item.comment_id && !item.reply_comment_id) collectFeedback(item);
            for(const v of Object.values(item)) if(v && typeof v==="object")stack.push(v);
          }
          if(stack.length) {permissionIncomplete=true;break;}
        }
      }
      if(feedbackKeys.size===1 && feedbackRows.length<4096)
        for(const row of feedbackRows) if(feedbackKeys.has(row.id)) collectFeedback(row);
      const ambiguous=permissionIncomplete || feedbackKeys.size>1 || feedbackRows.length===4096 || rights.size>1;
      const caption=[...messages][0], owner=[...authors][0];
      result.reel_story={
        revision:"reel-fields-v1", message_count:messages.size, author_count:authors.size,
        explicit_empty:explicitEmpty, permission_conflict:ambiguous, feedback_count:feedbackKeys.size,
        viewer_can_comment:!ambiguous && rights.size===1?[...rights][0]:null,
        author:authors.size===1 && owner.length>0 && owner.length<=250?owner:null,
        message:messages.size===1 && caption.length<=4000 && !/(?:…|\.\.\.)\s*$/.test(caption)?caption:null
      };
    }
    return result;
  }
