const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { adminV2Source, sourcesSource } = require('./helpers/admin_v2_scripts.cjs');

// The panel answers five questions: how big is the library, is the sync running,
// is the backup good, what is broken, and where do I correct one film or one person.
// Everything that used to be a screen of its own is now either a Maintenance tab, a
// manual correction, or an operator tool that does not need a browser at all.
// Usage is the exception: it is a section again, so only the other retired screens are
// checked here.

const template = fs.readFileSync('resolver/templates/admin_v2.html', 'utf8');
const router = adminV2Source();
const sources = sourcesSource();
const staticDir = 'resolver/static/admin-v2';

// 1. The retired controllers are gone from disk and from the page.
const retiredScripts = ['automation.js', 'phash-cast.js', 'proposals.js', 'matching.js',
  'performers.js', 'quality.js'];
for (const name of retiredScripts) {
  assert.equal(fs.existsSync(path.join(staticDir, name)), false, `${name} must not ship`);
  assert.equal(template.includes(`assets-v2/${name}`), false, `${name} must not be loaded`);
}

// 2. No surviving script still polls a retired API. A stale endpoint would keep the
//    automation queue busy behind a panel that claims it no longer manages it.
const loaded = [...new Set([...template.matchAll(/assets-v2\/([A-Za-z0-9._-]+\.js)/g)].map(match => match[1]))];
assert.ok(loaded.length > 10, 'the panel still loads its remaining scripts');
const retiredEndpoints = [/\/api\/v2\/automation/, /\/phash-cast/, /\/proposal-groups/,
  /\/api\/v2\/quality\//, /\/api\/v2\/usage/, /\/performer-candidates/];
for (const name of loaded) {
  const source = fs.readFileSync(path.join(staticDir, name), 'utf8');
  for (const endpoint of retiredEndpoints) {
    assert.doesNotMatch(source, endpoint, `${name} must not call ${endpoint}`);
  }
}

// 3. The suggestion and name-review queues are not reachable, not even as empty shells.
for (const id of ['librarySuggestionsPane', 'librarySuggestionsTab', 'libraryMatchingPane',
  'libraryProposalsPane', 'performerReviewPane', 'performerReviewTab', 'performerNameMatchingPane',
  'performerNameVariantsPane', 'performerProposalRows', 'performerCollisionRows', 'fuzzyRows',
  'phashCastSettings', 'phashCastSummary', 'automationRuleRows', 'automationRulesTable',
  'usageRows', 'usageTotals']) {
  assert.equal(template.includes(`id="${id}"`), false, `#${id} must be gone`);
}
assert.doesNotMatch(router, /loadProposals|reviewProposal|acceptProposal|collisionGroups|proposal-groups/,
  'the router no longer speaks the proposal vocabulary');
assert.doesNotMatch(router, /phashCast|loadAutomation|automationRules/,
  'the router no longer speaks the automation vocabulary');

// 4. What replaced them is still there: a directory, manual correction, and the honest overview.
assert.match(template, /id="performerDirectoryPane"/, 'People stays as a searchable directory');
assert.match(router, /name_variants|aliases/, 'a person keeps their aliases');
assert.match(router, /override|suppress/i, 'a film keeps its manual corrections');
assert.match(template, /id="overviewProblemsLine"/, 'real problems are still reported');
assert.doesNotMatch(template, /Suggestion|Approve name|Reject name/, 'no approval wording survives');

// 5. Stopping the background work does not need this panel: both stops are command-line tools,
//    and neither of them can switch the work back on by accident.
const faceControl = fs.readFileSync('tools/face_cast_control.py', 'utf8');
assert.match(faceControl, /--off/, 'face analysis can be stopped from the command line');
assert.match(faceControl, /--status/, 'the stop tool can report the current state');
assert.doesNotMatch(faceControl, /--enable|--on\b/, 'the stop tool cannot turn the feature on');
const catalogAutomation = fs.readFileSync('tools/catalog_automation.py', 'utf8');
assert.match(catalogAutomation, /--disable/, 'catalog automation rules can be switched off');
assert.match(catalogAutomation, /--rules/, 'the operator can list rule ids before switching anything off');
// The panel must not offer either direction: stopping is an operator decision, not a button.
assert.doesNotMatch(router, /setRuleEnabled|rule_enabled|--disable/, 'the panel cannot switch rules at all');

// 6. The retired addresses are still links somebody may have saved: they must land on the
//    section that owns the work and say so.
assert.match(router, /if \(route === 'automation'\)[\s\S]*?return '#start'/,
  '#automation lands on the overview');
// Usage was retired in 0.8.5 and restored later, so the address table must hand it back
// untouched. Only the router part is checked: the Usage module itself tests its own route.
const routerCore = fs.readFileSync('resolver/static/admin-v2/admin-v2-core.js', 'utf8');
const rewriteTable = routerCore.slice(routerCore.indexOf('function legacyHashRewrite'),
  routerCore.indexOf('function libraryHash'));
assert.ok(rewriteTable.length > 200, 'the legacy address table is still in the router');
assert.doesNotMatch(rewriteTable, /usage/i, '#usage is no longer rewritten to another section');
assert.doesNotMatch(routerCore, /Usage is not part of the panel/,
  'the retirement notice for Usage is gone with the redirect');
assert.match(routerCore, /usage: \{ title: 'Usage'/, 'Usage is a routable section again');
assert.match(router, /route === 'schedules'[\s\S]*?return target\('maintenance', 'schedules'\)/,
  '#schedules lands on the Maintenance schedules tab');
assert.match(router, /route === 'jobs'[\s\S]*?return target\('maintenance', 'tasks'/,
  '#jobs lands on the Maintenance tasks tab');
assert.match(router, /route === 'performers' && \['review', 'name-variants'\]/,
  'the retired name-review addresses land on People');
assert.match(router, /RETIRED_AUTOMATION_NOTICE/, 'the automation redirect explains itself');
assert.match(router, /no longer part of the admin panel/, 'the notice names the panel, not the work');

// 7. Sources keeps its own history without borrowing a system screen.
assert.doesNotMatch(sources, /systemTab|#system/, 'Sources no longer writes System addresses');
assert.match(template, /id="sourcesHistoryPane"|id="sourcesHistoryRows"/,
  'Sources keeps a run history of its own');

console.log('PASS: the retired automation, queue and audit screens are gone from the panel, '
  + 'Usage routes on its own address again, and the operator stops live outside the browser');
