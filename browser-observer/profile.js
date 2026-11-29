(() => {
  const cleanPath = (path) => path.replace(/\/$/, "");
  const unverified = (diagnostic) => ({status: "identity_unverified", diagnostic});
  const visible = (element) => (
    element.getClientRects().length > 0 && getComputedStyle(element).visibility === "visible"
  );
  const normalized = (value) => (value || "").trim().replace(/\s+/g, " ").toLowerCase();
  const hasLink = (path) => [...document.querySelectorAll("a[href]")].some((link) => {
    const url = new URL(link.href, location.href);
    return url.origin === location.origin && cleanPath(url.pathname) === cleanPath(path) && visible(link);
  });
  const sameProfile = (url) => (
    cleanPath(location.pathname) === cleanPath(url.pathname)
    && (url.pathname !== "/profile.php" ||
        new URLSearchParams(location.search).get("id") === url.searchParams.get("id"))
  );

  function inspectMeta(expected) {
    if (expected.origin !== location.origin) return unverified("profile_origin_changed");
    if (/^\/(challenge|checkpoint|captcha)(\/|$)/i.test(location.pathname)) {
      return {status: "platform_verification"};
    }
    if (/^\/(accounts\/login|login)(\.php|\/|$)/i.test(location.pathname)) {
      return {status: "login_required"};
    }
    if (location.hostname === "www.instagram.com") {
      const ownsPage = hasLink(location.pathname) && hasLink("/accounts/edit/") && hasLink("/archive/stories/");
      if (!ownsPage) return unverified("instagram_owner_controls_missing");
      return sameProfile(expected) ? {status: "verified"} : {status: "account_mismatch"};
    }
    if (location.hostname === "www.facebook.com") {
      const controls = [...document.querySelectorAll('main button, main [role="button"], [role="main"] button, [role="main"] [role="button"]')]
        .filter(visible).map((node) => ({node, labels: [normalized(node.getAttribute("aria-label")), normalized(node.textContent)]}));
      const edits = controls.filter(({labels}) => labels.some((s) => /^(edit profile|编辑个人主页|编辑个人资料|編輯個人檔案|編輯個人資料)$/i.test(s)));
      const stories = controls.filter(({labels}) => labels.some((s) => /^(add to story|添加到快拍|新增到限時動態)$/i.test(s)));
      const ownsPage = edits.some((edit) => stories.some((story) => (
        !edit.node.contains(story.node) && !story.node.contains(edit.node)
      )));
      if (!sameProfile(expected)) {
        return ownsPage
          ? {status: "account_mismatch", diagnostic: "facebook_profile_address_changed"}
          : unverified("facebook_profile_address_changed");
      }
      if (ownsPage) return {status: "verified"};
      if (edits.length && !stories.length) return unverified("facebook_story_control_missing");
      if (stories.length && !edits.length) return unverified("facebook_edit_control_missing");
      return unverified("facebook_owner_controls_missing");
    }
    return unverified("profile_origin_changed");
  }

  function inspectX(expected) {
    if (location.origin !== "https://x.com" || expected.origin !== location.origin) {
      return unverified("profile_origin_changed");
    }
    if (/^\/(account\/access|i\/flow\/(challenge|verify|verification))(\/|$)/i.test(location.pathname)) {
      return {status: "platform_verification"};
    }
    if (/^\/i\/flow\/login(\/|$)/i.test(location.pathname)) return {status: "login_required"};
    const switcher = document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]');
    const profile = document.querySelector('a[data-testid="AppTabBar_Profile_Link"][href]');
    if (!switcher || !profile || !visible(switcher) || !visible(profile)) {
      return unverified("x_identity_controls_missing");
    }
    // Compact navigation can hide the handle while keeping it in the switcher's DOM.
    const handles = new Set(((switcher.textContent || "").match(/@[a-z0-9_]{1,15}(?![a-z0-9_])/gi) || [])
      .map((value) => value.slice(1).toLowerCase()));
    const href = new URL(profile.href, location.href);
    const identity = cleanPath(href.pathname).slice(1).toLowerCase();
    if (href.origin !== location.origin || !/^[a-z0-9_]{1,15}$/.test(identity)
        || (handles.size !== 0 && (handles.size !== 1 || !handles.has(identity)))) {
      return unverified("x_identity_controls_disagree");
    }
    const activePath = "/" + identity;
    const profilePath = cleanPath(expected.pathname).toLowerCase();
    const currentPath = cleanPath(location.pathname).toLowerCase();
    if (handles.size === 0) {
      // Some layouts render no handle at all. Require the owner-only action on
      // the same profile as the signed-in navigation link in that case.
      const editProfile = document.querySelector('a[data-testid="editProfileButton"][href="/settings/profile"]');
      if (!editProfile || !visible(editProfile) || currentPath !== activePath) {
        return unverified("x_identity_controls_missing");
      }
    }
    if (activePath !== profilePath) {
      return {status: "account_mismatch", diagnostic: "x_active_handle_mismatch", observed_identity: identity};
    }
    if (currentPath !== profilePath) {
      return unverified("x_profile_address_changed");
    }
    return {status: "verified", observed_identity: identity};
  }

  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== chrome.runtime.id || message?.type !== "observe-auto-promotion-identity") return;
    const expected = new URL(message.profileUrl);
    const result = expected.hostname === "x.com" ? inspectX(expected) : inspectMeta(expected);
    respond({...result, observed_at: Date.now() / 1000});
  });
})();
