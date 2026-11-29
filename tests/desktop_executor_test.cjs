"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const packageRoot = path.resolve(__dirname, "../src/auto_promotion/web");
function page() {
  let listener, clicks = 0;
  class TextArea {
    set value(value) {this.content = value;}
    get value() {return this.content || "";}
    focus() {}
    dispatchEvent() {}
    getClientRects() {return [{}];}
  }
  const editor = new TextArea();
  editor.tagName = "TEXTAREA"; editor.isConnected = true;
  const button = {innerText: "Post", disabled: false, isConnected: true,
    getAttribute: () => null, getClientRects: () => [{}], click: () => {clicks++;}};
  const url = "https://www.facebook.com/example/posts/123456";
  const article = {innerText: "Sample Creator: How do I animate my original photo?", getClientRects: () => [{}],
    querySelectorAll(selector) {
      if (selector === "a[href]") return [{href: url}];
      if (selector.startsWith("textarea")) return [editor];
      return [button];
    },
    querySelector() {return {textContent: "How do I animate my original photo?"};}
  };
  const dialog = {
    getClientRects: () => [{}],
    contains: () => false,
    querySelectorAll(selector) {
      if (selector === 'article,[role="article"]') return [article];
      if (selector.startsWith("textarea")) return [editor];
      if (selector === "button,[role=button]") return [button];
      return [];
    },
  };
  const context = {URL, Set, Date, HTMLTextAreaElement: TextArea, Event: class {},
    location: new URL(url), getComputedStyle: () => ({visibility: "visible"}),
    document: {readyState: "complete", querySelectorAll: (selector) => selector === '[role="dialog"]' ? [dialog] : []},
    chrome: {runtime: {id: "extension", onMessage: {addListener(fn) {listener = fn;}}}}};
  vm.runInNewContext(fs.readFileSync(path.join(packageRoot, "desktop-executor/executor.js"), "utf8"), context);
  const job = {item_id: "item-1", payload: {target: url, action: "comment", recipient_id: "Sample Creator", text: "Use the same frame as an image reference."}};
  function send(type, data = job, sender = "extension") {
    let response;
    listener({type, job: data, config: {identity: "123", profileUrl: "https://www.facebook.com/profile.php?id=123"}},
             {id: sender}, (value) => {response = value;});
    return response;
  }
  return {send, job, editor, button, context, clicks: () => clicks};
}
{
  const p = page();
  assert.equal(p.send("ap-submit").submitted, false);
  assert.equal(p.send("ap-inspect-context").ready, true);
  assert.equal(p.send("ap-fill").ready, true);
  assert.equal(p.editor.value, p.job.payload.text);
  assert.equal(p.send("ap-submit").submitted, true);
  assert.equal(p.send("ap-submit").submitted, false);
  assert.equal(p.clicks(), 1);
}
{
  const p = page();
  p.send("ap-fill");
  p.editor.value = "unexpected edit";
  assert.equal(p.send("ap-submit").submitted, false);
  p.context.location = new URL("https://www.facebook.com/example/posts/999");
  assert.equal(p.send("ap-inspect-context").ready, false);
  assert.equal(p.clicks(), 0);
  assert.equal(p.send("ap-submit", p.job, "other-extension"), undefined);
}
{
  const p = page();
  p.send("ap-fill");
  p.button.isConnected = false;
  assert.equal(p.send("ap-submit").submitted, false);
  p.button.isConnected = true;
  p.button.disabled = true;
  assert.equal(p.send("ap-submit").submitted, false);
  assert.equal(p.clicks(), 0);
}
async function workbench() {
  const elements = new Map(), requests = [];
  const $ = (selector) => {
    if (!elements.has(selector)) elements.set(selector, {innerHTML: "", textContent: "", value: "",
      querySelector: () => ({disabled: false})});
    return elements.get(selector);
  };
  const view = {runtime: {release_id: "test", source_fingerprint: "a".repeat(64)}, notices: [],
                executors: [], discovery: [], experiments: [], accounts: [], tasks: [], read_contention: []};
  const api = async (url, method = "GET", body) => {
    assert.equal(typeof method, "string");
    requests.push({url, method, body});
    if (url === "/local/overview") return view;
    return {revision: 1, extension_directory: "fixture"};
  };
  const context = {$, api, esc: String, fmt: String, toast: () => {}, state: {accounts: []},
    FormData: class {constructor(form) {return Object.entries(form.data);}},
    document: {querySelectorAll: () => []}, setInterval: () => {}};
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(packageRoot, "local-operations.js"), "utf8"), context);
  await context.renderLocalOperations();
  const form = $("#experiment-create");
  form.data = {name: "experiment", project_id: "aurax", product_kind: "app"};
  await form.onsubmit({preventDefault() {}, currentTarget: form});
  const sent = requests.find(r => r.url === "/local/experiments");
  assert.equal(sent.method, "POST");
  assert.equal(sent.body.project_id, "aurax");
}
workbench().then(() => console.log("desktop submit boundaries and workbench API tests passed"))
  .catch(error => {console.error(error);process.exitCode = 1;});
