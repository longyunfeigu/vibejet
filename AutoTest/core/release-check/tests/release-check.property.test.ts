// Property tests for the Release-Check guide lint: schema tables, parser, rules, priority tags,
// guide naming, tool registry and the CLI contract.
// Each test names the invariant and its evidence level
// (`// invariant [PROVED-EXHAUSTIVE | TESTED | COUNTEREXAMPLE]: …`). PROVED-EXHAUSTIVE means the
// domain is read from the code and complete; a range chosen by hand is TESTED with the bound in the
// bracket. Counterexamples assert the invariant and are registered with counterexample(): a strict
// expected failure (see tests/runner/counterexample.mjs); their bracket may add `latent, <why>`.
// None is open in this file.
// fast-check runs with a fixed seed, so every run explores the same guides.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { execFile } from 'child_process';
import fc from 'fast-check';
import { stringify } from 'yaml';
import { checkGuidePath, suggestGuideFileName } from '../guide-name';
import { GuideParseError, ParsedGuide, parseGuide } from '../parse-guide';
import { extractCheckItems } from '../priority';
import { LintContext, LintIssue, lintGuide } from '../rules';
import {
  GUIDE_TYPES, GuideType, PRIORITIES, REQUIRED_SECTIONS, RISK_LEVELS, SAFETY_LEVELS, SECTION_HEADINGS, SERVICES,
  SectionId,
} from '../schema';
import { loadToolRegistry } from '../tool-registry';

const RUNS = { seed: 20261205, numRuns: 150 };
const HERE = __dirname;
const AUTOTEST = path.resolve(HERE, '../../..');
const REPO = path.resolve(AUTOTEST, '..');
const RELEASE_CHECK = path.join(AUTOTEST, 'Release-Check');
const read = (file: string) => fs.readFileSync(file, 'utf-8');
const FEATURE = read(path.join(HERE, 'fixtures/valid-feature.md'));
const BUGFIX = read(path.join(HERE, 'fixtures/valid-bugfix.md'));

const ctx: LintContext = { toolRegistry: new Set(['browser', 'api']), guideExists: () => false };
const lint = (text: string) => lintGuide(parseGuide(text), ctx);
const errorsOf = (issues: LintIssue[], rule: string) => issues.filter(i => i.severity === 'error' && i.rule === rule);
const SECTION_IDS = Object.keys(SECTION_HEADINGS) as SectionId[];
const ALL_LABELS = SECTION_IDS.flatMap(id => SECTION_HEADINGS[id].map(label => ({ id, label })));

/** Rule ids declared by the `RuleId` union, read from the source so a new id is picked up automatically. */
const RULE_IDS: string[] = (() => {
  const union = /export type RuleId =([\s\S]*?);/.exec(read(path.join(HERE, '../rules.ts')));
  assert.ok(union, 'RuleId union not found in rules.ts');
  return [...union[1].matchAll(/'([a-z0-9-]+)'/g)].map(m => m[1]);
})();

interface SectionText { heading: string; content: string }
const renderGuide = (frontmatter: string, sections: SectionText[], preamble = '') =>
  `---\n${frontmatter.trimEnd()}\n---\n${preamble}${sections.map(s => `## ${s.heading}\n${s.content}\n`).join('\n')}`;
