  function reelEditorStatus(target) {
    const u=new URL(target), here=new URL(location.href), key=x=>x.pathname.replace(/\/$/,"");
    if (u.origin!=="https://www.facebook.com" || here.origin!==u.origin || key(u)!==key(here) ||
        !/^\/reel\/\d+$/.test(key(u)) || here.hash ||
        ["comment_id","reply_comment_id","story_fbid","fbid","multi_permalinks"].some(k=>here.searchParams.has(k))) return null;
    const vis=n=>n.getClientRects().length && getComputedStyle(n).visibility!=="hidden" &&
      !n.closest('[aria-hidden=true],nav,[role=navigation],[role=log]');
    const dialogs=[...document.querySelectorAll('[role=dialog]')].filter(vis);
    if (dialogs.length>1) return null;
    const region=dialogs[0]||document;
    const candidates=[...region.querySelectorAll('textarea,[role=textbox][contenteditable],[contenteditable=true],[contenteditable=plaintext-only]')];
    const editors=candidates.filter(n=>vis(n) && (n.matches('textarea,[role=textbox]') ||
      (!n.closest('article,[role=article]') && !n.querySelector('[role=textbox]') &&
       /评论|評論|留言|comment/i.test(n.getAttribute('aria-label') || n.getAttribute('data-placeholder') || ''))));
    const state={revision:"reel-editor-v1",count:editors.length,disabled:null,
      editable_nodes:candidates.filter(vis).length,hidden_nodes:candidates.filter(n=>!vis(n)).length,
      dialogs:dialogs.length,placeholder_only:!editors.length &&
        [...region.querySelectorAll('span,[role=button]')].some(n=>vis(n)&&
         !n.closest('article,[role=article],form') &&
         /^(?:写评论|寫留言|撰寫留言|write a comment|comment as .{1,64})(?:…|\.{3})?$/i.test(n.innerText?.trim()))};
    if (editors.length!==1) return state;
    const n=editors[0];
    const label=[n.getAttribute("aria-label"),n.getAttribute("placeholder"),n.getAttribute("data-placeholder")].filter(Boolean).join(" ");
    if (n.closest('article,[role=article]') || !/评论|評論|留言|comment/i.test(label) ||
        /回复|回覆|reply|search|搜索|搜尋/i.test(label)) return state;
    const links=[...region.querySelectorAll('a[href*="comment_id="]')].filter(vis);
    const exact=a=>{
      const l=new URL(a.href,location.href);
      return l.origin===u.origin && key(l)===key(u) &&
        l.searchParams.getAll("comment_id").length===1 && /^\d+$/.test(l.searchParams.get("comment_id")) &&
        !["story_fbid","fbid","multi_permalinks"].some(k=>l.searchParams.has(k));
    };
    for (const a of links) {
      if (exact(a)) continue;
      // A profile beside the real permalink may also carry comment_id.
      // It is never itself a permalink or a reason to accept another Reel.
      const link=new URL(a.href,location.href), row=a.closest('article,[role=article],li,[role=listitem]');
      if (link.origin!==u.origin || !/^\/[\w.]+\/?$/.test(link.pathname) ||
          /^(?:\/(?:reels?|watch|videos?|posts?|groups?|permalink\.php|story\.php))\/?$/i.test(link.pathname) ||
          !row || ![...row.querySelectorAll('a[href*="comment_id="]')].some(b=>vis(b) && exact(b))) return state;
    }
    if (!links.length && ![...region.querySelectorAll('span,div[role=heading]')].some(s=>vis(s) &&
        /^(?:还没有任何评论哦?|还没有评论|尚無留言|還沒有留言|暫無留言|目前沒有留言|目前尚無留言|尚未有留言|還沒有人留言|留言搶頭香|no comments yet|be the first to comment)[!！.。]?$/i.test(s.innerText?.trim()))) return state;
    state.disabled=!!(n.disabled || n.readOnly || (!n.matches("textarea") && !n.isContentEditable) ||
      n.closest('[aria-disabled=true],[aria-readonly=true],[inert],fieldset[disabled]'));
    return state;
  }
