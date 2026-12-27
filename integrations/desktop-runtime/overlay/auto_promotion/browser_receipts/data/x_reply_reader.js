// Navigate only to public X pages. Read the reply's parent from the page's own TweetDetail response.
const origin = 'https://x.com';
const handle = input.identity.slice(1);
const original = new URL(input.target_url);
if (original.origin !== origin || original.pathname !== '/' + input.target_author.slice(1) + '/status/' + input.target_id)
    throw Error('Invalid frozen X post');

async function articles() {
    return await page.locator('article[data-testid="tweet"]').evaluateAll(all => all.map(article => {
        const stamp = article.querySelector('a[href*="/status/"] time[datetime]');
        const path = stamp?.closest('a')?.pathname || '';
        const native = /^\/([A-Za-z0-9_]{1,15})\/status\/([1-9][0-9]{0,23})$/.exec(path);
        const body = article.querySelector('[data-testid="tweetText"]');
        const author = article.querySelector('[data-testid="User-Name"]')?.innerText || '';
        if (!native || !body || !new RegExp('@' + native[1] + '\\b', 'i').test(author)) return null;
        // X puts line breaks in visible text. Retain them for exact body comparison.
        return {id:native[2], author:native[1], text:body.innerText, created:Date.parse(stamp.dateTime)/1000};
    }).filter(Boolean));
}

function records(object, id, out) {
    if (!object || typeof object !== 'object') return;
    if (object.rest_id === id && object.legacy && object.core?.user_results?.result) {
        const user = object.core.user_results.result;
        out.push({id, author:user.core?.screen_name || user.legacy?.screen_name,
                  parent:object.legacy.in_reply_to_status_id_str || null, created:Date.parse(object.legacy.created_at)/1000});
        return;
    }
    for (const value of Object.values(object)) records(value, id, out);
}

async function detail(actor, id) {
    const endpoint = origin + '/' + actor + '/status/' + id;
    const response = page.waitForResponse(r => {
        const u = new URL(r.url());
        return u.origin === origin && u.pathname.endsWith('/TweetDetail') && r.request().method() === 'GET';
    }, {timeout:14000}).catch(()=>null);
    await page.goto(endpoint,{waitUntil:'domcontentloaded',timeout:15000});
    await page.locator('article:has(a[href*="/status/' + id + '"] time)').first().waitFor({state:'visible',timeout:9000});
    const wire = await response;
    if (!wire || wire.status() !== 200) throw Error('X detail unavailable');
    const candidates = [];
    records(await wire.json(), id, candidates);
    if (!candidates.length || candidates.some(v => JSON.stringify(v) !== JSON.stringify(candidates[0])))
        throw Error('Ambiguous X object');
    const native = candidates[0];
    const visible = (await articles()).filter(x => x.id === id && x.author.toLowerCase() === actor.toLowerCase());
    if (visible.length !== 1 || typeof native.author !== 'string' || native.author.toLowerCase() !== actor.toLowerCase()
            || !Number.isFinite(native.created) || native.created !== visible[0].created) throw Error('X detail differs from visible post');
    return {...visible[0], parent:native.parent};
}

async function ownReplies() {
    await page.goto(origin + '/' + handle + '/with_replies',{waitUntil:'domcontentloaded',timeout:15000});
    await page.locator('article[data-testid="tweet"]').first().waitFor({state:'visible',timeout:9000});
    if (new URL(page.url()).pathname.toLowerCase() !== '/' + handle.toLowerCase() + '/with_replies') throw Error('X profile changed');
    const own = (await articles()).filter(v => v.author.toLowerCase() === handle.toLowerCase());
    if (!own.length || new Set(own.map(r=>r.id)).size !== own.length) throw Error('No unique profile baseline');
    return own;
}

try {
    if (input.before === null) {
        const post = await detail(input.target_author.slice(1), input.target_id);
        if (post.text.replace(/\s+/g, " ").trim() !== input.target_text.replace(/\s+/g, " ").trim())
            throw Error('X original text differs');
        const own = await ownReplies();
        if (own.some(r=>r.text === input.text)) throw Error('Matching X reply already exists');
        const ids = own.map(r=>r.id);
        // Prove that this independent session can read a genuine reply's native parent before permitting input.
        for (const sample of own.slice(0,3)) {
            const roundtrip = await detail(handle, sample.id);
            if (roundtrip.text === sample.text && /^[1-9][0-9]{0,23}$/.test(roundtrip.parent || ''))
                return {ids,sample_id:sample.id,sample_parent:roundtrip.parent};
        }
        throw Error('No independently readable X reply');
    }
    let matches;
    for (let i=0;i<3;i++) {
        matches = (await ownReplies()).filter(r=>r.text === input.text);
        if (matches.length) break;
    }
    if (!matches.length) return {found:false,reason:'not_found'};
    if (matches.length !== 1) return {found:false,reason:'duplicate_match'};
    if (input.before.includes(matches[0].id)) return {found:false,reason:'baseline_id'};
    const seen = matches[0];
    const current = await detail(handle,seen.id);
    if (current.parent !== input.target_id) return {found:false,reason:'parent_mismatch'};
    if (seen.created !== current.created || current.text !== input.text) return {found:false,reason:'detail_mismatch'};
    return {found:true,id:seen.id,author:'@'+handle,parent:current.parent,text:current.text,
            created:current.created,link:origin+'/'+handle+'/status/'+seen.id};
} finally { await page.close(); }
