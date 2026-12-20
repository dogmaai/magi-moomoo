/**
 * @file Input selection for the Mistral OKF drift check in
 * .github/workflows/auto-review.yml. It decides which parts of a PR diff are
 * sent and which OKF concepts are attached, and reports what was left out, so
 * an unchecked part of a PR is never mistaken for "no drift".
 *
 * Ported from dogmaai/magi-core scripts/okf-drift-context.cjs (magi-core main
 * 665c8ab). Keep the copies in step; only COLLABORATION_SECTIONS differs.
 */
const fs = require('node:fs');
const path = require('node:path');

const IDENTIFIER_PATTERNS = [
  /\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b/g, // DAILY_DEEP_RESEARCH, GEMINI_API_KEY
  /\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b/g, // market_research, order_intents
  /\bmagi-[a-z0-9]+(?:-[a-z0-9]+)*\b/g, // magi-daily-brief
];
// Files that rarely state spec values, sent last so they cannot crowd out code.
const LOW_PRIORITY = /(?:^|\/)(?:__tests__|tests?)\/|\.test\.[cm]?js$|(?:^|\/)package-lock\.json$/;

// Deliberately exact paths: deploy.yml and unrelated changes do not select
// collaboration rules. Keep this small table locked by regression tests.
const COLLABORATION_SECTIONS = [
  ['.github/workflows/auto-review.yml', 'Automated PR review bots'],
  ['scripts/okf-drift-context.cjs', 'Automated PR review bots'],
];

/** Decodes Git's quoted path form, where non-ASCII bytes appear as octal escapes. */
function decodeGitPath(quoted) {
  const bytes = [];
  const simple = { n: 10, t: 9, r: 13, '"': 34, '\\': 92 };
  for (let i = 0; i < quoted.length; i += 1) {
    if (quoted[i] !== '\\') {
      bytes.push(...Buffer.from(quoted[i]));
    } else if (/^[0-7]{3}/.test(quoted.slice(i + 1))) {
      bytes.push(Number.parseInt(quoted.slice(i + 1, i + 4), 8));
      i += 3;
    } else {
      i += 1;
      bytes.push(simple[quoted[i]] ?? quoted.codePointAt(i));
    }
  }
  return Buffer.from(bytes).toString('utf8');
}

/** Reads the old path from a `diff --git` header, and never throws: one odd name must not stop the check. */
function parseDiffPath(section) {
  const header = section.slice('diff --git '.length, section.indexOf('\n') === -1 ? undefined : section.indexOf('\n'));
  const quoted = /^"a\/((?:[^"\\]|\\.)*)"/.exec(header);
  if (quoted) return decodeGitPath(quoted[1]);
  const samePath = /^a\/(.+) b\/\1$/.exec(header);
  if (samePath) return samePath[1];
  const renamed = /^a\/(\S+)/.exec(header);
  return renamed ? renamed[1] : header;
}

function splitDiffByFile(diff) {
  return diff
    .split(/^(?=diff --git )/m)
    .filter((section) => section.startsWith('diff --git '))
    .map((section) => ({ file: parseDiffPath(section), section }));
}

/** Paths of every file in a diff. */
function changedFiles(diff) {
  return splitDiffByFile(diff).map(({ file }) => file);
}

