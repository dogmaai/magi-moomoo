const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const context = require('./okf-drift-context.cjs');

const { buildCoverageNote, buildOkfContext, changedFiles, extractIdentifiers, prioritizeDiff, rankOkfDocs, selectCollaborationSections, splitMarkdownSections } = context;
const fileDiff = (file, body) => `diff --git a/${file} b/${file}\n--- a/${file}\n+++ b/${file}\n${body}\n`;
const automated = 'COLLABORATION.md#Automated PR review bots';
const claude = 'COLLABORATION.md#Claude PR review (magi-core)';

function fixture(t, files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'okf-drift-context-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  for (const [file, text] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(path.join(root, file)), { recursive: true });
    fs.writeFileSync(path.join(root, file), text);
  }
  return root;
}

describe('selectCollaborationSections', () => {
  it('locks the exact two-path mapping, excluding deploy and other workflows', () => {
    for (const [file, expected] of [
      ['.github/workflows/auto-review.yml', [automated]],
      ['scripts/okf-drift-context.cjs', [automated]],
      ['.github/workflows/claude-review.yml', []],
      ['.github/workflows/deploy.yml', []],
      ['.github/workflows/test.yml', []],
      ['.github/workflows/auto-review.yml.backup', []],
      ['lib/llm.js', []],
      ['lib/__tests__/okf-drift-context.test.js', []],
    ]) assert.deepEqual(selectCollaborationSections(fileDiff(file, '+changed')), expected, file);
  });

  it('deduplicates sections and keeps mapping order rather than diff order', () => {
    const diff = fileDiff('scripts/okf-drift-context.cjs', '+x')
      + fileDiff('.github/workflows/auto-review.yml', '+x');
    assert.deepEqual(selectCollaborationSections(diff), [automated]);
  });

  it('selects deleted review files and renames into or out of scope', () => {
    assert.deepEqual(selectCollaborationSections(fileDiff('.github/workflows/auto-review.yml', '-x').replace('+++ b/.github/workflows/auto-review.yml', '+++ /dev/null')), [automated]);
    assert.deepEqual(selectCollaborationSections('diff --git a/old.yml b/.github/workflows/auto-review.yml\nsimilarity index 100%\nrename from old.yml\nrename to .github/workflows/auto-review.yml\n'), [automated]);
    assert.deepEqual(selectCollaborationSections('diff --git a/.github/workflows/auto-review.yml b/old.yml\nrename to old.yml\n'), [automated]);
    assert.deepEqual(selectCollaborationSections('diff --git a/old.yml b/.github/workflows/auto-review.yml\n+++ "b/.github/workflows/auto-review.yml"\n+x\n'), [automated]);
  });
});

