// Read only the original Facebook group post and its native comment permalinks.
const url = new URL(input.target_url);
const m = /^\/groups\/([A-Za-z0-9_.-]{1,128})\/posts\/([1-9][0-9]{0,24})\/?$/.exec(url.pathname);
if (url.protocol !== 'https:' || !['www.facebook.com','facebook.com'].includes(url.host)
    || url.search || url.hash || !m || m[2] !== input.target_id
    || !/^facebook:[1-9][0-9]{0,24}$/.test(input.identity)
    || typeof input.target_author !== 'string' || !input.target_author
    || typeof input.target_text !== 'string' || input.target_text.trim().length < 8
    || typeof input.text !== 'string' || !input.text.trim()
    || !(input.before === null || (Array.isArray(input.before) && input.before.every(v => /^[1-9][0-9]{0,24}$/.test(v)))))
    throw Error('Invalid frozen Facebook context');
const post = url.origin + url.pathname;
const identity = input.identity.slice('facebook:'.length);

async function snapshot(commentId) {
    const destination = post + (commentId ? '?comment_id=' + commentId : '');
    await page.goto(destination, {waitUntil:'domcontentloaded',timeout:25000});
    await page.locator('a[href*="/posts/' + input.target_id + '"]').first()
        .waitFor({state:'attached',timeout:15000});
    await page.getByText(input.target_text, {exact:false}).first()
        .waitFor({state:'attached',timeout:12000});
    // The post body can precede its comments. Wait inside the post's dialog;
    // global comment links may belong to notifications or a different post.
    await page.locator('[role="dialog"]').filter({hasText:input.target_text}).last()
        .locator('a[href*="comment_id="]').first().waitFor({state:'attached',timeout:18000});
    return page.evaluate(({postId, postPath, author, body}) => {
        const normal = value => String(value || '').replace(/\s+/g,' ').trim();
        const samePath = path => path.replace(/\/+$/,'') === postPath.replace(/\/+$/,'');
        if (!['www.facebook.com','facebook.com'].includes(location.hostname) || !samePath(location.pathname))
            throw Error('Facebook navigated away from the original post');
        const headings = [normal(author)+' 的帖子', normal(author)+' 的貼文', normal(author)+' 的贴文',
                          normal(author)+"'s post", normal(author)+'’s post'];
        const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(d =>
            d.getClientRects().length && [...d.querySelectorAll('[role="heading"],h1,h2,h3')]
                .some(h => headings.includes(normal(h.textContent)))
            && normal(d.textContent).includes(normal(body)));
        const inner = dialogs.filter(d => !dialogs.some(other => other !== d && d.contains(other)));
        if (inner.length !== 1) throw Error('Unique original Facebook post not observable');
        const scope = inner[0];
        const links = [...scope.querySelectorAll('a[href]')];
        const records = new Map();
        let visited = 0, conflict = false;
        function visit(value, depth) {
            if (!value || typeof value !== 'object' || depth > 50 || ++visited > 300000) return;
            const id=String(value.legacy_fbid || '');
            if (/^[1-9][0-9]{0,24}$/.test(id) && value.author && value.body
                && typeof value.body.text === 'string' && value.body.text
                && /^[1-9][0-9]{0,24}$/.test(String(value.author.id || ''))
                && Number.isFinite(value.created_time) && value.created_time > 0) {
                let decoded=''; try { decoded=atob(String(value.id || '')); } catch {}
                if (decoded === 'comment:' + postId + '_' + id) {
                    const record={id,author:String(value.author.id),text:value.body.text,created:value.created_time};
                    if (records.has(id) && JSON.stringify(records.get(id)) !== JSON.stringify(record)) conflict=true;
                    else records.set(id,record);
                }
            }
            for (const child of Object.values(value)) if (child && typeof child === 'object') visit(child,depth+1);
        }
        for (const script of document.querySelectorAll('script[type="application/json"]')) {
            const text=script.textContent || '';
            if (!text.includes(postId) || text.length > 8000000) continue;
            try { visit(JSON.parse(text),0); } catch {}
        }
        if (conflict || visited > 300000) throw Error('Ambiguous or oversized Facebook comments');
        const output=[];
        for (const record of records.values()) {
            const timestamps=links.filter(a => {
                try {
                    const u=new URL(a.href);
                    return ['www.facebook.com','facebook.com'].includes(u.hostname)
                        && samePath(u.pathname)
                        && u.searchParams.getAll('comment_id').length === 1
                        && u.searchParams.get('comment_id') === record.id
                        && !u.searchParams.has('reply_comment_id');
                } catch { return false; }
            });
            const proof=[];
            for (const stamp of timestamps) {
                let n=stamp;
                for (let i=0;i<12 && n;i++,n=n.parentElement) {
                    const authors=[...n.querySelectorAll('a[href]')].filter(a => {
                        try {
                            const u=new URL(a.href);
                            return ['www.facebook.com','facebook.com'].includes(u.hostname)
                                && (u.pathname.endsWith('/user/' + record.author + '/')
                                    || (u.pathname === '/profile.php' && u.searchParams.get('id') === record.author));
                        } catch { return false; }
                    });
                    const nestedStamps = [...n.querySelectorAll('a[href*="comment_id="]')].map(a => {
                        const u = new URL(a.href);
                        return {id:u.searchParams.get('comment_id'), reply:u.searchParams.get('reply_comment_id')};
                    });
                    const oneComment = nestedStamps.length > 0
                        && nestedStamps.every(v => v.id === record.id && !v.reply);
                    const names=[...new Set(authors.map(a => normal(a.textContent)).filter(Boolean))];
                    if (names.length === 1 && oneComment && normal(n.textContent).includes(normal(record.text))) {
                        proof.push({node:n,name:names[0]}); break;
                    }
                }
            }
            if (new Set(proof.map(p => p.node)).size === 1 && new Set(proof.map(p => p.name)).size === 1)
                output.push({...record,name:proof[0].name});
        }
        return output;
    }, {postId:input.target_id, postPath:url.pathname, author:input.target_author, body:input.target_text});
}

try {
    const rows=await snapshot(null);
    if (!rows.length || rows.length > 128 || new Set(rows.map(r=>r.id)).size !== rows.length)
        throw Error('No unique Facebook comment baseline');
    if (input.before === null) {
        if (rows.some(r=>r.author===identity && r.text===input.text))
            throw Error('Matching Facebook comment already exists');
        const sample=rows[0], direct=await snapshot(sample.id);
        const exact=direct.filter(r=>JSON.stringify(r)===JSON.stringify(sample));
        if (exact.length!==1) throw Error('Facebook comment permalink did not round-trip');
        return {ids:rows.map(r=>r.id), sample_id:sample.id,
                samples:rows.map(r=>({id:r.id,name:r.name,text:r.text}))};
    }
    const matches=rows.filter(r=>r.author===identity && r.text===input.text && !input.before.includes(r.id));
    if (matches.length!==1) return {found:false, reason:'no_unique_visible_match',
        candidate_count:rows.length, matching_count:matches.length, coverage:'visible_comments_only'};
    const value=matches[0], direct=await snapshot(value.id);
    if (direct.filter(r=>JSON.stringify(r)===JSON.stringify(value)).length!==1) return {
        found:false, reason:'id_readback_mismatch', candidate_count:rows.length, matching_count:matches.length};
    return {found:true,id:value.id,author:'facebook:'+value.author,text:value.text,
            parent:input.target_id,created:value.created,link:post+'?comment_id='+value.id};
} finally {
    await page.close();
}
