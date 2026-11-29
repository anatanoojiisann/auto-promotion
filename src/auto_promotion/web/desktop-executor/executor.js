(() => {
  "use strict";
  const used = new Set();
  let prepared;
  const visible = (node) => node.getClientRects().length > 0 && getComputedStyle(node).visibility !== "hidden";
  const text = (node) => (node?.innerText || node?.textContent || "").trim();
  const normalize = (value) => String(value).replace(/\s+/g, " ").trim();
  function targetKey(value) {
    const url = new URL(value);
    const id = url.pathname === "/profile.php" ? url.searchParams.get("id")
      : (url.searchParams.get("story_fbid") || url.searchParams.get("fbid"));
    return url.origin + url.pathname.replace(/\/$/, "") + (id ? "?post=" + id : "");
  }
  function inspect(job) {
    const payload = job.payload;
    if (targetKey(location.href) !== targetKey(payload.target)) return {ready: false, reason: "ExactTargetRequired"};
    if (!["comment", "reply"].includes(payload.action)) return {ready: false, reason: "CommentActionRequired"};
    if (location.hostname === "www.facebook.com" && payload.action === "comment") {
      if (!payload.recipient_id || !payload.text) return {ready: false, reason: "PostAuthorRequired"};
      const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(visible);
      const leaves = dialogs.filter(dialog => !dialogs.some(other => other !== dialog && dialog.contains(other)));
      const matches = leaves.map(dialog => {
        const articles = [...dialog.querySelectorAll('article,[role="article"]')].filter(visible).filter(article => (
          normalize(text(article)).includes(normalize(payload.recipient_id)) &&
          [...article.querySelectorAll('a[href]')].some(link => targetKey(link.href) === targetKey(payload.target))
        ));
        const editors = [...dialog.querySelectorAll('textarea,[contenteditable=true][role=textbox]')].filter(visible);
        return {dialog, articles, editors};
      }).filter(value => value.articles.length === 1 && value.editors.length === 1);
      if (matches.length !== 1) return {ready: false, waiting: true, reason: "UniqueTargetDialogRequired"};
      const {dialog, articles, editors} = matches[0];
      const article = articles[0];
      const duplicate = [...dialog.querySelectorAll('span,[dir=auto]')].some(node => (
        visible(node) && !node.contains(editors[0]) && !editors[0].contains(node) && normalize(text(node)) === normalize(payload.text)
      ));
      if (duplicate) return {ready: false, reason: "PossibleDuplicateReply"};
      const quote = text(article);
      if (!quote) return {ready: false, reason: "SourceTextRequired"};
      return {ready: true, article, scope: dialog, editor: editors[0], source_quote: quote.slice(0, 2000)};
    }
    const containers = [...document.querySelectorAll("article, [role=article]")].filter(visible);
    const exact = containers.filter((node) => [...node.querySelectorAll("a[href]")].some(
      (link) => targetKey(link.href) === targetKey(payload.target)));
    let candidates = exact.length ? exact : (location.hostname === "www.instagram.com" ? containers : []);
    if (payload.action === "reply") {
      const parent = new URL(payload.target).searchParams.get("comment_id");
      if (!parent || new URL(payload.target).searchParams.has("reply_comment_id")) {
        return {ready: false, reason: "ParentCommentObservationRequired"};
      }
      const anchors = [...document.querySelectorAll("a[href]")].filter(link =>
        visible(link) && targetKey(link.href) === targetKey(payload.target) &&
        new URL(link.href).searchParams.get("comment_id") === parent &&
        !new URL(link.href).searchParams.has("reply_comment_id"));
      candidates = [...new Set(anchors.map(link => link.closest("[role=article],li")).filter(Boolean))];
    }
    if (candidates.length !== 1) return {ready: false, reason: "UniqueTargetArticleRequired"};
    const article = candidates[0];
    const editors = [...article.querySelectorAll('textarea, [contenteditable=true][role=textbox]')].filter(visible);
    if (!editors.length && payload.action === "reply") {
      const replyButtons = [...article.querySelectorAll('button,[role=button]')].filter(node =>
        visible(node) && /^(reply|回复|回覆)$/i.test(node.getAttribute("aria-label") || text(node)));
      if (replyButtons.length === 1) {
        replyButtons[0].click();
        return {waiting: true, ready: false};
      }
    }
    const buttons = [...article.querySelectorAll('button,[role=button]')].filter((node) => (
      visible(node) && /^(post|send|comment|发布|發佈|发送|發送)$/i.test(node.getAttribute("aria-label") || text(node))
    ));
    if (editors.length !== 1 || buttons.length !== 1) return {ready: false, reason: "UniqueReplyControlsRequired"};
    if (normalize(text(article)).includes(normalize(payload.text))) return {ready: false, reason: "PossibleDuplicateReply"};
    const quote = text(article.querySelector('[data-ad-preview=message],h1,[dir=auto],span')) || text(article);
    if (!quote) return {ready: false, reason: "SourceTextRequired"};
    return {ready: true, article, scope: article, editor: editors[0], button: buttons[0], source_quote: quote.slice(0, 2000)};
  }
  function receipt(job, config) {
    const base = {status: "unknown", observed_at: Date.now() / 1000, identity: config.identity};
    if (targetKey(location.href) !== targetKey(job.payload.target)) return base;
    const leaves = [...document.querySelectorAll('span,[dir=auto]')].filter(node =>
      visible(node) && text(node) === job.payload.text &&
      ![...node.children].some(child => text(child) === job.payload.text));
    const candidates = [...new Set(leaves.map(node => node.closest('[role=article],li')).filter(Boolean))];
    const receipts = [];
    for (const node of candidates) {
      const authorLink = [...node.querySelectorAll("a[href]")].find(visible);
      const author = authorLink && targetKey(authorLink.href) === targetKey(config.profileUrl);
      const links = [...node.querySelectorAll("a[href]")].map((link) => link.href).filter((href) => (
        /[?&]comment_id=\d+|\/c\/\d+/.test(href)
      ));
      if (author && links.length === 1) receipts.push(links[0]);
    }
    if (new Set(receipts).size !== 1) return base;
    return {...base, status: "confirmed", verified: true, author_verified: true, parent_verified: true,
            parent_target: job.payload.target, external_reference: receipts[0], observed_text: job.payload.text,
            evidence: "Independent reloaded target contains exact reply, own profile and comment permalink"};
  }
  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== chrome.runtime.id || !message?.type?.startsWith("ap-")) return;
    try {
      const {job, config} = message;
      if (message.type === "ap-read-receipt") return respond(receipt(job, config));
      if (message.type === "ap-inspect-context") {
        const observed = inspect(job);
        return respond({ready: observed.ready, waiting: observed.waiting, reason: observed.reason, source_quote: observed.source_quote});
      }
      if (message.type === "ap-fill") {
        const observed = inspect(job);
        if (!observed.ready) return respond(observed);
        const {editor} = observed;
        const initial = editor.value ?? text(editor);
        if (initial && initial !== job.payload.text) return respond({ready:false, reason:"ExistingDraft"});
        if (initial !== job.payload.text) {
          editor.focus();
          if (editor.tagName === "TEXTAREA") {
            Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(editor, job.payload.text);
            editor.dispatchEvent(new Event("input", {bubbles: true}));
          } else {
            document.execCommand("selectAll", false);
            document.execCommand("insertText", false, job.payload.text);
          }
        }
        if ((editor.value ?? text(editor)) !== job.payload.text) return respond({ready: false});
        const buttons = [...observed.scope.querySelectorAll('button,[role=button]')].filter(node => (
          visible(node) && /^(post|send|comment|post comment|发布|发布评论|發佈|發佈留言|发送|發送)$/i.test(node.getAttribute("aria-label") || text(node))
        ));
        if (!buttons.length) return respond({ready:false, waiting:true});
        if (buttons.length !== 1) return respond({ready:false, reason:"UniqueReplyControlsRequired"});
        prepared = {id: job.item_id, ...observed, button:buttons[0], text: job.payload.text};
        return respond({ready: true});
      }
      if (message.type === "ap-submit") {
        if (!prepared || prepared.id !== job.item_id || used.has(job.item_id) ||
            !prepared.editor.isConnected || !prepared.button.isConnected ||
            (prepared.editor.value ?? text(prepared.editor)) !== prepared.text ||
            prepared.button.disabled || prepared.button.getAttribute("aria-disabled") === "true" ||
            !visible(prepared.button) || targetKey(location.href) !== targetKey(job.payload.target)) {
          return respond({submitted: false});
        }
        if (location.hostname === "www.facebook.com" && [...prepared.scope.querySelectorAll('span,[dir=auto]')].some(node => (
          visible(node) && !node.contains(prepared.editor) && !prepared.editor.contains(node) && normalize(text(node)) === normalize(prepared.text)
        ))) return respond({submitted: false});
        used.add(job.item_id);
        prepared.button.click();
        return respond({submitted: true});
      }
      respond({ready: false});
    } catch {
      respond({ready: false, waiting: document.readyState !== "complete"});
    }
  });
})();
