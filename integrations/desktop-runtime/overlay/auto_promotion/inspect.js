// Read structural facts only. This does not focus, type, clear, click or submit.
// To be called only through an enrolled, account-locked local MCP connection.
({target, author}) => {
  const wanted = new URL(target);
  const visible = n => n.getClientRects().length > 0 && getComputedStyle(n).visibility !== 'hidden';
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  const cleanPath = s => s.replace(/\/$/, '');
  const articleSelector = 'article,[role="article"]';
  const editorSelector = 'textarea,[role="textbox"]:is([contenteditable="true"],[contenteditable=""],[contenteditable="plaintext-only"])';
  if (wanted.protocol !== 'https:' || wanted.hostname !== 'www.facebook.com' || wanted.search || wanted.hash ||
      !/^\/(?!groups\/|reel\/|watch\/)[A-Za-z0-9._-]+\/posts\/(?:pfbid[A-Za-z0-9]{15,200}|\d+)\/?$/.test(wanted.pathname) ||
      location.origin !== wanted.origin || cleanPath(location.pathname) !== cleanPath(wanted.pathname) ||
      !author || typeof author !== 'string') return {ok:false, reason:'ExactTargetRequired'};
  const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(visible);
  const leaves = dialogs.filter(d => !dialogs.some(other => other !== d && d.contains(other)));
  if (leaves.length !== 1) return {ok:false, reason:'UniqueDialogRequired'};
  const scope = leaves[0];
  const roots = [...scope.querySelectorAll(articleSelector)].filter(visible)
    .filter(a => ![...scope.querySelectorAll(articleSelector)].some(parent => parent !== a && parent.contains(a)));
  const links = [...scope.querySelectorAll('a[href]')].filter(visible);
  const isRoot = a => { const owner = a.closest(articleSelector); return !owner || roots.includes(owner); };
  const authorLinks = links.filter(a => isRoot(a) && norm(a.innerText) === author && new URL(a.href).origin === wanted.origin);
  const targetLinks = links.filter(a => {
    const u = new URL(a.href);
    return isRoot(a) && u.origin === wanted.origin && cleanPath(u.pathname) === cleanPath(wanted.pathname) &&
      !u.searchParams.has('comment_id') && !u.searchParams.has('reply_comment_id');
  });
  const editors = [...scope.querySelectorAll(editorSelector)].filter(visible);
  if (authorLinks.length !== 1 || targetLinks.length !== 1 || editors.length !== 1)
    return {ok:false, reason:'ExactAuthorPostAndEditorRequired', author_count:authorLinks.length, post_count:targetLinks.length, editor_count:editors.length};
  const editor = editors[0], form = editor.closest('form'), editorArticle = editor.closest(articleSelector);
  const authorRoot = authorLinks[0].closest(articleSelector), postRoot = targetLinks[0].closest(articleSelector);
  if ((authorRoot && postRoot && authorRoot !== postRoot) ||
      ((authorRoot || postRoot) && roots.length !== 1) ||
      !(authorLinks[0].compareDocumentPosition(editor) & Node.DOCUMENT_POSITION_FOLLOWING) ||
      !(targetLinks[0].compareDocumentPosition(editor) & Node.DOCUMENT_POSITION_FOLLOWING))
    return {ok:false, reason:'AmbiguousOriginalRoot'};
  const allowed = /^(?:post (?:a |your )?comment|send (?:a |your )?(?:reply|comment)|submit comment|post reply|貼文留言|贴文留言|發佈留言|發布留言|發表留言|傳送留言|送出留言|发送评论|发布评论|发表评论|發佈評論|發表評論|发布留言|发表留言|发表回复|发布回复)$/i;
  const path = [];
  for (let box=editor.parentElement, depth=0; box && scope.contains(box) && depth<9; box=box.parentElement, depth++) {
    const controls = [...box.querySelectorAll('button,[role="button"],input[type="submit"]')].filter(visible).map(n=>{
      const names = [n.getAttribute('aria-label'), n.getAttribute('title'), n.value,
        n.querySelector('svg[aria-label]')?.getAttribute('aria-label'), n.querySelector('svg title')?.textContent].filter(Boolean).map(norm);
      const matched = names.some(s=>allowed.test(s));
      if (!matched) return null;
      return {known_submit_label:true, same_form:!!form && n.closest('form')===form,
        same_article:n.closest(articleSelector)===editorArticle,
        excluded:!!n.closest('a,[inert],[aria-hidden="true"]'),
        disabled:!!n.disabled || n.getAttribute('aria-disabled')==='true'};
    }).filter(Boolean);
    path.push({depth, is_form:box===form, is_scope:box===scope,
      visible_editors:[...box.querySelectorAll(editorSelector)].filter(visible).length, controls});
    if (box===scope || box.matches(articleSelector)) break;
  }
  const nonempty = !!String(editor.value ?? editor.innerText ?? '').trim();
  return {ok:true, editor_in_form:!!form, editor_nonempty:nonempty, path, typed:false, submitted:false};
}
