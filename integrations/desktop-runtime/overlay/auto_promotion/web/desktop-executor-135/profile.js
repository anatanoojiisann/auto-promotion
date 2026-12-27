(() => {
  globalThis.__apProfileBuild = "a0f3b8420fba646a76c8d59cdbe395c030b1b23634fd2f6174cbaeada7657fed";
  const cleanPath = (path) => path.replace(/\/$/, "");
  const visible = (element) => (
    element.getClientRects().length > 0 && getComputedStyle(element).visibility === "visible"
  );
  const label = (element) => (
    element.getAttribute("aria-label") || element.textContent || ""
  ).trim().replace(/\s+/g, " ");
  const hasLink = (path) => [...document.querySelectorAll("a[href]")].some((link) => {
    const url = new URL(link.href, location.href);
    return url.origin === location.origin && cleanPath(url.pathname) === cleanPath(path) && visible(link);
  });
  const sameProfile = (url) => (
    cleanPath(location.pathname) === cleanPath(url.pathname)
    && (url.pathname !== "/profile.php" ||
        new URLSearchParams(location.search).get("id") === url.searchParams.get("id"))
  );

  function inspect(expected, identity) {
    if (expected.origin !== location.origin) return "identity_unverified";
    if (/^\/(challenge|checkpoint|captcha)(\/|$)/i.test(location.pathname)) {
      return "platform_verification";
    }
    if (/^\/(accounts\/login|login)(\.php|\/|$)/i.test(location.pathname)) {
      return "login_required";
    }
    if (location.hostname === "www.instagram.com") {
      const ownsPage = hasLink(location.pathname) && hasLink("/accounts/edit/") && hasLink("/archive/stories/");
      if (ownsPage) return sameProfile(expected) ? "verified" : "account_mismatch";
    }
    if (location.hostname === "www.facebook.com") {
      const ownerLinks = [...document.querySelectorAll('[data-pagelet="ProfileActions"]')]
        .filter(group => visible(group) && !group.closest('article, [role="article"], nav, [role="navigation"], [role="dialog"], [aria-hidden="true"], [inert]'))
        .some(group => {
          const links = [...group.querySelectorAll('a[href]')].filter(visible).map(link => new URL(link.href));
          const edit = links.some(url => url.origin === location.origin && url.pathname === "/profile.php"
            && url.searchParams.get("id") === identity && url.searchParams.has("fb_profile_edit_entry_point"));
          const story = links.some(url => url.origin === location.origin && cleanPath(url.pathname) === "/stories/create");
          return edit && story;
        });
      if (ownerLinks) return sameProfile(expected) ? "verified" : "account_mismatch";
      // Some Facebook layouts render owner actions as links without the
      // ProfileActions pagelet. Keep the same owner-only URL checks, exact
      // labels and exclusions, and require both actions in the same main area.
      const excluded = 'article, [role="article"], nav, [role="navigation"], [role="dialog"], [aria-hidden="true"], [inert]';
      const links = [...document.querySelectorAll('main a[href], [role="main"] a[href]')]
        .filter(node => visible(node) && node.closest('main,[role="main"]') && !node.closest(excluded))
        .flatMap(node => {
          try { return [{node, url: new URL(node.href, location.href), name: label(node)}]; }
          catch { return []; }
        });
      const edits = links.filter(({url, name}) => url.origin === location.origin && url.pathname === "/profile.php"
        && url.searchParams.get("id") === identity && url.searchParams.has("fb_profile_edit_entry_point")
        && /^(edit profile|编辑个人主页|编辑个人资料|編輯個人檔案|編輯個人資料)$/i.test(name));
      const stories = links.filter(({url, name}) => url.origin === location.origin
        && cleanPath(url.pathname) === "/stories/create" && /^(add to story|添加到快拍|新增到限時動態)$/i.test(name));
      const ownsMain = edits.some(edit => stories.some(story =>
        edit.node.closest('main,[role="main"]') === story.node.closest('main,[role="main"]')
        && !edit.node.contains(story.node) && !story.node.contains(edit.node)));
      if (ownsMain) return sameProfile(expected) ? "verified" : "account_mismatch";
      const controls = [...document.querySelectorAll('main [role="button"], [role="main"] button, [role="main"] [role="button"]')]
        .filter(visible).map(label);
      const canEdit = controls.some((s) => /^(edit profile|编辑个人主页|編輯個人檔案)$/i.test(s));
      const canCreateStory = controls.some((s) => /^(add to story|添加到快拍|新增到限時動態)$/i.test(s));
      if (canEdit && canCreateStory) return sameProfile(expected) ? "verified" : "account_mismatch";
    }
    return "identity_unverified";
  }

  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== chrome.runtime.id || message?.type !== "observe-auto-promotion-identity") return;
    const status = inspect(new URL(message.profileUrl), message.identity);
    respond({status, observed_at: Date.now() / 1000});
  });
})();