function selectCollaborationSections(diff) {
  const paths = new Set(changedFiles(diff));
  for (const { section } of splitDiffByFile(diff)) {
    // The existing changedFiles contract returns the old name. Also inspect
    // new names so adding/renaming a review file into scope is covered.
    for (const [pattern, hasGitPrefix] of [[/^\+\+\+ (.+)$/m, true], [/^rename to (.+)$/m, false]]) {
      const match = pattern.exec(section);
      if (!match) continue;
      const name = match[1].startsWith('"') ? decodeGitPath(match[1].slice(1, -1)) : match[1];
      paths.add(hasGitPrefix ? name.replace(/^b\//, '') : name);
    }
  }
  return [...new Set(COLLABORATION_SECTIONS
    .filter(([file]) => paths.has(file))
    .map(([, heading]) => `COLLABORATION.md#${heading}`))];
}

/** Split at H2/H3 only, respecting fenced and indented Markdown code. */
function splitMarkdownSections(text) {
  const sections = new Map();
  let fence = null;
  let heading = null;
  let lines = [];
  const save = () => { if (heading !== null) sections.set(heading, lines.join('\n')); };
  for (const line of text.split('\n')) {
    const marker = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
    if (fence) {
      if (marker && marker[1][0] === fence.char && marker[1].length >= fence.length && marker[2].trim() === '') fence = null;
    } else if (marker) {
      fence = { char: marker[1][0], length: marker[1].length };
    } else {
      const match = /^ {0,3}#{2,3}[ \t]+(.+?)\s*$/.exec(line);
      if (match) {
        save();
        heading = match[1].replace(/[ \t]+#+[ \t]*$/, '');
        lines = [];
      }
    }
    if (heading !== null) lines.push(line);
  }
  save();
  return sections;
}

function okfTag(text, workflowRule, now) {
  const fmEnd = text.startsWith('---') ? text.indexOf('\n---', 3) : -1;
  const fm = fmEnd > 0 ? text.slice(3, fmEnd) : '';
  const status = ((fm.match(/^status:\s*(\S+)/m) || [])[1] || '').replace(/^["']|["']$/g, '');
  if (status === 'deprecated') return null;
  if (workflowRule && !status) return ' | status:none — workflow rule, no lifecycle metadata';
  const verifiedRaw = (fm.match(/^verified:\s*(.+)$/m) || [])[1] || '';
  const humanOk = /\bby:\s*["']?human:/.test(verifiedRaw);
  const staleAt = (fm.match(/^stale_after:\s*(\S+)/m) || [])[1] || '';
  const stale = staleAt !== '' && staleAt < now;
  return (status === 'stable' && humanOk && !stale)
    ? ' | status:stable, human-verified'
    : ` | status:${status || 'none'}${humanOk ? ', human-verified' : ''}${stale ? ', STALE' : ''} — hypothesis, not confirmed spec`;
}

/** Priority sections share their physical document's budget, including labels. */
function buildOkfContext({ root, sections = [], docs = [], perDoc = 6000, total = 30000, prefix = '', now = new Date().toISOString() }) {
  const result = { context: '', attachedDocs: [], truncatedDocs: [], omittedDocs: [], unavailableDocs: [] };
  const sources = new Map();
  const spent = new Map();
  const truncation = '\n... (truncated)';
  for (const reference of new Set([...sections, ...docs])) {
    const separator = reference.indexOf('#');
    const sourcePath = separator < 0 ? reference : reference.slice(0, separator);
    const heading = separator < 0 ? null : reference.slice(separator + 1);
    try {
      if (!sources.has(sourcePath)) sources.set(sourcePath, fs.readFileSync(path.join(root, sourcePath), 'utf8'));
      const source = sources.get(sourcePath);
      const tag = okfTag(source, sourcePath === 'COLLABORATION.md' && heading !== null, now);
      if (tag === null) continue;
      let body = heading === null ? source : splitMarkdownSections(source).get(heading);
      if (!body) {
        result.unavailableDocs.push(reference);
        continue;
      }
      const label = `\n\n[OKF: ${reference}${tag}]\n`;
      const available = perDoc - (spent.get(sourcePath) || 0) - label.length;
      const truncated = body.length > available;
      if (available <= 0 || (truncated && available <= truncation.length)) {
        result.omittedDocs.push(reference);
        continue;
      }
      if (truncated) body = body.slice(0, available - truncation.length) + truncation;
      const chunk = label + body;
      const intro = result.context === '' ? prefix : '';
      if (result.context.length + intro.length + chunk.length > total) {
        result.omittedDocs.push(reference);
        continue;
      }
      result.context += intro + chunk;
      spent.set(sourcePath, (spent.get(sourcePath) || 0) + chunk.length);
      result.attachedDocs.push(reference);
      if (truncated) result.truncatedDocs.push(reference);
    } catch {
      result.unavailableDocs.push(reference);
    }
  }
  return result;
}

/**
 * Keeps code ahead of tests and cuts only at file boundaries, except that a
 * first file over the limit is sent partially rather than not at all.
 *
 * @returns {{diff: string, sent: string[], partial: string[], omitted: string[]}}
 */
function prioritizeDiff(diff, maxChars) {
  const sections = splitDiffByFile(diff);
  const ordered = [
    ...sections.filter((s) => !LOW_PRIORITY.test(s.file)),
    ...sections.filter((s) => LOW_PRIORITY.test(s.file)),
  ];
  const result = { diff: '', sent: [], partial: [], omitted: [] };
  for (const { file, section } of ordered) {
    if (result.diff.length + section.length <= maxChars) {
      result.diff += section;
      result.sent.push(file);
    } else if (result.diff === '') {
      result.diff = `${section.slice(0, maxChars)}\n... (truncated)`;
      result.partial.push(file);
    } else {
      result.omitted.push(file);
    }
  }
  return result;
}

function extractIdentifiers(text) {
  const found = new Set();
  for (const pattern of IDENTIFIER_PATTERNS) {
    for (const match of text.matchAll(pattern)) found.add(match[0]);
  }
  return found;
}

/** Only added and removed lines: context lines are not what this PR changes. */
function changedLines(diff) {
  return diff
    .split('\n')
    .filter((line) => /^[+-]/.test(line) && !/^(?:\+\+\+|---)/.test(line))
    .join('\n');
}

/**
 * Ranks OKF docs by the identifiers they share with the changed lines. An
 * identifier counts for less the more docs mention it, and one mentioned by
 * more than `maxDocFreq` docs is too common to say anything.
 *
 * @param {string} diff
 * @param {Map<string, string>} docs repo-relative path → text
 * @returns {string[]} every match, best first; the caller's size budget decides what is sent
 */
function rankOkfDocs(diff, docs, { maxDocFreq = 6 } = {}) {
  const wanted = extractIdentifiers(changedLines(diff));
  const docIdentifiers = new Map(
    [...docs].map(([docPath, text]) => [docPath, extractIdentifiers(text)]),
  );
  const docFreq = new Map();
  for (const identifiers of docIdentifiers.values()) {
    for (const id of identifiers) {
      if (wanted.has(id)) docFreq.set(id, (docFreq.get(id) ?? 0) + 1);
    }
  }
  const scored = [];
  for (const [docPath, identifiers] of docIdentifiers) {
    let score = 0;
    for (const id of identifiers) {
      const freq = docFreq.get(id);
      if (freq && freq <= maxDocFreq) score += 1 / freq;
    }
    if (score > 0) scored.push({ docPath, score });
  }
  scored.sort((a, b) => b.score - a.score || a.docPath.localeCompare(b.docPath));
  return scored.map((entry) => entry.docPath);
}

/** Reads concept docs under `<root>/system`; catalog pages name everything, so they are skipped. */
function readOkfConcepts(root) {
  const docs = new Map();
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.name.endsWith('.md') && entry.name !== 'index.md') {
        docs.set(path.relative(root, full).split(path.sep).join('/'), fs.readFileSync(full, 'utf8'));
      }
    }
  };
  walk(path.join(root, 'system'));
  return docs;
}

/** The footer is built here, not by the model, so it stays true if the model errs. */
function buildCoverageNote({ pin, attached, truncatedDocs, omittedDocs, partialFiles, omittedFiles, unavailableDocs = [], pinLabel = 'OKF pin' }) {
  const list = (items) => items.map((item) => `\`${item}\``).join(', ');
  const lines = [
    '---',
    '**照合範囲**',
    `- ${pinLabel}: \`${pin}\``,
    `- 添付した OKF: ${attached.length > 0 ? list(attached) : 'なし'}`,
  ];
  if (truncatedDocs.length > 0) lines.push(`- ⚠️ 一部のみ添付した OKF: ${list(truncatedDocs)}`);
  if (omittedDocs.length > 0) lines.push(`- ⚠️ 上限で添付できなかった OKF: ${list(omittedDocs)}`);
  if (unavailableDocs.length > 0) lines.push(`- ⚠️ 未照合の OKF（文書または見出しを読み込めず）: ${list(unavailableDocs)}`);
  if (partialFiles.length > 0) lines.push(`- ⚠️ 一部のみ送信したファイル: ${list(partialFiles)}`);
  if (omittedFiles.length > 0) lines.push(`- ⚠️ 未照合のファイル: ${list(omittedFiles)}`);
  lines.push('', 'このコメントは参考情報です。承認や独立レビューの代わりにはなりません。');
  return lines.join('\n');
}

module.exports = { buildCoverageNote, buildOkfContext, changedFiles, extractIdentifiers, prioritizeDiff, rankOkfDocs, readOkfConcepts, selectCollaborationSections, splitMarkdownSections };