const sectionsOf = (text: string): SectionText[] =>
  text.split(/^## /m).slice(1).map(chunk => ({ heading: chunk.slice(0, chunk.indexOf('\n')), content: chunk.slice(chunk.indexOf('\n') + 1).trimEnd() }));
const frontmatterOf = (text: string) => /^---\n([\s\S]*?)\n---\n/.exec(text)![1];

// ── generators ───────────────────────────────────────────────────────────

/** One line of section text: never starts a level-2 heading, never contains a line break. */
const proseLine = fc.oneof(
  fc.array(fc.constantFrom('字', '段', 'a', 'B', '7', ' ', '#', '-', '[', ']', '`', '|', '：', '。', '<', '>', '!'), { minLength: 1, maxLength: 16 })
    .map(chars => chars.join('')),
  fc.constantFrom(
    '### 小标题', '# not a section', '#### deeper', '1. [P0] 接口返回 200', '- [P1] 页面出现「已保存」', '* [P2] 文案对齐', '2) [P3] 级别不合法',
    '- 没标级别', '  - [P0] 嵌套项不算', '| a | b |', '<!-- 注释 -->', '功能正常', 'works as expected', '问一下后端', '密码: hunter2',
    '见 10.0.0.8 的日志', '不适用', '[P0] 重启 backend 服务后再看', '打一通测试电话', '在旧版本上复现',
  ),
).filter(line => !line.startsWith('## '));
const solidLine = fc.stringMatching(/^[a-z]{3,10}$/).map(word => `内容 ${word}`);
const mixedCase = (label: string) => fc.array(fc.boolean(), { minLength: label.length, maxLength: label.length })
  .map(flips => [...label].map((ch, i) => (flips[i] ? ch.toUpperCase() : ch.toLowerCase())).join(''));
const unknownHeading = fc.stringMatching(/^[A-Za-z][A-Za-z ]{2,14}[a-z]$/)
  .filter(h => !ALL_LABELS.some(({ label }) => label.toLowerCase() === h.trim().toLowerCase()));

type SectionState = 'absent' | 'blank' | 'comment' | 'filled';
interface GeneratedSection { id: SectionId | null; state: SectionState; heading: string; content: string }
const sectionFor = (id: SectionId): fc.Arbitrary<GeneratedSection> =>
  fc.record({
    state: fc.constantFrom<SectionState>('absent', 'blank', 'comment', 'filled', 'filled', 'filled'),
    label: fc.constantFrom(...SECTION_HEADINGS[id]).chain(mixedCase),
    lines: fc.array(proseLine, { maxLength: 5 }),
    solid: solidLine,
    at: fc.nat(5),
  }).map(({ state, label, lines, solid, at }) => ({
    id,
    state,
    heading: label,
    content: state === 'blank' ? '  ' : state === 'comment' ? '<!-- 待补充 -->\n\n<!-- 多行\n注释 -->'
      : [...lines.slice(0, at), solid, ...lines.slice(at)].join('\n'),
  }));
const unknownSection: fc.Arbitrary<GeneratedSection> = fc.record({ heading: unknownHeading, lines: fc.array(proseLine, { maxLength: 3 }) })
  .map(({ heading, lines }) => ({ id: null, state: 'filled' as SectionState, heading, content: lines.join('\n') }));
/** Every known section once (in some state) plus up to two unknown sections, in any order. */
const guideSections = fc.tuple(fc.tuple(...SECTION_IDS.map(sectionFor)), fc.array(unknownSection, { maxLength: 2 }))
  .chain(([known, unknown]) => fc.shuffledSubarray([...known, ...unknown], { minLength: known.length + unknown.length }))
  .map(all => all.filter(s => s.state !== 'absent'));

const PROTOTYPE_KEYS = Object.getOwnPropertyNames(Object.prototype);
const looseScalar = fc.oneof(
  fc.string({ unit: 'grapheme-ascii', maxLength: 10 }).filter(s => !PROTOTYPE_KEYS.includes(s)),
  fc.integer({ min: -5, max: 5000 }), fc.boolean(), fc.constant(null),
);
const looseValue: fc.Arbitrary<unknown> = fc.oneof(looseScalar, fc.array(looseScalar, { maxLength: 3 }), fc.dictionary(fc.stringMatching(/^[a-z]{1,5}$/), looseScalar, { maxKeys: 2 }));
const field = (valid: fc.Arbitrary<unknown>) => fc.option(fc.oneof({ weight: 4, arbitrary: valid }, { weight: 1, arbitrary: looseValue }), { nil: undefined, freq: 8 });
const guideFrontmatter = fc.record({
  type: field(fc.constantFrom(...GUIDE_TYPES)),
  source_branch: field(fc.constantFrom('feature/x_alice_20261020', 'fix/y')),
  author: field(fc.constantFrom('alice', 'bob.li')),
  services: field(fc.subarray([...SERVICES, 'nope'], { minLength: 0 })),
  safety: field(fc.constantFrom(...SAFETY_LEVELS)),
  risk: field(fc.constantFrom(...RISK_LEVELS)),
  regression: field(fc.boolean()),
  tools: field(fc.subarray(['browser', 'api', 'ai-simulation-call', 'ghost-tool'])),
  requires: field(fc.subarray(['service:grpc', 'gray:gpt-live', 'model:gpt-realtime|gpt-4o', 'outbound', 'cluster:x'])),
  cost_estimate: field(fc.constantFrom('3 calls', '不打电话', 'no calls')),
  supersedes: field(fc.constantFrom('2026-10/feature/alice-old.md')),
}).map(fm => Object.fromEntries(Object.entries(fm).filter(([, v]) => v !== undefined)));

// ── schema tables ────────────────────────────────────────────────────────

// invariant [PROVED-EXHAUSTIVE]: the heading table is unambiguous and complete — no label (compared
// case-insensitively, as the parser does) belongs to two sections, every section has a label, every
// section a guide type requires exists in the table, and a bugfix requires everything a feature does.
// Enumerates every label of SECTION_HEADINGS and every entry of REQUIRED_SECTIONS × GUIDE_TYPES.
test('schema: section labels are unique and every required section has a heading', () => {
  const owners = new Map<string, SectionId>();
  for (const { id, label } of ALL_LABELS) {
    const key = label.toLowerCase();
    assert.ok(!owners.has(key), `label "${label}" belongs to both ${owners.get(key)} and ${id}`);
    owners.set(key, id);
    assert.equal(label, label.trim());
  }
  assert.deepEqual(Object.keys(REQUIRED_SECTIONS).sort(), [...GUIDE_TYPES].sort());
  for (const type of GUIDE_TYPES) {
    for (const id of REQUIRED_SECTIONS[type]) assert.ok(SECTION_HEADINGS[id].length > 0, `${type}: ${id}`);
    assert.equal(new Set(REQUIRED_SECTIONS[type]).size, REQUIRED_SECTIONS[type].length, `${type}: duplicate required section`);
  }
  for (const id of REQUIRED_SECTIONS.feature) assert.ok(REQUIRED_SECTIONS.bugfix.includes(id), id);
});

// invariant [PROVED-EXHAUSTIVE]: the templates authors copy agree with the schema the lint enforces —
// TEMPLATE-<type>.md declares that type, carries every section the type requires, has no heading the
// parser does not recognise, and fills every enum field with an allowed value. Enumerates GUIDE_TYPES
// × REQUIRED_SECTIONS against the real template files.
test('schema: each TEMPLATE-<type>.md carries exactly the headings and enum values the lint accepts', () => {
  for (const type of GUIDE_TYPES) {
    const guide = parseGuide(read(path.join(RELEASE_CHECK, `TEMPLATE-${type}.md`)));
    assert.equal(guide.frontmatter.type, type);
    for (const id of REQUIRED_SECTIONS[type]) assert.ok(guide.sections.has(id), `TEMPLATE-${type}.md lacks ## ${SECTION_HEADINGS[id].join(' / ')}`);
    assert.deepEqual(guide.unknownHeadings, [], `TEMPLATE-${type}.md`);
    assert.deepEqual(errorsOf(lintGuide(guide, { ...ctx, toolRegistry: loadToolRegistry(read(path.join(RELEASE_CHECK, '_shared/tools.md'))) }), 'frontmatter'), []);
  }
});

// invariant [PROVED-EXHAUSTIVE]: no dead rule ids — every member of the RuleId union is emitted by
// some rule in rules.ts / guide-name.ts / cli.ts, and the union has no duplicates. (The converse, that
// nothing emits an id outside the union, is enforced by tsc.) Enumerates the union from the source.
test('rules: every RuleId is emitted somewhere', () => {
  const sources = ['rules.ts', 'guide-name.ts', 'cli.ts'].map(f => read(path.join(HERE, '..', f))).join('\n');
  const emitted = new Set([...sources.matchAll(/(?:error|warning)\('([a-z0-9-]+)'|rule: '([a-z0-9-]+)'/g)].map(m => m[1] ?? m[2]));
  assert.ok(RULE_IDS.length > 0);
  assert.equal(new Set(RULE_IDS).size, RULE_IDS.length);
  for (const id of RULE_IDS) assert.ok(emitted.has(id), `RuleId '${id}' is never emitted`);
});

// ── parser ───────────────────────────────────────────────────────────────

// invariant [TESTED]: parsing conserves sections — with each section present at most once, every known
// heading (either language, any letter case) lands under its id with its text intact, every other
// heading is listed as unknown in document order, and nothing is dropped or invented. A UTF-8 BOM and
// CRLF line endings change nothing.
test('parseGuide: every section is kept once, under its id; BOM and CRLF are transparent', () => {
  fc.assert(fc.property(guideSections, fc.array(proseLine, { maxLength: 2 }), (sections, preambleLines) => {
    const preamble = preambleLines.map(l => `${l}\n`).join('');
    const text = renderGuide(frontmatterOf(FEATURE), sections, preamble);
    const guide = parseGuide(text);
    const known = sections.filter(s => s.id !== null);
    assert.deepEqual([...guide.sections].sort(), known.map(s => [s.id, s.content.trim()]).sort());
    assert.deepEqual(guide.unknownHeadings, sections.filter(s => s.id === null).map(s => s.heading.trim()));
    assert.equal(guide.body, text.slice(text.indexOf('\n---\n', 4) + 5));
    assert.deepEqual(parseGuide(`﻿${text.replace(/\n/g, '\r\n')}`), guide);
  }), RUNS);
});

// invariant [TESTED]: no text of a judged section escapes the lint. When a guide carries the same
// section twice (the same heading repeated, or the Chinese and the English heading), the parser keeps
// the text of every occurrence under the section's id, in document order, so the section rules check
// the earlier text as well.
test('lint sees every "How to verify" section of a guide', () => {
  const [first, ...rest] = SECTION_HEADINGS.verify;
  for (const heading of [first, ...rest]) {
    const sections = sectionsOf(FEATURE);
    const at = sections.findIndex(s => SECTION_HEADINGS.verify.includes(s.heading));
    const later = sections[at];
    const earlier = { heading, content: '- 功能正常，符合预期\n- 没标级别的检查项' };
    sections.splice(at, 0, earlier);
    const text = renderGuide(frontmatterOf(FEATURE), sections);
    assert.equal(parseGuide(text).sections.get('verify'), `${earlier.content}\n\n${later.content.trim()}`);
    const issues = lint(text);
    assert.ok(errorsOf(issues, 'vague-phrase').length > 0, `vague phrase under an earlier "## ${heading}" not reported`);
  }
});

// ── rules ────────────────────────────────────────────────────────────────

// invariant [TESTED]: lintGuide is total and its findings are well-formed — for any front matter
// (valid values, wrong types, missing fields) and any section layout it returns, never throws, every
// issue carries a declared rule id, a severity and a message, and the same guide lints the same twice.
// It is also exact on the two structural rules: `type` outside the enum is always a frontmatter error,
// and the `sections` errors are exactly the required sections that are absent, blank or comment-only.
test('lintGuide: total, well-formed, and exact about required sections', () => {
  fc.assert(fc.property(guideFrontmatter, guideSections, (frontmatter, sections) => {
    const text = renderGuide(stringify(frontmatter), sections);
    let guide: ParsedGuide;
    try {
      guide = parseGuide(text);
    } catch (e) {
      assert.ok(e instanceof GuideParseError, String(e));
      return;
    }
    const issues = lintGuide(guide, ctx);
    for (const issue of issues) {
      assert.ok(RULE_IDS.includes(issue.rule), issue.rule);
      assert.ok(issue.severity === 'error' || issue.severity === 'warning');
      assert.ok(typeof issue.message === 'string' && issue.message.length > 0);
    }
    assert.deepEqual(lintGuide(parseGuide(text), ctx), issues);

    const type = guide.frontmatter.type;
    const validType = typeof type === 'string' && (GUIDE_TYPES as readonly string[]).includes(type);
    assert.equal(errorsOf(issues, 'frontmatter').some(i => i.message.includes('字段 type')), !validType);
    const filled = new Set(sections.filter(s => s.state === 'filled').map(s => s.id));
    const missing = validType ? REQUIRED_SECTIONS[type as GuideType].filter(id => !filled.has(id)) : [];
    assert.equal(errorsOf(issues, 'sections').length, missing.length);
    assert.equal(issues.filter(i => i.rule === 'unknown-heading').length, sections.filter(s => s.id === null).length);
  }), RUNS);
});

// invariant [TESTED; exhaustive for every own property name of Object.prototype]: lintGuide is total
// for every `type` an author can type. A value that names an Object.prototype member (constructor,
// toString, __proto__, …) is not a guide type: the sections rule looks up required sections only for
// a declared type, so the guide gets the ordinary "字段 type" error and keeps its other findings.
test('lintGuide survives a `type` that names an Object.prototype member', () => {
  for (const key of PROTOTYPE_KEYS) {
    const guide = parseGuide(FEATURE.replace('type: feature', `type: ${key}`));
    assert.equal(guide.frontmatter.type, key);
    let issues: LintIssue[] = [];
    assert.doesNotThrow(() => { issues = lintGuide(guide, ctx); }, `lintGuide threw for type: ${key}`);
    assert.ok(errorsOf(issues, 'frontmatter').some(i => i.message.includes('字段 type')), key);
    assert.deepEqual(errorsOf(issues, 'sections'), [], key);
  }
});

// invariant [TESTED]: where a section sits does not matter — permuting the sections of a guide, and
// surrounding it with a BOM / CRLF, yields the same findings (as a multiset).
test('lintGuide: findings are independent of section order', () => {
  const key = (issues: LintIssue[]) => issues.map(i => `${i.severity} ${i.rule} ${i.message}`).sort();
  const base = fc.constantFrom(FEATURE, BUGFIX).chain(text => fc.tuple(fc.constant(text), fc.array(unknownSection, { maxLength: 2 }), fc.array(proseLine, { maxLength: 3 })));
  fc.assert(fc.property(base.chain(([text, extra, lines]) => {
    const sections = [...sectionsOf(text).map(s => ({ ...s, content: [s.content, ...lines].join('\n') })), ...extra];
    return fc.tuple(fc.constant(text), fc.constant(sections), fc.shuffledSubarray(sections, { minLength: sections.length }));
  }), ([text, sections, shuffled]) => {
    const expected = key(lint(renderGuide(frontmatterOf(text), sections)));
    assert.deepEqual(key(lint(renderGuide(frontmatterOf(text), shuffled))), expected);
    assert.deepEqual(key(lint(`﻿${renderGuide(frontmatterOf(text), shuffled).replace(/\n/g, '\r\n')}`)), expected);
  }), RUNS);
});

// invariant [TESTED]: the whole-body rules cannot be dodged by placement — a hard-coded address or
// password, or a pointer to out-of-band information, is reported wherever the line is put: before the
// first heading, inside any section, in an unrecognised section, or inside an HTML comment.
test('lintGuide: hard-coded environment details and out-of-band references are reported at any position', () => {
  const offending = fc.constantFrom(
    { line: '登录后访问 10.12.0.8 查看', rule: 'hardcoded-env' }, { line: '打开 localhost:8010/docs', rule: 'hardcoded-env' },
    { line: 'password: hunter2', rule: 'hardcoded-env' }, { line: '密码：e2e-secret', rule: 'hardcoded-env' },
    { line: '具体数值问一下后端同学', rule: 'not-self-contained' }, { line: '配置见群消息', rule: 'not-self-contained' },
    { line: 'ask Bob for the token', rule: 'not-self-contained' }, { line: '<!-- see the chat for details -->', rule: 'not-self-contained' },
  );
  const cleanUnknown = fc.record({ heading: unknownHeading, content: solidLine });
  fc.assert(fc.property(fc.constantFrom(FEATURE, BUGFIX), fc.array(cleanUnknown, { maxLength: 1 }), offending, fc.nat(60), fc.boolean(), (text, extra, bad, position, commented) => {
    const frontmatter = frontmatterOf(text);
    const lines = renderGuide(frontmatter, [...sectionsOf(text), ...extra]).split('\n');
    const bodyStart = lines.indexOf('---', 1) + 1;
    const at = bodyStart + (position % (lines.length - bodyStart + 1));
    lines.splice(at, 0, commented ? `<!-- ${bad.line} -->` : bad.line);
    const clean = lint(renderGuide(frontmatter, [...sectionsOf(text), ...extra]));
    assert.equal(errorsOf(clean, bad.rule).length, 0);
    assert.ok(errorsOf(lint(lines.join('\n')), bad.rule).length > 0, `"${bad.line}" at line ${at} not reported`);
  }), RUNS);
});

// ── priority tags ────────────────────────────────────────────────────────

// invariant [TESTED; exhaustive for [P0]..[P9] × 6 list markers]: a check item's priority is its tag
// iff the tag is one of PRIORITIES.
// Enumerates every tag [P0]..[P9] × every list-marker form the parser accepts.
test('extractCheckItems: [Pn] is accepted exactly for the declared priorities', () => {
  const markers = ['1.', '12.', '3)', '-', '*', '+'];
  for (let n = 0; n <= 9; n++) {
    for (const marker of markers) {
      const [item] = extractCheckItems(`${marker} [P${n}] 接口返回 200`);
      const valid = (PRIORITIES as readonly string[]).includes(`P${n}`);
      assert.deepEqual(item, { index: 1, priority: valid ? `P${n}` : null, text: '接口返回 200' }, `${marker} [P${n}]`);
    }
  }
});

// invariant [TESTED]: only top-level list lines are check items, numbered 1..n in document order with
// the tag stripped; and the priority-tag rule reports exactly the untagged ones (one error each), one
// error when the section has no item at all, and the "no [P0]" warning only when every item is tagged.
test('extractCheckItems / priority-tag: items, numbering and errors follow the generated list', () => {
  const tag = fc.constantFrom('[P0] ', '[P1] ', '[P2] ', '[P3] ', '[p0] ', '', '【P0】');
  const itemLine = fc.record({ marker: fc.constantFrom('1.', '7)', '-', '*', '+'), tag, text: fc.stringMatching(/^[a-z]{2,8}( [a-z]{2,8})?$/) })
    .map(({ marker, tag: t, text }) => ({ line: `${marker} ${t}${text}`, item: { priority: /^\[P[0-2]\] $/.test(t) ? t.slice(1, 3) : null, text: /^\[P\d\] $/.test(t) ? text : `${t}${text}` } }));
  const otherLine = fc.constantFrom('', '### 分组', '  - [P0] nested', '\t1. [P1] nested', '| [P0] | table |', 'plain prose', '[P0] no list marker', '1.[P0] no space')
    .map(line => ({ line, item: null }));
  fc.assert(fc.property(fc.array(fc.oneof(itemLine, otherLine), { maxLength: 10 }), lines => {
    const section = lines.map(l => l.line).join('\n');
    const expected = lines.flatMap(l => (l.item ? [l.item] : [])).map((item, i) => ({ index: i + 1, ...item }));
    assert.deepEqual(extractCheckItems(section), expected);

    // The parser trims a section, which would un-indent a nested item on its first line: lead with prose.
    const sections = sectionsOf(FEATURE).map(s => (SECTION_HEADINGS.verify.includes(s.heading) ? { ...s, content: `逐条检查：\n${section}` } : s));
    const issues = lint(renderGuide(frontmatterOf(FEATURE), sections)).filter(i => i.rule === 'priority-tag');
    const untagged = expected.filter(item => item.priority === null).length;
    assert.equal(issues.filter(i => i.severity === 'error').length, expected.length === 0 ? 1 : untagged);
    assert.equal(issues.filter(i => i.severity === 'warning').length, expected.length > 0 && untagged === 0 && !expected.some(item => item.priority === 'P0') ? 1 : 0);
  }), RUNS);
});

// ── guide naming ─────────────────────────────────────────────────────────

const guideOf = (type: string, author: string): ParsedGuide => ({ frontmatter: { type, author }, body: '', sections: new Map(), unknownHeadings: [] });

// invariant [TESTED; exhaustive for MM 00..99 × 4 years]: the month directory is a real month.
// Enumerates every MM from 00 to 99
// (accepted iff 01..12) for several years, plus the non-padded and wrong-length forms.
test('checkGuidePath: month directory accepted exactly for YYYY-01 .. YYYY-12', () => {
  const monthErrors = (dir: string) => checkGuidePath(`${dir}/feature/alice-x.md`, guideOf('feature', 'alice')).filter(i => i.message.includes('月份目录'));
  for (const year of ['2026', '1999', '0000', '9999']) {
    for (let month = 0; month <= 99; month++) {
      const mm = String(month).padStart(2, '0');
      assert.equal(monthErrors(`${year}-${mm}`).length, month >= 1 && month <= 12 ? 0 : 1, `${year}-${mm}`);
    }
  }
  for (const dir of ['2026-1', '26-11', '2026-011', '2026_11', '202611', ' 2026-11', '2026-11 ']) assert.equal(monthErrors(dir).length, 1, dir);
});

// invariant [TESTED]: the suggested file name always satisfies the path check, and it depends only on
// the branch's slug — namespace segments, a feature/fix prefix, a `_<Person>_<date>` or `-<date>-<n>`
// suffix and letter case never change it. (Slugs here are kebab-case words that are neither the author
// nor a branch prefix; an underscore-joined last word before a date is treated as a person by design.)
test('suggestGuideFileName: satisfies checkGuidePath and ignores branch decorations', () => {
  const PREFIXES = ['feature', 'feat', 'fix', 'bugfix', 'hotfix', 'change'];
  const word = fc.stringMatching(/^[a-z][a-z0-9]{1,6}$/).filter(w => !PREFIXES.includes(w) && !/^\d{8}$/.test(w));
  const author = fc.constantFrom('alice', 'wen.xu', 'yosia.deshilkia', 'Lei', 'bob_li');
  const date = fc.stringMatching(/^20[0-9]{6}$/);
  fc.assert(fc.property(fc.array(word, { minLength: 1, maxLength: 4 }), author, date, fc.constantFrom(...GUIDE_TYPES), fc.constantFrom(...PREFIXES), fc.constantFrom('', 'codex/', 'team/sub/'),
    (words, who, day, type, prefix, namespace) => {
      const firstName = who.split(/[._]/)[0].toLowerCase();
      fc.pre(!words.some(w => w === firstName || w === who.toLowerCase()));
      const slug = words.join('-');
      const expected = `${who}-${slug}.md`;
      const branches = [
        slug, `${namespace}${slug}`, `${prefix}/${slug}`, `${prefix}-${slug}`, `${namespace}${prefix}/${slug}_${who}_${day}`,
        `${prefix}-${slug}-${firstName}-${day}`, `${prefix}/${slug}-${day}-2`, `${prefix}/${slug.toUpperCase()}`, `${prefix}/${words.join('_')}_${firstName}_${day}`,
      ];
      for (const branch of branches) {
        assert.equal(suggestGuideFileName(branch, who), expected, branch);
        assert.deepEqual(checkGuidePath(`2026-11/${type}/${suggestGuideFileName(branch, who)}`, guideOf(type, who)), [], branch);
      }
    }), RUNS);
});

// ── tool registry ────────────────────────────────────────────────────────

// invariant [TESTED]: the registry is exactly the backticked first cells of the table rows — every
// registered name is read back, in either line-ending style, and names mentioned anywhere else
// (prose, later cells, the header) are not registered.
test('loadToolRegistry: reads back exactly the first-column names', () => {
  const name = fc.stringMatching(/^[a-z][a-z0-9-]{0,12}$/);
  fc.assert(fc.property(fc.uniqueArray(name, { maxLength: 6 }), fc.uniqueArray(name, { maxLength: 3 }), fc.constantFrom('\n', '\r\n'), (names, decoys, eol) => {
    const others = decoys.filter(d => !names.includes(d));
    const markdown = [
      '# Tool registry', `Prose mentioning ${others.map(d => `\`${d}\``).join(', ')}.`, '', '| Name | What it does | Status |', '|---|---|---|',
      ...names.map((n, i) => `${i % 2 ? '' : '  '}| \`${n}\` | uses ${others.map(d => `\`${d}\``).join(' ')} | available |`),
      ...others.map(d => `| ${d} | not backticked | planned |`),
    ].join(eol);
    assert.deepEqual([...loadToolRegistry(markdown)].sort(), [...names].sort());
  }), RUNS);
});

// invariant [PROVED-EXHAUSTIVE]: every repository path the real tool registry points a verifier at
// exists (and is long enough for the cited line). Enumerates every backticked `path[:line]` token of
// Release-Check/_shared/tools.md that starts with a top-level repo directory.
test('tools.md: every cited repository path exists', () => {
  const markdown = read(path.join(RELEASE_CHECK, '_shared/tools.md'));
  assert.ok(loadToolRegistry(markdown).size > 0);
  const cited = [...markdown.matchAll(/`((?:AutoTest|backend|frontend|\.agents|docs)\/[\w./-]*[\w-])(?::(\d+))?`/g)];
  assert.ok(cited.length > 0);
  for (const [, rel, line] of cited) {
    const full = path.join(REPO, rel);
    assert.ok(fs.existsSync(full), `tools.md cites ${rel}, which does not exist`);
    if (line) assert.ok(read(full).split('\n').length >= Number(line), `tools.md cites ${rel}:${line}, past the end of the file`);
  }
});

// ── CLI contract ─────────────────────────────────────────────────────────

function runNode(args: string[]): Promise<{ status: number | string; stdout: string; stderr: string }> {
  return new Promise(resolve => {
    execFile(process.execPath, args, { encoding: 'utf8' }, (error, stdout, stderr) => {
      resolve({ status: error ? (error.code ?? 'signal') : 0, stdout, stderr });
    });
  });
}

// invariant [TESTED]: the CLI is a faithful aggregate of the library — for every guide it prints FAIL
// iff the library finds an error (parse failures included), WARN iff only warnings, OK otherwise; the
// totals line is the sum; and the exit code is 1 iff some guide has an error ("warnings alone exit 0").
// Runs the real cli.ts in a throw-away Release-Check tree holding a batch of generated guides.
test('release-check CLI: per-file label, totals and exit code agree with lintGuide', async () => {
  const variants: ((text: string) => string)[] = [
    t => t, t => `${t}\n## Extra notes\nfree text\n`, t => t.replace(/(## 怎么算对\n)/, '$1- 功能正常\n'), t => t.replace(/^---\n/, ''),
    t => t.replace('services: [backend]', 'services: [backend'), t => t.replace('author: alice', 'author: carol'), t => `﻿${t.replace(/\n/g, '\r\n')}`,
    t => t.replace('tools: [browser]', 'tools: [ghost-tool]'), t => t.replace('1. [P0]', '1. [P1]'), t => t.replace('regression: true', 'regression: true\nrequires: [service:grpc, cluster:x]'),
  ];
  const picks = fc.sample(fc.record({ variant: fc.nat(variants.length - 1), dir: fc.constantFrom('feature', 'feature', 'bugfix') }), { seed: RUNS.seed, numRuns: 12 });
  // realpath: the CLI locates Release-Check/ from its own real path, so explicit files must use it too.
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'release-check-prop-')));
  try {
    for (const file of fs.readdirSync(path.join(HERE, '..')).filter(f => f.endsWith('.ts'))) {
      fs.mkdirSync(path.join(root, 'core/release-check'), { recursive: true });
      fs.copyFileSync(path.join(HERE, '..', file), path.join(root, 'core/release-check', file));
    }
    fs.symlinkSync(path.join(AUTOTEST, 'node_modules'), path.join(root, 'node_modules'), 'dir');
    const toolsMd = read(path.join(RELEASE_CHECK, '_shared/tools.md'));
    fs.mkdirSync(path.join(root, 'Release-Check/_shared'), { recursive: true });
    fs.writeFileSync(path.join(root, 'Release-Check/_shared/tools.md'), toolsMd);
    const libraryCtx: LintContext = { toolRegistry: loadToolRegistry(toolsMd), guideExists: () => false };

    const expected = new Map<string, LintIssue[] | 'unparsable'>();
    [...variants.keys()].map(variant => ({ variant, dir: 'feature' })).concat(picks).forEach(({ variant, dir }, i) => {
      const rel = `2026-11/${dir}/alice-guide-${i}.md`;
      const text = variants[variant](FEATURE);
      fs.mkdirSync(path.dirname(path.join(root, 'Release-Check', rel)), { recursive: true });
      fs.writeFileSync(path.join(root, 'Release-Check', rel), text);
      try {
        const guide = parseGuide(text);
        expected.set(rel, [...checkGuidePath(rel, guide), ...lintGuide(guide, libraryCtx)]);
      } catch (e) {
        assert.ok(e instanceof GuideParseError);
        expected.set(rel, 'unparsable');
      }
    });
    const labelOf = (issues: LintIssue[] | 'unparsable') =>
      (issues === 'unparsable' || issues.some(i => i.severity === 'error') ? 'FAIL' : issues.length > 0 ? 'WARN' : 'OK');
    const count = (rels: readonly string[], severity: string) =>
      rels.reduce((n, rel) => { const issues = expected.get(rel)!; return n + (issues === 'unparsable' ? Number(severity === 'error') : issues.filter(i => i.severity === severity).length); }, 0);
    const passing = [...expected.keys()].filter(rel => labelOf(expected.get(rel)!) !== 'FAIL');
    assert.ok(passing.length > 0 && passing.length < expected.size);

    const tsx = path.join(AUTOTEST, 'node_modules/tsx/dist/cli.mjs');
    const cli = path.join(root, 'core/release-check/cli.ts');
    const [scan, explicit] = await Promise.all([runNode([tsx, cli]), runNode([tsx, cli, ...passing.map(rel => path.join(root, 'Release-Check', rel))])]);
    for (const [run, rels] of [[scan, [...expected.keys()]], [explicit, passing]] as const) {
      const labels = new Map(run.stdout.split('\n').map(line => /^(FAIL|WARN|OK) +(\S+)$/.exec(line)).filter((m): m is RegExpExecArray => m !== null)
        .map(m => [m[2].slice(m[2].indexOf('Release-Check/') + 'Release-Check/'.length), m[1]]));
      assert.deepEqual([...labels].sort(), rels.map(rel => [rel, labelOf(expected.get(rel)!)]).sort(), run.stderr);
      assert.ok(run.stdout.includes(`${rels.length} 份指导，${count(rels, 'error')} 个错误，${count(rels, 'warning')} 个警告`), run.stdout.slice(-200));
      assert.equal(run.status, count(rels, 'error') > 0 ? 1 : 0);
    }
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});
