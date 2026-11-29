const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync(require('node:path').join(__dirname, '../src/auto_promotion/web/desktop-executor/executor.js'), 'utf8');
const url = 'https://www.facebook.com/groups/123/posts/456/';
const job = {item_id:'item-1', payload:{action:'comment',target:url,recipient_id:'Sample Creator',text:'A relevant reply'}};

function fixture(options = {}) {
  let listener, clicked = 0, draft = '', buttonAvailable = false;
  const visible = {getClientRects:()=>[{}],isConnected:true};
  const draftNode = {...visible, get innerText(){return draft}, contains:()=>false};
  const editor = {...visible,tagName:'DIV',get innerText(){return draft},focus(){},getAttribute:()=>null,contains:node=>node===draftNode};
  const link = {href:url};
  const article = {...visible,innerText:options.author || 'Sample Creator asked a question',querySelector:()=>({innerText:'The creator asks a question'}),querySelectorAll:s=>s==='a[href]'?[link]:[]};
  const button = {...visible,disabled:false,getAttribute:name=>name==='aria-label'?'发布评论':null,click:()=>{clicked++}};
  const dialog = {...visible,contains:()=>false,querySelectorAll:selector=>{
    if(selector==='article,[role="article"]') return [article];
    if(selector==='textarea,[contenteditable=true][role=textbox]') return [editor];
    if(selector==='button,[role=button]') return buttonAvailable?[button]:[];
    if(selector==='span,[dir=auto]') return options.duplicate ? [{...visible,innerText:job.payload.text,contains:()=>false}] : draft ? [draftNode] : [];
    return [];
  }};
  const document = {querySelectorAll:selector=>selector==='[role="dialog"]'?[dialog]:[],execCommand:(action,_unused,value)=>{if(action==='insertText'){draft=value;}}};
  vm.runInNewContext(source,{URL,document,location:new URL(url),getComputedStyle:()=>({visibility:'visible'}),chrome:{runtime:{id:'test',onMessage:{addListener:f=>{listener=f;}}}}});
  const send=type=>{let result;listener({type,job,config:{identity:'1'}},{id:'test'},x=>{result=x;});return result;};
  return {send,enableButton:()=>{buttonAvailable=true;},get clicked(){return clicked;}};
}
test('binds the target author and allows a button that appears after filling',()=>{
  const f=fixture(); assert.equal(f.send('ap-inspect-context').ready,true);
  assert.equal(f.send('ap-fill').waiting,true); f.enableButton(); assert.equal(f.send('ap-fill').ready,true);
  assert.equal(f.send('ap-submit').submitted,true); assert.equal(f.clicked,1);
  assert.equal(f.send('ap-submit').submitted,false); assert.equal(f.clicked,1);
});
test('rejects a dialog for a different author',()=>assert.equal(fixture({author:'Other author'}).send('ap-inspect-context').reason,'UniqueTargetDialogRequired'));
test('waits for the exact target dialog to finish loading',()=>assert.equal(fixture({author:'Other author'}).send('ap-inspect-context').waiting,true));
test('does not submit without a prepared button',()=>{const f=fixture(); assert.equal(f.send('ap-submit').submitted,false); assert.equal(f.clicked,0);});
test('refuses a duplicate comment already visible in the dialog',()=>assert.equal(fixture({duplicate:true}).send('ap-inspect-context').reason,'PossibleDuplicateReply'));
