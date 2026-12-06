// Property tests that drive the real runner scripts end to end: lint-bdd.ts, gen-failed-cases-csv.mjs
// and automation-coverage.mjs. lint-bdd and gen-failed-cases-csv run main() on import and resolve
// their input tree from their own location, so each test copies the real script into a throw-away
// root, generates the tree around it and runs it as a subprocess. Subprocesses are expensive
// (~0.2 s for tsx), so one run checks a whole batch of generated inputs and runs go in parallel.
// Inputs come from fast-check with a fixed seed. Counterexamples are registered with
// counterexample(): a strict expected failure (see counterexample.mjs); their bracket may add
// `latent, <why nothing in today's tree reaches it>`. None is open in this file.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { execFile } from 'child_process';
import { fileURLToPath } from 'url';
import fc from 'fast-check';
import { parseCsvLine, splitRecords } from '../../core/runner/lib/case-index.mjs';
import { classify, EXEC_TYPE_CN } from '../../core/runner/lib/classify-rules.mjs';

const SEED = 20261205;
const AUTOTEST = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const TSX_CLI = path.join(AUTOTEST, 'node_modules/tsx/dist/cli.mjs');
const ANSI = /\x1b\[[0-9;]*m/g;

const HEADER = [
  '用例编号', '需求/缺陷编号', '模块', '功能点', '场景标题', '用例类型', '优先级', '执行方式',
  '前置条件', '测试数据', '测试步骤', '预期结果', '后置清理', 'BDD 标签', '负责人', '备注',
];
const csvEncode = (value) => (/[",\r\n]/.test(value) ? `"${value.replace(/"/g, '""')}"` : value);
const toCsv = (rows) => rows.map((row) => row.map(csvEncode).join(',')).join('\n') + '\n';
const caseRow = (id, { title = `title ${id}`, exec = EXEC_TYPE_CN.AUTO, notes = '' } = {}) =>
  HEADER.map((_, col) => ({ 0: id, 4: title, 7: exec, 15: notes }[col] ?? ''));

function run(args) {
  return new Promise((resolve) => {
    execFile(process.execPath, args, { encoding: 'utf8' }, (error, stdout, stderr) => {
      resolve({ status: error ? error.code : 0, stdout, stderr });
    });
  });
}
function write(root, rel, content) {
  const full = path.join(root, rel);
  fs.mkdirSync(path.dirname(full), { recursive: true });
  fs.writeFileSync(full, content);
  return full;
}
function copyReal(root, rels) {
  for (const rel of rels) write(root, rel, fs.readFileSync(path.join(AUTOTEST, rel)));
}
async function withRoot(fn) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'runner-script-prop-'));
  try {
    return await fn(root);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
}

// ── lint-bdd.ts ──────────────────────────────────────────────────────────

const LABEL = {
  B: 'Tag compliance',
  C: 'Step locator',
  D: 'Test data naming',
  E: 'Stability rules',
  F: 'Case ID tag coverage',
  G: 'CSV structure',
  H: 'No page.request in steps/pages (report-only until migration done)',
  I: 'controlledWait budget (no increase)',
  J: 'Backend-Unit rows (no .feature, Notes name the test)',
};
const GATING = ['B', 'C', 'D', 'E', 'F', 'G', 'I', 'J'];

/** Run the real lint-bdd.ts against the modules tree in `root`; returns exit status + per-check result. */
async function lint(root) {
  copyReal(root, ['core/runner/lint-bdd.ts', 'core/runner/lib/guardrails.mjs', 'core/runner/controlledwait-baseline.json']);
  fs.mkdirSync(path.join(root, 'modules'), { recursive: true });
  const result = await run([TSX_CLI, path.join(root, 'core/runner/lint-bdd.ts')]);
  const checks = new Map();
  let current = null;
  for (const line of result.stdout.replace(ANSI, '').split('\n')) {
    const head = /^\[(PASS|FAIL)\] (.*?)(?:: \d+ violation\(s\))?$/.exec(line);
    if (head) {
      current = { passed: head[1] === 'PASS', violations: [] };
      checks.set(head[2], current);
    } else if (current && line.startsWith('  ')) {
      current.violations.push(line.slice(2));
    }
  }
  if ([...checks.keys()].join('\n') !== Object.values(LABEL).join('\n')) {
    // Deliberately not an assertion: a lint run that crashed must never pass for a failed expectation.
    throw new Error(`lint-bdd did not report every check:\n${result.stdout}\n${result.stderr}`);
  }
  return { status: result.status, checks, check: (key) => checks.get(LABEL[key]) };
}

const RESERVED_DIRS = new Set(['features', 'steps', 'pages', 'cases', 'common']);
const dirName = fc.stringMatching(/^[a-z][a-z0-9]{0,5}$/).filter((name) => !RESERVED_DIRS.has(name));

// bug fbee86b: lint-bdd only looked at modules/<module>/{features,steps,pages}, so every feature kept
// in the documented nested layout (modules/<module>/<feature>/…) was silently skipped by B/C/E/F/H.
// Law: a violation is reported wherever its features/ steps/ pages/ directory sits below a module.
test('lint-bdd reports a violation at any nesting depth of features/ steps/ pages/', async () => {
  const placements = [];
  for (const kind of ['features', 'steps', 'pages']) {
    for (let depth = 0; depth <= 3; depth++) {
      const i = placements.length;
      const where = fc.record({ module: dirName, nesting: fc.array(dirName, { minLength: depth, maxLength: depth }) });
      const [{ module, nesting }] = fc.sample(where, { seed: SEED + i, numRuns: 1 });
      placements.push({ i, kind, dir: path.join(module, ...nesting, kind) });
    }
  }
  await withRoot(async (root) => {
    for (const p of placements) {
      if (p.kind === 'features') write(root, `modules/${p.dir}/p${p.i}.feature`, `Feature: generated\n\n  Scenario: untagged ${p.i}\n    Given x\n`);
      if (p.kind === 'steps') write(root, `modules/${p.dir}/p${p.i}.steps.ts`, "await page.locator('div.cls').click();\n");
      if (p.kind === 'pages') write(root, `modules/${p.dir}/P${p.i}Page.ts`, 'await page.request.get(url);\n');
    }
    const result = await lint(root);
    assert.equal(result.status, 1);
    const reported = (key, prefix) => result.check(key).violations.some((v) => v.startsWith(prefix));
    for (const p of placements) {
      const where = `depth ${p.dir.split(path.sep).length - 2} (${p.dir})`;
      if (p.kind === 'features') {
        assert.ok(reported('B', `p${p.i}.feature line 3:`), `Check B missed the untagged scenario at ${where}`);
        assert.ok(reported('F', `p${p.i}.feature line 3: missing case-ID tag`), `Check F missed the scenario at ${where}`);
      }
      if (p.kind === 'steps') {
        assert.ok(reported('C', `p${p.i}.steps.ts:1:`), `Check C missed the direct locator at ${where}`);
        assert.ok(reported('E', `${p.dir}/p${p.i}.steps.ts:1: CSS class selector`), `Check E missed the CSS selector at ${where}`);
      }
      if (p.kind === 'pages') assert.ok(reported('H', `${p.dir}/P${p.i}Page.ts:1:`), `Check H missed page.request at ${where}`);
    }
    assert.equal(result.check('B').violations.length, placements.filter((p) => p.kind === 'features').length);
  });
});

// bug 3c7cf72 (two fixes in Check C / Check E, one law): (1) Check E's bare-CSS-selector rule used
// the lookbehind (?<![.w]) instead of (?<![.\w]), so a POM identifier ending in "page"
// (loginpage.locator('div.x')) was reported as a bare page call; (2) Check C skipped every line of
// modules/common/steps/common.steps.ts that mentioned getByRole or frameLocator.
// Law: a direct locator is reported iff `page` is the bare fixture — never for an identifier that
// merely ends in "page" nor for property access (this.page) — Check E agrees line for line with
// Check C on `page.locator('tag.class')`, and common.steps.ts is judged exactly like a module step file.
test('lint-bdd flags a direct locator iff it is called on the bare page, in module and common steps alike', async () => {
  const identifier = fc.stringMatching(/^[A-Za-z_][A-Za-z0-9_]{0,5}$/);
  const lead = fc.constantFrom('await ', 'const el = ', 'return ', '(', '  await ', 'expect(', '');
  const owner = fc.oneof(
    fc.constant({ text: '', bare: true }),
    identifier.map((id) => ({ text: id, bare: false })),
    identifier.map((id) => ({ text: `${id}.`, bare: false })),
  );
  const cssLocator = fc.record({
    lead,
    owner,
    tag: fc.stringMatching(/^[a-z]{1,5}$/),
    classes: fc.array(fc.stringMatching(/^[A-Za-z0-9_-]{1,6}$/), { minLength: 1, maxLength: 2 }),
    quote: fc.constantFrom("'", '"', '`'),
  }).map((l) => ({
    direct: l.owner.bare,
    css: l.owner.bare,
    text: `${l.lead}${l.owner.text}page.locator(${l.quote}${l.tag}.${l.classes.join('.')}${l.quote});`,
  }));
  const roleLocator = fc.record({ lead, owner, role: fc.constantFrom('button', 'link', 'textbox'), framed: fc.boolean() }).map((l) => ({
    direct: l.owner.bare && !l.framed,
    css: false,
    text: `${l.lead}${l.owner.text}page.${l.framed ? "frameLocator('#app')." : ''}getByRole('${l.role}');`,
  }));
  const lines = fc.sample(fc.oneof(cssLocator, roleLocator), { seed: SEED, numRuns: 100 });
  for (const kind of ['direct', 'css']) assert.ok(lines.some((l) => l[kind]) && lines.some((l) => !l[kind]));
  await withRoot(async (root) => {
    const source = lines.map((l) => l.text).join('\n') + '\n';
    write(root, 'modules/demo/feat/steps/demo.steps.ts', source);
    write(root, 'modules/common/steps/common.steps.ts', source);
    const result = await lint(root);
    const numbered = (kind) => lines.flatMap((l, i) => (l[kind] ? [i + 1] : []));
    const flaggedBy = (key, pattern) => result.check(key).violations.map((v) => pattern.exec(v)).filter(Boolean).map((m) => Number(m[1]));
    assert.deepEqual(flaggedBy('E', /^demo\/feat\/steps\/demo\.steps\.ts:(\d+): CSS class selector/), numbered('css'));
    assert.deepEqual(flaggedBy('C', /^demo\.steps\.ts:(\d+): direct/), numbered('direct'));
    assert.deepEqual(flaggedBy('C', /^common\.steps\.ts:(\d+): direct/), numbered('direct'));
  });
});

/** One seeded violation per check, each chosen so that no other check reacts to it. */
function seedViolations(root, keys) {
  const has = (key) => keys.includes(key);
  write(root, 'modules/zz/feat/features/zz.feature', [
    'Feature: zz', '', '  @ZZ-FT-001 @regression', '  Scenario: clean', '    Given x',
    ...(has('B') ? ['', '  @ZZ-FT-002', '  Scenario: no required tag', '    Given x'] : []),
    ...(has('F') ? ['', '  @regression', '  Scenario: no case id', '    Given x'] : []),
  ].join('\n') + '\n');
  write(root, 'modules/zz/feat/steps/zz.steps.ts', [
    '// steps',
    ...(has('C') ? ["await page.getByRole('button').click();"] : []),
    ...(has('D') ? ['const name = "e2e-名字";'] : []),
    ...(has('E') ? ['await page.waitForTimeout(100);'] : []),
  ].join('\n') + '\n');
  write(root, 'modules/zz/feat/pages/ZzPage.ts', [
    '// page object',
    ...(has('H') ? ["await page.request.get('/api/v1/users/me');"] : []),
    ...(has('I') ? ["await controlledWait(page, 300, 'debounce');"] : []),
  ].join('\n') + '\n');
  write(root, 'modules/zz/feat/cases/manual-test-cases-cn.csv', toCsv([
    HEADER,
    caseRow('ZZ-FT-001'),
    ...(has('G') ? [caseRow('ZZ-FT-003', { exec: '手工测试' })] : []),
    ...(has('J') ? [caseRow('ZZ-FT-004', { exec: EXEC_TYPE_CN.BACKEND })] : []),
  ]));
}

// invariant [TESTED]: the nine checks are independent and the exit code is exactly "some gating check
// failed" — a seeded violation fails its own check and no other, Check H is report-only (never
// changes the exit code), and a clean tree exits 0. Covers 16 of the 512 violation subsets: none,
// every single check, all nine, and five random mixes.
test('lint-bdd: each check fails only on its own violation; exit code = any gating check failed', async () => {
  const keys = Object.keys(LABEL);
  const subsets = [[], keys, ...keys.map((key) => [key]), ...fc.sample(fc.subarray(keys, { minLength: 2, maxLength: 8 }), { seed: SEED, numRuns: 5 })];
  await Promise.all(subsets.map((subset) => withRoot(async (root) => {
    seedViolations(root, subset);
    const result = await lint(root);
    const failed = keys.filter((key) => !result.check(key).passed);
    assert.deepEqual(failed, keys.filter((key) => subset.includes(key)), `seeded [${subset}]`);
    assert.equal(result.status, subset.some((key) => GATING.includes(key)) ? 1 : 0, `seeded [${subset}]`);
  })));
});

function copyTree(from, to, transform) {
  for (const entry of fs.readdirSync(from, { withFileTypes: true })) {
    const source = path.join(from, entry.name);
    const target = path.join(to, entry.name);
    if (entry.isDirectory()) copyTree(source, target, transform);
    else write(to, entry.name, transform(fs.readFileSync(source, 'utf8')));
  }
}

// invariant [TESTED]: line endings are not part of the verdict. The repository's own modules tree
// passes every check in this harness (the same result `npm run lint:bdd` gives), and still passes
// after every file is rewritten with CRLF line endings (a Windows checkout with core.autocrlf).
test('lint-bdd verdict on the real modules tree is unchanged by CRLF line endings', async () => {
  const [lf, crlf] = await Promise.all([(text) => text, (text) => text.replace(/\r?\n/g, '\r\n')].map((transform) => withRoot(async (root) => {
    copyTree(path.join(AUTOTEST, 'modules'), path.join(root, 'modules'), transform);
    copyTree(path.join(AUTOTEST, 'core/helpers'), path.join(root, 'core/helpers'), transform);
    const result = await lint(root);
    return { status: result.status, checks: [...result.checks] };
  })));
  assert.equal(lf.status, 0, JSON.stringify(lf.checks));
  assert.deepEqual(crlf, lf);
});

const UNTAGGED = 'Feature: generated\n\n  Scenario: untagged\n    Given x\n';

// invariant [TESTED]: lint-bdd checks every feature file the runner executes. Playwright's glob is
// modules/**/*.feature, so Checks B and F read every .feature under modules/ — in features/<sub>/,
// next to features/ and under modules/common too, not only the files directly inside a directory
// named `features` under a non-common module (residual of fbee86b).
test('lint-bdd checks every feature file Playwright runs', async () => {
  const locations = ['modules/demo/feat/features/sub/a.feature', 'modules/demo/feat/b.feature', 'modules/common/features/c.feature'];
  await withRoot(async (root) => {
    for (const rel of locations) write(root, rel, UNTAGGED);
    const result = await lint(root);
    for (const rel of locations) {
      assert.ok(result.check('B').violations.some((v) => v.startsWith(`${path.basename(rel)} line 3:`)), `untagged scenario in ${rel} not reported`);
      assert.ok(result.check('F').violations.some((v) => v.startsWith(`${path.basename(rel)} line 3: missing case-ID tag`)), `scenario without a case ID in ${rel} not reported`);
    }
    assert.equal(result.status, 1);
  });
});

// invariant [TESTED]: every scenario the Gherkin parser yields carries a required tag and a case ID,
// whichever keyword introduces it — Checks B and F recognise `Scenario:` and `Scenario Outline:` and
// their synonyms `Example:` and `Scenario Template:`. The `Examples:` table of an outline is not a
// scenario (exactly two violations per check below).
test('lint-bdd checks scenarios written with the Example / Scenario Template keywords', async () => {
  await withRoot(async (root) => {
    write(root, 'modules/demo/feat/features/demo.feature', [
      'Feature: generated', '', '  Example: untagged example', '    Given x', '',
      '  Scenario Template: untagged template <a>', '    Given <a>', '    Examples:', '      | a |', '      | 1 |', '',
    ].join('\n'));
    const result = await lint(root);
    assert.equal(result.check('B').violations.length, 2);
    assert.equal(result.check('F').violations.length, 2);
    assert.equal(result.status, 1);
  });
});

// invariant [TESTED]: lint-bdd checks every step file Playwright loads. The step glob is
// modules/**/steps/**/*.ts, so the step checks (C direct locator, E stability, H page.request) read
// every .ts at any depth below a steps/ directory, modules/common included — not only *.steps.ts
// directly inside a module's steps/ directory plus modules/common/steps/common.steps.ts.
test('lint-bdd checks every step file Playwright loads', async () => {
  const locations = [
    'modules/demo/feat/steps/sub/nested.steps.ts', 'modules/common/steps/session.steps.ts', 'modules/demo/feat/steps/shared.ts',
  ];
  const source = [
    "await page.getByRole('button').click();", "await page.locator('div.cls').click();", 'await page.waitForTimeout(100);',
    'await page.request.get(url);', '',
  ].join('\n');
  await withRoot(async (root) => {
    for (const rel of locations) write(root, rel, source);
    const result = await lint(root);
    const reported = (key, prefix) => result.check(key).violations.some((v) => v.startsWith(prefix));
    for (const rel of locations) {
      const inModules = path.relative('modules', rel);
      assert.ok(reported('C', `${path.basename(rel)}:1:`), `direct locator in ${rel} not reported`);
      assert.ok(reported('E', `${inModules}:2: CSS class selector`), `CSS selector in ${rel} not reported`);
      assert.ok(reported('E', `${inModules}:3: waitForTimeout in step`), `waitForTimeout in ${rel} not reported`);
      assert.ok(reported('H', `${inModules}:4:`), `page.request in ${rel} not reported`);
    }
    assert.equal(result.status, 1);
  });
});

// invariant [TESTED]: a case ID names exactly one documented case. Check G rejects a 用例编号 that
// appears in a second row — of the same file or of another module's file — and names where it was
// first documented (classify-cases and the coverage report key their maps by ID, so the later row
// would silently replace the earlier one).
test('lint-bdd rejects a case ID documented twice', async () => {
  await withRoot(async (root) => {
    write(root, 'modules/aa/feat/cases/manual-test-cases-cn.csv', toCsv([HEADER, caseRow('AA-FT-001'), caseRow('AA-FT-001', { title: 'another case' })]));
    write(root, 'modules/bb/feat/cases/manual-test-cases-cn.csv', toCsv([HEADER, caseRow('AA-FT-001', { title: 'third case' })]));
    const result = await lint(root);
    assert.equal(result.status, 1);
    // Three rows share the ID: one is the first documented (whichever file is read first), the other
    // two are each reported with their own location and the first one's.
    const rows = ['aa/feat/cases/manual-test-cases-cn.csv:2', 'aa/feat/cases/manual-test-cases-cn.csv:3', 'bb/feat/cases/manual-test-cases-cn.csv:2'];
    const reported = result.check('G').violations.map((v) => /^(\S+): duplicate 用例编号 AA-FT-001 \(first documented at (\S+)\)$/.exec(v));
    assert.equal(reported.length, 2);
    assert.ok(reported.every(Boolean), result.check('G').violations.join('\n'));
    assert.equal(reported[0][2], reported[1][2]);
    assert.deepEqual([reported[0][2], ...reported.map((m) => m[1])].sort(), rows);
    for (const key of GATING.filter((k) => k !== 'G')) assert.ok(result.check(key).passed, `Check ${key}`);
  });
});

// ── gen-failed-cases-csv.mjs ─────────────────────────────────────────────

const REPORT_HEADER = ['用例名称', '测试目的', '测试步骤', '失败原因'];
const text = fc.oneof(
  fc.array(fc.constantFrom('a', 'Z', '7', ' ', ',', '"', "'", '\n', '\r\n', '\t', '测', '试', '😀', ';', '='), { minLength: 1, maxLength: 14 }).map((c) => c.join('')),
  fc.string({ unit: 'grapheme', minLength: 1, maxLength: 14 }),
);
const stepTitle = fc.oneof(
  fc.tuple(fc.constantFrom('Given', 'When', 'Then', 'And', 'But'), text).map(([keyword, rest]) => ({ title: `${keyword} ${rest}`, gherkin: true })),
  fc.constantFrom('Before Hooks', 'After Hooks', 'page.goto(/login)', 'expect.toBeVisible', 'Givenchy bag', '').map((title) => ({ title, gherkin: false })),
);
const errorMessage = fc.oneof(
  text,
  fc.tuple(text, text).map(([a, b]) => `\x1b[31mError:\x1b[39m ${a}\n\n    \x1b[2mat\x1b[22m ${b}`),
  fc.integer({ min: 480, max: 700 }).map((n) => 'x'.repeat(n)),
);
const attempt = (status) => fc.record({ steps: fc.array(stepTitle, { maxLength: 5 }), message: errorMessage, viaErrors: fc.boolean() })
  .map((a) => ({ ...a, status }));
const OUTCOMES = {
  failed: { ok: false, testStatus: 'unexpected', statuses: ['failed'], fails: true },
  timedOut: { ok: false, testStatus: 'unexpected', statuses: ['timedOut'], fails: true },
  failedTwice: { ok: false, testStatus: 'unexpected', statuses: ['failed', 'failed'], fails: true },
  passed: { ok: true, testStatus: 'expected', statuses: ['passed'], fails: false },
  flaky: { ok: true, testStatus: 'flaky', statuses: ['failed', 'passed'], fails: false },
  skipped: { ok: true, testStatus: 'skipped', statuses: ['skipped'], fails: false },
  interrupted: { ok: false, testStatus: 'unexpected', statuses: ['interrupted'], fails: false },
};
const spec = fc.constantFrom(...Object.keys(OUTCOMES)).chain((outcome) => fc.record({
  outcome: fc.constant(outcome),
  title: text,
  tags: fc.subarray(['AUTH-LGN-001', 'HOME-DSH-012', 'smoke', 'regression', 'negative', 'ZZ-A1-0007']),
  attempts: fc.tuple(...OUTCOMES[outcome].statuses.map(attempt)),
  depth: fc.nat(2),
}));

function playwrightReport(specs) {
  const toSpec = (s) => ({
    title: s.title,
    ok: OUTCOMES[s.outcome].ok,
    tags: s.tags,
    tests: [{
      status: OUTCOMES[s.outcome].testStatus,
      results: s.attempts.map((a) => ({
        status: a.status,
        steps: a.steps.map((step) => ({ title: step.title })),
        ...(a.viaErrors ? { errors: [{ message: a.message }] } : { error: { message: a.message } }),
      })),
    }],
  });
  const nest = (s) => Array.from({ length: s.depth }).reduce((inner) => ({ title: 'describe', suites: [inner] }), { title: 'file', specs: [toSpec(s)] });
  return { suites: specs.map(nest) };
}

/** What the CSV must say about one failing spec, derived from the generated facts, not from the script. */
function expectedRow(s) {
  const failing = s.attempts[0];
  const ids = s.tags.filter((tag) => /^[A-Z]+-[A-Z0-9]+-\d+$/.test(tag)).map((tag) => `@${tag}`).join('/');
  const reason = failing.message.replace(ANSI, '').replace(/\s+/g, ' ').trim();
  return [
    ids ? `${ids} ${s.title}` : s.title,
    s.title,
    failing.steps.filter((step) => step.gherkin).map((step) => step.title.trim()).join(' / '),
    reason.length > 500 ? `${reason.slice(0, 500)}…` : reason,
  ];
}

// bug 3c7cf72: failed-case CSV history lived in report/test-results, the directory Playwright wipes
// at the start of every run. This is the script's half of the law "history is never lost": a run
// only ever adds one new file and leaves every earlier CSV byte-identical. (The config's half —
// Playwright's outputDir is a different directory — is asserted against the real config in
// core/release-check/tests/autotest-runtime.property.test.ts.)
// Also invariant [TESTED]: conservation and round-trip — the CSV has exactly one row per spec whose
// test ended failed / timedOut (passed, flaky, skipped and interrupted specs never appear), cells
// survive commas, quotes, newlines, CJK and emoji, the reason is one ANSI-free line of at most 500
// characters plus an ellipsis, and a run with no failure (or no report) writes nothing.
test('gen-failed-cases-csv: one row per failed spec, cells round-trip, earlier CSVs untouched', async () => {
  const runs = fc.sample(fc.array(spec, { maxLength: 6 }), { seed: SEED, numRuns: 14 });
  assert.ok(runs.some((specs) => specs.some((s) => OUTCOMES[s.outcome].fails)) && runs.some((specs) => !specs.some((s) => OUTCOMES[s.outcome].fails)));
  await withRoot(async (root) => {
    copyReal(root, ['core/runner/gen-failed-cases-csv.mjs']);
    const outDir = path.join(root, 'report/test-results');
    const history = new Map([['failed-cases-old-20200101-000000.csv', '﻿用例名称,测试目的,测试步骤,失败原因\r\nold,old,,boom\r\n'], ['notes.txt', 'kept']]);
    for (const [name, content] of history) write(outDir, name, content);
    const snapshot = () => new Map(fs.readdirSync(outDir).map((name) => [name, fs.readFileSync(path.join(outDir, name), 'utf8')]));

    const missing = await run([path.join(root, 'core/runner/gen-failed-cases-csv.mjs'), 'no-report']);
    assert.equal(missing.status, 0);
    assert.deepEqual(snapshot(), history);

    for (const [i, specs] of runs.entries()) {
      const env = `env${i}`;
      write(root, `report/test-reports-${env}/playwright/results.json`, JSON.stringify(playwrightReport(specs)));
      const result = await run([path.join(root, 'core/runner/gen-failed-cases-csv.mjs'), env]);
      assert.equal(result.status, 0, result.stderr);
      const after = snapshot();
      for (const [name, content] of history) assert.equal(after.get(name), content, `${name} was modified or removed`);
      const created = [...after.keys()].filter((name) => !history.has(name));
      const expected = specs.filter((s) => OUTCOMES[s.outcome].fails).map(expectedRow);
      if (expected.length === 0) {
        assert.deepEqual(created, [], 'a run without failures must not write a CSV');
        continue;
      }
      assert.equal(created.length, 1);
      assert.match(created[0], new RegExp(`^failed-cases-${env}-\\d{8}-\\d{6}\\.csv$`));
      const content = after.get(created[0]);
      assert.equal(content.charCodeAt(0), 0xfeff, 'UTF-8 BOM for Excel');
      assert.deepEqual(splitRecords(content.slice(1)).map(parseCsvLine), [REPORT_HEADER, ...expected]);
      history.set(created[0], content);
    }
  });
});

// ── automation-coverage.mjs ──────────────────────────────────────────────

const coverageCase = fc.record({
  title: fc.constantFrom('Render settings form', 'Upload published agent as template', 'Open the list', 'Republish refreshes its template'),
  notes: fc.constantFrom('', 'requires fault injection of the TTS provider', 'Manual-Prod-Unsafe', '由后端单测覆盖：test_x.py', '对应验收：A3'),
  exec: fc.constantFrom(...Object.values(EXEC_TYPE_CN), ''),
  tagged: fc.boolean(),
  module: fc.constantFrom('aa', 'bb'),
});

// invariant [TESTED]: the coverage report is the arithmetic it documents — Backend-Unit rows leave
// both numerator and denominator, coverage = tagged / scored, and the exit code is non-zero iff
// coverage is below --min or a PROD / FAULT case has a feature (production-safety gate). Checked
// against the real CLI (`--root`) on generated trees.
test('automation-coverage: reported ratio and exit code follow the documented formula', async () => {
  const trees = fc.sample(fc.record({ cases: fc.array(coverageCase, { maxLength: 8 }), min: fc.constantFrom(null, 0, 50, 80, 100) }), { seed: SEED, numRuns: 16 });
  await Promise.all(trees.map(({ cases, min }) => withRoot(async (root) => {
    const ids = cases.map((_, i) => `CV-FT-${String(i + 1).padStart(3, '0')}`);
    for (const module of ['aa', 'bb']) {
      const mine = cases.flatMap((c, i) => (c.module === module ? [{ ...c, id: ids[i] }] : []));
      write(root, `modules/${module}/feat/cases/manual-test-cases-cn.csv`, toCsv([HEADER, ...mine.map((c) => caseRow(c.id, c))]));
      write(root, `modules/${module}/feat/features/${module}.feature`,
        ['Feature: generated', '', ...mine.filter((c) => c.tagged).flatMap((c) => [`  @${c.id} @regression`, `  Scenario: ${c.id}`, '    Given x', ''])].join('\n'));
    }
    const classOf = (c) => classify(c.title, c.notes, c.exec).code;
    const scored = cases.filter((c) => classOf(c) !== 'BACKEND');
    const automated = scored.filter((c) => c.tagged).length;
    const pct = scored.length ? (100 * automated) / scored.length : 0;
    const gate = cases.some((c) => c.tagged && ['PROD', 'FAULT'].includes(classify(c.title, c.notes).code));

    const result = await run([path.join(AUTOTEST, 'core/runner/automation-coverage.mjs'), '--root', root, ...(min === null ? [] : ['--min', String(min)])]);
    assert.equal(result.stdout.split('\n')[0], `Automation coverage: ${automated}/${scored.length} = ${pct.toFixed(1)}%`);
    assert.equal(result.stdout.includes('后端单测'), cases.length > scored.length);
    assert.equal(result.stderr.includes('PRODUCTION-SAFETY GATE VIOLATION'), gate);
    assert.equal(result.status, gate || (min !== null && pct < min) ? 1 : 0);
  })));
});
