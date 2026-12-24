// Run with node tests/test_frontend.js. Browser state and fetch are local fakes.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const cookies = new Map();
let alerts = [];
let captured;
let result = {success: false, message: 'simulated failure'};
function button(type, season = 's9') {
    const classes = new Set();
    return {
        dataset: {type, season, rowId: '12'}, disabled: false, handlers: [],
        classList: {toggle(name, enabled) { if (enabled) classes.add(name); else classes.delete(name); }},
        addEventListener(event, handler) { this.handlers.push(handler); }
    };
}
const good = button('good'), bad = button('bad');
function row(order, goodCount, badCount, rowId = '12') {
    const counts = {good: {textContent: goodCount}, bad: {textContent: badCount}};
    return {dataset: {order: String(order), good: String(goodCount), bad: String(badCount), rowId},
        querySelector(selector) { return counts[selector.includes('good') ? 'good' : 'bad']; }, counts};
}
const first = row(0, 2, 3), second = row(1, 8, 1, '13');
let rows = [first, second];
const container = {
    querySelectorAll() { return rows.slice(); },
    appendChild(value) { rows = rows.filter(other => other !== value); rows.push(value); }
};
const document = {
    querySelectorAll(selector) { return selector === '.vote-btn' ? [good, bad] : rows; },
    getElementById(id) { return id === 'searchResults' ? container : null; }
};
Object.defineProperty(document, 'cookie', {
    get() { return [...cookies].map(([key, value]) => `${key}=${value}`).join('; '); },
    set(value) {
        const [pair] = value.split(';');
        const [key, content] = pair.split('=');
        if (content) cookies.set(key, content); else cookies.delete(key);
    }
});
const sandbox = {document, window: {addEventListener() {}}, alert: message => alerts.push(message),
    fetch: async (url, options) => { captured = JSON.parse(options.body); return {json: async () => result}; }};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, '../Blue_Archive_Battlelog_collect_public/static/db.js'), 'utf8'), sandbox);
const html = fs.readFileSync(path.join(__dirname, '../Blue_Archive_Battlelog_collect_public/templates/db.html'), 'utf8');
vm.runInContext(html.match(/function escapeHtml\(value\) \{[\s\S]*?\n\}/)[0], sandbox);

