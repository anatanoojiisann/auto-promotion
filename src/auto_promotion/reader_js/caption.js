(targetUrl) => {
  const u = new URL(targetUrl);
  if (location.origin !== 'https://www.facebook.com' || u.origin !== location.origin ||
      location.pathname.replace(/\/$/,'') !== u.pathname.replace(/\/$/,'') ||
      /(?:comment_id|reply_comment_id|multi_permalinks|story_fbid|fbid)=/.test(location.search)) return false;
  const vis = n => !!n.getClientRects().length && getComputedStyle(n).visibility !== 'hidden';
  const mains = [...new Set([...document.querySelectorAll('main,[role=main]')])].filter(vis);
  if (mains.length !== 1 || [...document.querySelectorAll('[role=dialog]')].some(vis)) return false;
  const buttons = [...mains[0].querySelectorAll('button,[role=button]')].filter(vis).filter(n => {
    const label=(n.innerText || n.getAttribute('aria-label') || '').trim();
    return /^(?:展开|展開|See more|Show more|查看更多)$/i.test(label) &&
           !n.closest('article,[role=article],a,form,[role=link],[contenteditable=true],nav,[role=navigation]') &&
           !n.querySelector('a,button,input') &&
           !n.disabled && n.getAttribute('aria-disabled') !== 'true';
  });
  if (buttons.length !== 1) return false;
  buttons[0].click();
  return true;
}
