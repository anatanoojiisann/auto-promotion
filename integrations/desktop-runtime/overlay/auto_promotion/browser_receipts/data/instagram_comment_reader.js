// The host prepends the validated frozen input. This reader performs navigation and DOM reads only.
const origin = 'https://www.instagram.com';
const postPath = '/p/' + input.target + '/';
const post = origin + postPath;
const stampSelector = 'a[href*="/c/"] time[datetime]';

async function read(url, expectedId) {
    await page.goto(url, {waitUntil: 'commit', timeout: 12000});
    const selector = expectedId ? 'a[href*="/c/' + expectedId + '/"] time[datetime]' : stampSelector;
    await page.locator(selector + ':visible').first().waitFor({state: 'visible', timeout: 15000});
    return await page.evaluate(({input, postPath, expectedId}) => {
        const visible = el => el.getBoundingClientRect().width > 0;
        if (location.origin !== 'https://www.instagram.com' || !location.pathname.startsWith(postPath)) {
            throw Error('Unexpected Instagram page');
        }
        if (expectedId) {
            const ids = new URL(location.href).searchParams.getAll('comment_id');
            if (ids.length !== 1 || ids[0] !== expectedId) throw Error('Instagram ID link changed');
        }
        const handle = input.identity.slice(1).toLowerCase();
        const profiles = [...document.querySelectorAll('a[href]')].filter(visible);
        const ownProfile = profiles.some(a => a.pathname.toLowerCase() === '/' + handle + '/'
            && !a.closest('main,[role=main],article') && a.querySelector('img')?.alt.toLowerCase().startsWith(handle));
        const postAuthor = profiles.some(a => a.pathname.toLowerCase() === '/' + input.postAuthor.toLowerCase() + '/'
            && a.closest('main,[role=main],article') && a.textContent.trim().toLowerCase() === input.postAuthor.toLowerCase());
        if (!ownProfile || !postAuthor) throw Error('Instagram account or original post author unavailable');
        const rows = new Map();
        for (const stamp of document.querySelectorAll('a[href*="/c/"] time[datetime]')) {
            if (!visible(stamp)) continue;
            const anchor = stamp.closest('a');
            const nativePath = anchor.pathname;
            const match = /^\/(?:p|reel)\/([A-Za-z0-9_-]+)\/c\/([1-9][0-9]{0,23})\/?$/.exec(nativePath);
            if (!match || match[1] !== input.target || anchor.origin !== location.origin) continue;
            const id = match[2];
            for (let el = anchor.parentElement, depth = 0; el && depth < 12; el = el.parentElement, ++depth) {
                if (el.querySelectorAll('a[href*="/c/"] time[datetime]').length !== 1) break;
                const authors = [...el.querySelectorAll('a[href]')].filter(a => {
                    const user = /^\/([A-Za-z0-9_.]{1,30})\/$/.exec(a.pathname);
                    return user && a.origin === location.origin && user[1].toLowerCase() === a.innerText.trim().toLowerCase();
                });
                const bodies = [...el.querySelectorAll('span[dir=auto]')].filter(s =>
                    visible(s) && !s.closest('a') && !s.querySelector('a,time') && s.innerText.trim());
                const texts = [...new Set(bodies.map(s => s.innerText.trim()))];
                if (authors.length !== 1 || texts.length !== 1) continue;
                const value = {id, author: authors[0].innerText.trim(), text: texts[0],
                    nativePath, created: Date.parse(stamp.dateTime) / 1000};
                if (!Number.isFinite(value.created)) break;
                if (rows.has(id) && JSON.stringify(rows.get(id)) !== JSON.stringify(value)) throw Error('Conflicting rows');
                rows.set(id, value);
                break;
            }
        }
        if (!rows.size || rows.size > 128) throw Error('Unusable Instagram comment list');
        return [...rows.values()];
    }, {input, postPath, expectedId: expectedId || null});
}

function same(a, b) {
    return b && a.id === b.id && a.text === b.text && a.author === b.author && a.created === b.created
        && a.nativePath === b.nativePath;
}

try {
    let rows = await read(post);
    const mine = row => '@' + row.author.toLowerCase() === input.identity.toLowerCase() && row.text === input.text;
    let item;
    if (input.before === null) {
        if (rows.some(mine)) throw Error('Frozen comment already exists');
        item = rows[0];
    } else {
        const matches = rows.filter(mine);
        if (matches.length !== 1 || input.before.includes(matches[0].id)) return {
            found:false, candidate_count:rows.length, matching_count:matches.length,
            coverage:'visible_comments_only', reason:matches.length === 1 ? 'id_in_baseline' : 'no_unique_visible_match'};
        item = matches[0];
    }
    // Match the platform's native timestamp link, then independently reopen the
    // original post with this exact comment ID and compare the complete record.
    if (item.nativePath !== postPath + 'c/' + item.id + '/') throw Error('Instagram native ID link differs');
    const canonical = post + '?comment_id=' + item.id;
    const byQuery = (await read(canonical, item.id)).find(row => row.id === item.id);
    if (!same(item, byQuery)) throw Error('Instagram ID readback differs');
    if (input.before === null) return {ids: rows.map(row => row.id), roundtrip_id:item.id,
        samples: rows.map(({id, author, text}) => ({id, author, text}))};
    return {found:true, id:item.id, author:'@' + item.author, text:item.text, created:item.created,
        link:canonical, native_link:origin + item.nativePath};
} finally {
    await page.close();
}
