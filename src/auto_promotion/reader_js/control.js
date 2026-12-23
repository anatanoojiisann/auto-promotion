  function reelCommentControl(main) {
    const label = n => (n.getAttribute("aria-label") || "").replace(/\s+/g," ").trim();
    const shown = n => {
      const box = n.getBoundingClientRect();
      const x = box.left + box.width/2, y = box.top + box.height/2;
      return box.width > 0 && box.height > 0 && x >= 0 && y >= 0 && x < innerWidth && y < innerHeight &&
        getComputedStyle(n).visibility !== "hidden" && n.contains(document.elementFromPoint(x,y));
    };
    const buttons = '[role="button"][aria-label],button[aria-label]';
    const candidates = [...main.querySelectorAll(buttons)].filter(n => {
      const counted = /^(?:(?:留言|评论|評論)[,，] ?[\d,.]+\s*(?:則留言|条评论|則評論)|(?:comments?[,，] ?)?[\d,.]+\s+comments?)$/i.test(label(n));
      const plain = /^(?:留言|评论|評論|查看留言|查看评论|comments?|view comments|show comments)$/i.test(label(n));
      if (!(counted || plain) || n.disabled || n.form || n.isContentEditable ||
          n.closest('form,a,[contenteditable=true],[role="textbox"],[aria-disabled="true"],[aria-hidden="true"],[inert]') ||
          n.getAttribute("aria-expanded") === "true" || n.getAttribute("aria-pressed") === "true" || !shown(n)) return false;
      if (counted) return true;
      // The active card may have a bare label while a preloaded card has a count.
      // Require its own on-screen Like + Share toolbar without an editor.
      let p = n.parentElement;
      for (let i=0; p && p!==main && i<8; i++,p=p.parentElement) {
        if (p.querySelector('form,textarea,[contenteditable=true],[role=textbox]')) return false;
        const labels = [...p.querySelectorAll(buttons)].filter(shown).map(label);
        if (labels.some(s=>/^(?:讚|赞|Like)(?:$|[,，])/i.test(s)) &&
            labels.some(s=>/^(?:分享|Share)(?:$|[,，])/i.test(s))) return true;
      }
      return false;
    });
    return candidates.length === 1 ? candidates[0] : null;
  }