describe('splitMarkdownSections', () => {
  it('splits H2 and H3, ignoring fenced/indented headings and excluding children', () => {
    const source = [
      '# Title', '## Automated PR review bots', 'parent', '```js',
      '## Fake', '### Fake child', '````', '~~~text', '## Another fake', '~~~',
      '    ## Indented code', '\t### Tab-indented code',
      '### Claude PR review (magi-core)', 'child', '## Next ##', 'next',
    ].join('\n');
    const sections = splitMarkdownSections(source);
    assert.deepEqual([...sections.keys()], ['Automated PR review bots', 'Claude PR review (magi-core)', 'Next']);
    assert.match(sections.get('Automated PR review bots'), /## Fake/);
    assert.doesNotMatch(sections.get('Automated PR review bots'), /### Claude/);
    assert.match(sections.get('Claude PR review (magi-core)'), /child/);
    assert.doesNotMatch(sections.get('Claude PR review (magi-core)'), /## Next/);
  });

  it('does not end a fence on a shorter or differently typed marker', () => {
    const sections = splitMarkdownSections('## Real\n````js\n```\n~~~\n## Fake\n````\n### Child\ntext');
    assert.deepEqual([...sections.keys()], ['Real', 'Child']);
  });
});

describe('buildOkfContext', () => {
  it('attaches only the selected section before ranked docs, with workflow-rule metadata', (t) => {
    const root = fixture(t, {
      'COLLABORATION.md': '---\ntype: Workflow\n---\n## Automated PR review bots\nApproved caps\n### Claude PR review (magi-core)\nUnrelated child\n## Next\nUnrelated next',
      'system/a.md': 'No lifecycle metadata',
    });
    const result = buildOkfContext({ root, sections: [automated], docs: ['system/a.md'] });
    assert.deepEqual(result.attachedDocs, [automated, 'system/a.md']);
    assert.match(result.context, /\[OKF: COLLABORATION\.md#Automated PR review bots \| status:none — workflow rule, no lifecycle metadata\]/);
    assert.match(result.context, /\[OKF: system\/a\.md \| status:none — hypothesis, not confirmed spec\]/);
    assert.doesNotMatch(result.context, /Unrelated/);
  });

  it('does not read collaboration for an unrelated change, even with a matching identifier', (t) => {
    const root = fixture(t, { 'system/a.md': 'mistral_review' });
    const docs = new Map([['system/a.md', 'mistral_review']]);
    const diff = fileDiff('.github/workflows/deploy.yml', '+mistral_review');
    const result = buildOkfContext({ root, sections: selectCollaborationSections(diff), docs: rankOkfDocs(diff, docs) });
    assert.deepEqual(result.attachedDocs, ['system/a.md']);
    assert.deepEqual(result.unavailableDocs, []);
    assert.doesNotMatch(result.context, /COLLABORATION/);
  });

  it('reports missing headings and missing files without attaching fabricated content', (t) => {
    const root = fixture(t, { 'COLLABORATION.md': '```md\n## Automated PR review bots\n```\n## Other\ntext' });
    const result = buildOkfContext({ root, sections: [automated], docs: ['system/missing.md'] });
    assert.equal(result.context, '');
    assert.deepEqual(result.unavailableDocs, [automated, 'system/missing.md']);
    const note = buildCoverageNote({ pin: 'abc', attached: result.attachedDocs, ...result, partialFiles: [], omittedFiles: [] });
    assert.match(note, /未照合の OKF/);
    assert.ok(note.includes(automated));
    assert.doesNotMatch(note, /上限で添付できなかった/);
    const absent = buildOkfContext({ root: path.join(root, 'absent'), sections: [claude] });
    assert.deepEqual(absent.unavailableDocs, [claude]);
  });

  it('shares one 6000-character document budget across sections including their labels', (t) => {
    const root = fixture(t, { 'COLLABORATION.md': `## Automated PR review bots\n${'a'.repeat(5000)}\n### Claude PR review (magi-core)\n${'b'.repeat(5000)}` });
    const result = buildOkfContext({ root, sections: [automated, automated, claude] });
    assert.deepEqual(result.attachedDocs, [automated, claude]);
    assert.equal(result.context.length, 6000);
    assert.deepEqual(result.truncatedDocs, [claude]);
    assert.match(result.context, /truncated/);
    const note = buildCoverageNote({ pin: 'abc', attached: result.attachedDocs, ...result, partialFiles: [], omittedFiles: [] });
    assert.ok(note.includes('一部のみ添付した OKF'));
    assert.ok(note.includes(claude));
  });

  it('keeps priority sections when ranked docs exceed the total budget', (t) => {
    const root = fixture(t, {
      'COLLABORATION.md': '## Automated PR review bots\nApproved rules',
      'system/a.md': 'a'.repeat(7000), 'system/b.md': 'b'.repeat(7000),
    });
    const result = buildOkfContext({ root, sections: [automated], docs: ['system/a.md', 'system/b.md'], total: 6100, prefix: 'prefix' });
    assert.deepEqual(result.attachedDocs, [automated]);
    assert.deepEqual(result.omittedDocs, ['system/a.md', 'system/b.md']);
    assert.deepEqual(result.truncatedDocs, [], 'omitted docs are not reported as partially attached');
    assert.ok(result.context.length <= 6100);
  });

  it('never exceeds the 30000-character total, including the introductory label', (t) => {
    const files = { 'COLLABORATION.md': '## Automated PR review bots\n' + 'a'.repeat(3500) };
    const docs = Array.from({ length: 6 }, (_, i) => `system/${i}.md`);
    for (const doc of docs) files[doc] = 'x'.repeat(7000);
    const root = fixture(t, files);
    const result = buildOkfContext({ root, sections: [automated], docs, prefix: 'prefix'.repeat(20) });
    assert.equal(result.attachedDocs[0], automated);
    assert.ok(result.context.length <= 30000);
    assert.ok(result.omittedDocs.length > 0);
    assert.deepEqual(result.truncatedDocs, result.attachedDocs.slice(1));
  });

  it('omits a section if the remaining document budget cannot fit text and a truncation marker', (t) => {
    const root = fixture(t, { 'COLLABORATION.md': '## Automated PR review bots\n' + 'x'.repeat(300) });
    const result = buildOkfContext({ root, sections: [automated], perDoc: 20 });
    assert.equal(result.context, '');
    assert.deepEqual(result.omittedDocs, [automated]);
  });

  it('preserves stable/human, stale, draft and deprecated handling for other documents', (t) => {
    const root = fixture(t, {
      'system/stable.md': '---\nstatus: stable\nverified: { by: "human:jun" }\nstale_after: 2030-01-01\n---\nStable',
      'system/stale.md': '---\nstatus: stable\nverified: { by: human:jun }\nstale_after: 2020-01-01\n---\nStale',
      'system/draft.md': '---\nstatus: draft\ngenerated: { by: human:jun }\n---\nDraft',
      'system/retired.md': '---\nstatus: deprecated\n---\nRetired',
    });
    const result = buildOkfContext({ root, docs: Object.keys({ 'system/stable.md': 1, 'system/stale.md': 1, 'system/draft.md': 1, 'system/retired.md': 1 }), now: '2026-11-04T00:00:00Z' });
    assert.match(result.context, /status:stable, human-verified\]/);
    assert.match(result.context, /status:stable, human-verified, STALE — hypothesis/);
    assert.match(result.context, /status:draft — hypothesis/);
    assert.doesNotMatch(result.context, /Retired|workflow rule/);
  });
});

describe('prioritizeDiff', () => {
  it('sends code before tests and reports what did not fit', () => {
    const test = fileDiff('lib/__tests__/a.test.js', `+${'t'.repeat(200)}`);
    const code = fileDiff('lib/a.js', '+const a = 1;');
    const result = prioritizeDiff(test + code, 150);
    assert.deepEqual(result.sent, ['lib/a.js']);
    assert.deepEqual(result.omitted, ['lib/__tests__/a.test.js']);
    assert.doesNotMatch(result.diff, /ttt/);
  });

  it('sends the start of a first file that exceeds the limit', () => {
    const result = prioritizeDiff(fileDiff('lib/big.js', `+${'x'.repeat(500)}`), 100);
    assert.deepEqual(result.partial, ['lib/big.js']);
    assert.match(result.diff, /truncated/);
  });
});

describe('changedFiles', () => {
  const header = (line) => `diff --git ${line}\n+x\n`;

  it('reads plain paths, including ones with spaces', () => {
    assert.deepEqual(changedFiles(header('a/lib/a.js b/lib/a.js')), ['lib/a.js']);
    assert.deepEqual(changedFiles(header('a/lib/some file.js b/lib/some file.js')), ['lib/some file.js']);
  });

  it('decodes quoted paths with escaped Japanese names and quotes', () => {
    const encoded = [...Buffer.from('仕様.md')].map((b) => `\\${b.toString(8).padStart(3, '0')}`).join('');
    assert.deepEqual(changedFiles(header(`"a/docs/${encoded}" "b/docs/${encoded}"`)), ['docs/仕様.md']);
    assert.deepEqual(changedFiles(header('"a/x\\"y.js" "b/x\\"y.js"')), ['x"y.js']);
  });

  it('reads the old path of a rename', () => {
    assert.deepEqual(changedFiles(header('a/old.js b/new.js')), ['old.js']);
  });

  it('does not throw on an unexpected header', () => {
    assert.deepEqual(changedFiles(header('weird header')), ['weird header']);
  });

  it('keeps a quoted file in prioritizeDiff', () => {
    const encoded = [...Buffer.from('仕様.md')].map((b) => `\\${b.toString(8).padStart(3, '0')}`).join('');
    const result = prioritizeDiff(header(`"a/${encoded}" "b/${encoded}"`), 1000);
    assert.deepEqual(result.sent, ['仕様.md']);
  });
});

describe('extractIdentifiers', () => {
  it('finds table, constant and service names but not plain words', () => {
    const found = extractIdentifiers('INSERT market_research DAILY_DEEP_RESEARCH magi-daily-brief words Date');
    assert.deepEqual([...found].sort(), ['DAILY_DEEP_RESEARCH', 'magi-daily-brief', 'market_research'].sort());
  });
});

describe('rankOkfDocs', () => {
  const docs = new Map([
    ['system/echidna-tables/market-research.md', 'market_research DAILY_DEEP_RESEARCH'],
    ['system/services/magi-deep-research.md', 'DAILY_DEEP_RESEARCH'],
    ['system/guards/l6.md', 'L6_POLICY'],
  ]);

  it('ranks by shared identifiers and ignores unrelated docs', () => {
    const diff = fileDiff('jobs/x.js', "+safeInsert('market_research'); // DAILY_DEEP_RESEARCH");
    assert.deepEqual(rankOkfDocs(diff, docs), [
      'system/echidna-tables/market-research.md',
      'system/services/magi-deep-research.md',
    ]);
  });

  it('ignores context lines', () => {
    const diff = fileDiff('jobs/x.js', ' L6_POLICY unchanged\n+const a = 1;');
    assert.deepEqual(rankOkfDocs(diff, docs), []);
  });

  it('ignores identifiers too common to be informative', () => {
    const common = new Map([['a.md', 'api_key'], ['b.md', 'api_key']]);
    assert.deepEqual(rankOkfDocs(fileDiff('x.js', '+api_key'), common, { maxDocFreq: 1 }), []);
  });
});

describe('buildCoverageNote', () => {
  const base = { pin: 'abc', attached: ['a.md'], truncatedDocs: [], omittedDocs: [], partialFiles: [], omittedFiles: [] };

  it('stays quiet about gaps when there are none', () => {
    assert.doesNotMatch(buildCoverageNote(base), /⚠️/);
  });

  it('names every unchecked input', () => {
    const note = buildCoverageNote({ ...base, omittedDocs: ['b.md'], omittedFiles: ['c.js'], partialFiles: ['d.js'], truncatedDocs: ['e.md'] });
    for (const name of ['b.md', 'c.js', 'd.js', 'e.md']) assert.match(note, new RegExp(name));
  });
});

describe('buildCoverageNote pinLabel', () => {
  it('labels the OKF revision with the caller-supplied source name', () => {
    const note = buildCoverageNote({ pin: 'abc1234', pinLabel: 'OKF main', attached: [], truncatedDocs: [], omittedDocs: [], partialFiles: [], omittedFiles: [] });
    assert.match(note, /- OKF main: `abc1234`/);
    assert.doesNotMatch(note, /OKF pin/);
  });
});
