import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const source = readFileSync(new URL("../browser-observer/profile.js", import.meta.url), "utf8");
const expected = "https://x.com/sample_creator";

function observe({
  url = "https://x.com/Sample_Creator",
  profileHref = "/Sample_Creator",
  visibleText = "",
  switcherText = visibleText,
  ownerLink = false,
} = {}) {
  function element(properties) {
    return {...properties, getClientRects: () => [{}]};
  }

  const elements = {
    '[data-testid="SideNav_AccountSwitcher_Button"]': element({
      innerText: visibleText, textContent: switcherText,
    }),
    'a[data-testid="AppTabBar_Profile_Link"][href]': element({href: profileHref}),
    'a[data-testid="editProfileButton"][href="/settings/profile"]': ownerLink ? element({}) : null,
  };
  let listener;
  runInNewContext(source, {
    URL,
    location: new URL(url),
    document: {querySelector: (selector) => elements[selector] ?? null},
    getComputedStyle: () => ({visibility: "visible"}),
    chrome: {runtime: {id: "test", onMessage: {addListener: (handler) => { listener = handler; }}}},
  });
  let result;
  listener({type: "observe-auto-promotion-identity", profileUrl: expected}, {id: "test"},
    (value) => { result = value; });
  const {observed_at, ...identity} = result;
  return identity;
}

test("compact navigation verifies a handle hidden from rendered text", () => {
  assert.deepEqual(observe({switcherText: "Sample Creator @Sample_Creator"}), {
    status: "verified", observed_identity: "sample_creator",
  });
});

test("an avatar-only menu verifies through the Profile link and the owner action", () => {
  assert.deepEqual(observe({ownerLink: true}), {status: "verified", observed_identity: "sample_creator"});
  assert.equal(observe().status, "identity_unverified");
  assert.equal(observe({ownerLink: true, url: "https://x.com/another_user"}).status, "identity_unverified");
});

test("another signed-in account is detected even while visiting the expected profile", () => {
  assert.deepEqual(observe({profileHref: "/another_user", switcherText: "@Another_User"}), {
    status: "account_mismatch", diagnostic: "x_active_handle_mismatch", observed_identity: "another_user",
  });
});

test("the owner action cannot override conflicting account evidence", () => {
  assert.equal(observe({ownerLink: true, switcherText: "@Another_User"}).diagnostic, "x_identity_controls_disagree");
  assert.equal(observe({ownerLink: true, profileHref: "https://example.com/Sample_Creator"}).status, "identity_unverified");
});

test("login and verification pages never establish an identity", () => {
  assert.equal(observe({url: "https://x.com/i/flow/login", ownerLink: true}).status, "login_required");
  assert.equal(observe({url: "https://x.com/account/access", ownerLink: true}).status, "platform_verification");
});