(async () => {
    sandbox.setupVoteHandlers();
    sandbox.setupVoteHandlers();
    assert.equal(good.handlers.length, 1, 'handlers must not be registered twice');
    await good.handlers[0]();
    assert.equal(captured.season, 's9');
    assert.equal(first.counts.good.textContent, 2, 'failed vote must not change visible counts');
    assert.equal(cookies.size, 0, 'failed vote must not change cookie state');
    assert.equal(good.disabled, false);
    assert.equal(alerts.length, 1);

    result = {success: true, good_count: 3, bad_count: 3};
    await good.handlers[0]();
    assert.equal(cookies.get('voted_v2_s9_good_12'), '1');
    assert.equal(first.counts.good.textContent, 3);
    assert.equal(first.dataset.good, '3');
    assert.notEqual(sandbox.voteCookie(good), sandbox.voteCookie(button('good', 's11')));
    result = {success: true, good_count: 2, bad_count: 3};
    await good.handlers[0]();
    assert.equal(captured.current_status, true);
    assert.equal(cookies.size, 0);

    sandbox.sortResults('good');
    assert.equal(rows[0], second);
    sandbox.sortResults('new');
    assert.equal(rows[0], first, 'newest order must be restored after a different sort');
    assert.equal(sandbox.escapeHtml('<img src=x onerror="x">'), '&lt;img src=x onerror=&quot;x&quot;&gt;');
    console.log('Frontend regressions passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });

// Restored defense preview must show the selected search result without a refetch.
{
    const source = fs.readFileSync(path.join(__dirname, '../Blue_Archive_Battlelog_collect/templates/defense_suggest.html'), 'utf8');
    const start = source.indexOf('    document.addEventListener("DOMContentLoaded", function () {');
    const code = source.slice(start, source.indexOf('  // サイドバー動作', start));
    const handlers = [];
    const selected = {dataset: {previewId: 'defense-preview-2'}, addEventListener: (_, fn) => handlers.push(fn)};
    const cloned = {rank: 2};
    const area = {replaceChildren(value) { this.selected = value; }, scrollIntoView() { this.scrolled = true; }};
    const content = {style: {display: 'none'}}, toggle = {};
    const elements = {'defense-preview-2': {content: {cloneNode: () => cloned}},
        'tpl-preview-area': area, collapseContent: content, collapseToggleBtn: toggle};
    const preview = {document: {addEventListener: (_, fn) => fn(), querySelectorAll: () => [selected],
        getElementById: id => elements[id]}, renderAttackTeams() {},
        fetch() { throw new Error('Preview must use the original result, not changed inputs'); }};
    vm.runInNewContext(code, preview);
    handlers[0].call(selected);
    assert.equal(area.selected, cloned);
    assert.equal(area.scrolled, true);
    preview.toggleCollapse();
    assert.equal(content.style.display, 'block');
    preview.toggleCollapse();
    assert.equal(content.style.display, 'none');
    console.log('Defense preview and collapse regressions passed.');
}

// An empty lineup is valid for private browsing. Badges depend on the row,
// not the filter, including when public and private results are mixed.
(async function limitedSearch() {
    const template = fs.readFileSync(path.join(__dirname, '../Blue_Archive_Battlelog_collect/templates/db.html'), 'utf8');
    const start = template.indexOf('async function doSearchFromParams()');
    const script = template.slice(start, template.indexOf('</script>', start))
        .replace(/\{\{.*?\}\}/g, 'null');
    for (const mobile of [false, true]) {
        const results = {};
        const params = new URLSearchParams('only_limited=1&side=attack&season=s12');
        const context = {
            getParam: key => params.get(key), requestedPage: () => 1, showPageLinks() {},
            strikerList: [], specialList: [], window: {matchMedia: () => ({matches: mobile})},
            document: {getElementById: id => id === 'searchResults' ? results : {style: {}}},
            fetch: async (_, options) => {
                const body = JSON.parse(options.body);
                assert.equal(body.only_limited, true);
                assert.deepEqual(body.characters, Array(6).fill(''));
                return {ok: true, json: async () => ({results: [{source:'限定',date:'private'}]})};
            }
        };
        vm.runInNewContext(script, context);
        await context.doSearchFromParams();
        assert.match(results.innerHTML, /限定<\/span>private/);
        context.showSearchResults([{source:'一般',date:'public'}, {source:'限定',date:'private'}]);
        assert.equal(results.innerHTML.split('amaneku-badge').length, 2);
        assert.equal(results.innerHTML.split('limited-border').length, 2);
        assert.ok(results.innerHTML.indexOf('limited-border') > results.innerHTML.indexOf('public'));
        assert.match(results.innerHTML, /限定<\/span>private/);
    }
})().catch(error => { console.error(error); process.exitCode = 1; });

// Only an untouched side and an empty lineup qualify as "all limited posts".
{
    const template = fs.readFileSync(path.join(__dirname, '../Blue_Archive_Battlelog_collect/templates/db.html'), 'utf8');
    const elements = {};
    const getElementById = id => elements[id] ??= {
        addEventListener(_, fn) { this.onchange = fn; },
        classList: {toggle(_, value) { this.active = value; }}
    };
    const ctx = {document:{getElementById}, getParam: () => null, renderConditionRow() {}};
    vm.runInNewContext(template.slice(template.indexOf('let sideChosen'), template.indexOf('let currSlot')) +
        'function renderDefenseRow(){syncSearchSide()}' +
        template.slice(template.indexOf('function syncSearchSide'), template.indexOf('function initFromParams')), ctx);
    const filter = elements.limitedOnlyCheckbox;
    filter.checked = true;
    filter.onchange();
    assert.equal(elements.sideInput.disabled, true);
    for (const [id, side] of [['atkTab','attack'], ['defTab','defense']]) {
        elements[id].onclick();
        elements.searchForm.onsubmit();
        assert.equal(elements.sideInput.disabled, false);
        assert.equal(elements.sideInput.value, side);
        assert.equal(elements[id].classList.active, true);
    }
    for (const condition of ['ranges[0]="350"', 'covers[0]="0"', 'defenseTeam[0]={name:"A"}']) {
        elements.clearAllBtn.onclick({preventDefault() {}});
        assert.equal(elements.sideInput.disabled, true);
        vm.runInNewContext(condition, ctx);
        elements.searchForm.onsubmit();
        assert.equal(elements.sideInput.disabled, false);
    }
}
