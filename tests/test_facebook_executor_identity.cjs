const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../src/auto_promotion/web/desktop-executor/profile.js'), 'utf8');
const profile = 'https://www.facebook.com/sample.creator/';
const link = href => ({href, getClientRects:()=>[{}]});

function inspect({identity='100000000000001', page=profile, links}={}) {
  const group = {getClientRects:()=>[{}], closest:()=>null, querySelectorAll:()=>links ?? [
    link('https://www.facebook.com/profile.php?id=100000000000001&fb_profile_edit_entry_point=profile_action'),
    link('https://www.facebook.com/stories/create/'),
  ]};
  const document = {querySelectorAll:selector=>selector === '[data-pagelet="ProfileActions"]' ? [group] : []};
  let listener;
  vm.runInNewContext(source, {URL, URLSearchParams, document, location:new URL(page), getComputedStyle:()=>({visibility:'visible'}), chrome:{runtime:{id:'test',onMessage:{addListener:f=>{listener=f;}}}}});
  let result;
  listener({type:'observe-auto-promotion-identity',profileUrl:profile,identity},{id:'test'}, value=>{result=value;});
  return result.status;
}
test('recognizes matching owner links with a matching account ID',()=>assert.equal(inspect(), 'verified'));
test('rejects links for another account',()=>assert.equal(inspect({identity:'123'}), 'identity_unverified'));
test('rejects absent owner story control',()=>assert.equal(inspect({links:[link('https://www.facebook.com/profile.php?id=100000000000001&fb_profile_edit_entry_point=x')]}), 'identity_unverified'));
test('detects a profile mismatch',()=>assert.equal(inspect({page:'https://www.facebook.com/another/'}), 'account_mismatch'));
test('detects platform checkpoints',()=>assert.equal(inspect({page:'https://www.facebook.com/checkpoint/'}), 'platform_verification'));
