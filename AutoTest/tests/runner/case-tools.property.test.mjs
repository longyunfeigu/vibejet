// Property tests for the pure runner libraries: case-index, classify-rules, classify-cases, guardrails.
// Each test names the fixed bug (`// bug <sha>: …`) or the invariant with its evidence level
// (`// invariant [PROVED-EXHAUSTIVE | TESTED | COUNTEREXAMPLE]: …`). A COUNTEREXAMPLE bracket may
// add `latent, <why nothing in today's tree reaches it>`. Counterexamples assert the invariant and
// are registered with counterexample(): a strict expected failure (see counterexample.mjs). None is
// open in this file.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import fc from 'fast-check';
import {
  AUTOTEST_ROOT, buildCaseIndex, collectAutomatedIds, parseCsvLine, splitRecords,
} from '../../core/runner/lib/case-index.mjs';
import { classify, EXEC_TYPE, EXEC_TYPE_CN } from '../../core/runner/lib/classify-rules.mjs';
import { decideCode, patchCsv, replaceFieldInRecord } from '../../core/runner/classify-cases.mjs';
import {
  BACKEND_UNIT_CN, EXEC_TYPES_CN, collectFeatureCaseIds, countControlledWaits, findApiCallViolations,
  findBackendUnitViolations,
} from '../../core/runner/lib/guardrails.mjs';

// Fixed seed: every run explores the same examples.
const RUNS = { seed: 20261205, numRuns: 200 };
const FS_RUNS = { seed: 20261205, numRuns: 40 };

const HEADER = [
  '用例编号', '需求/缺陷编号', '模块', '功能点', '场景标题', '用例类型', '优先级', '执行方式',
  '前置条件', '测试数据', '测试步骤', '预期结果', '后置清理', 'BDD 标签', '负责人', '备注',
];
const ID_COL = 0;
const TITLE_COL = 4;
const EXEC_COL = 7;
const NOTES_COL = 15;
const CODES = Object.keys(EXEC_TYPE);

// ── generators ───────────────────────────────────────────────────────────

/** Cell text that stresses a CSV reader: separators, quotes, both newline styles, CJK, emoji. */
const cellText = fc.oneof(
  fc.array(fc.constantFrom('a', 'Z', '7', ' ', ',', '"', '\n', '\r', "'", '|', ';', '=', '#', '测', '试', 'é', '😀', '\t'), { maxLength: 12 })
    .map((chars) => chars.join('')),
  fc.string({ unit: 'grapheme', maxLength: 12 }),
);
/** Same, but never blank after trim (so a generated value survives the index's trim()). */
const csvEncode = (value) => (/[",\r\n]/.test(value) ? `"${value.replace(/"/g, '""')}"` : value);
const toCsv = (rows, eol = '\n', trailingEol = true) =>
  rows.map((row) => row.map(csvEncode).join(',')).join(eol) + (trailingEol ? eol : '');

/** Case IDs in the strict format lint-bdd Check F accepts: @{2-5 letters}-{alnum}-{3-4 digits}. */
const caseId = fc.tuple(
  fc.stringMatching(/^[A-Z]{2,5}$/), fc.stringMatching(/^[A-Z0-9]{1,4}$/), fc.stringMatching(/^[0-9]{3,4}$/),
).map((parts) => parts.join('-'));
const caseIds = (max) => fc.uniqueArray(caseId, { minLength: 1, maxLength: max });

/** Notes / titles built from the phrases the classifier reacts to, mixed with arbitrary text. */
const classifierText = fc.array(
  fc.oneof(
    fc.string({ unit: 'grapheme', maxLength: 16 }),
    fc.constantFrom(
      'Upload published agent as template', 'Republish refreshes its template', 'reverse-sync', 'cross-region import',
      'requires fault injection of the TTS provider', 'kill the pod', 'direct DB GRANT revoke', 'controlled network outage',
      'Manual-Prod-Unsafe', 'Manual-Fault-Injection', 'Backend-Unit', '由后端单测覆盖：test_x.py', '另由后端单测覆盖',
      '对应验收：A3', 'Render settings form',
    ),
  ),
  { maxLength: 4 },
).map((parts) => parts.join(' '));
const NON_BACKEND_EXEC = ['', ...Object.values(EXEC_TYPE_CN), ...Object.values(EXEC_TYPE)]
  .filter((v) => v !== EXEC_TYPE.BACKEND && v !== EXEC_TYPE_CN.BACKEND);
const nonBackendExec = fc.constantFrom(...NON_BACKEND_EXEC);

function withTempDir(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'runner-prop-'));
  try {
    return fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
function writeFile(root, rel, content) {
  const full = path.join(root, rel);
  fs.mkdirSync(path.dirname(full), { recursive: true });
  fs.writeFileSync(full, content);
  return full;
}
const featureSource = (ids) =>
  ['Feature: generated', '', ...ids.flatMap((id) => [`  @${id} @regression`, `  Scenario: ${id}`, '    Given x', ''])].join('\n');

// ── case-index: CSV reading ──────────────────────────────────────────────

// invariant [TESTED]: splitRecords + parseCsvLine read back exactly what an RFC 4180 writer wrote —
// commas, quotes, CR / LF inside quoted cells, CJK and emoji never shift a column or split a record.
test('CSV round-trip: any cell text survives splitRecords + parseCsvLine', () => {
  fc.assert(fc.property(
    fc.array(fc.array(cellText, { minLength: 2, maxLength: 5 }), { minLength: 1, maxLength: 6 }),
    fc.constantFrom('\n', '\r\n'),
    fc.boolean(),
    (rows, eol, trailingEol) => {
      const parsed = splitRecords(toCsv(rows, eol, trailingEol)).map(parseCsvLine);
      assert.deepEqual(parsed, rows);
    },
  ), RUNS);
});

// bug 3c7cf72: coverage counted *.pending.feature (never run by Playwright) as automated.
// Law: a case ID is automated iff it is tagged in a file the runner executes — *.cn.feature and
// *.pending.feature contribute nothing, at any directory depth.
// Also invariant [TESTED]: for IDs in the strict lint format, guardrails.collectFeatureCaseIds and
// case-index's own tag regex extract the same set from the same file.
test('collectAutomatedIds counts exactly the IDs tagged in executable feature files', () => {
  const featureFile = fc.record({
    dirs: fc.array(fc.stringMatching(/^[a-z]{1,6}$/), { minLength: 1, maxLength: 3 }),
    base: fc.stringMatching(/^[a-z][a-z0-9-]{0,7}$/),
    kind: fc.constantFrom('plain', 'pending', 'cn'),
  });
  fc.assert(fc.property(
    caseIds(8).chain((ids) => fc.tuple(
      fc.constant(ids),
      fc.array(featureFile, { minLength: 1, maxLength: 4 }),
      fc.array(fc.nat(3), { minLength: ids.length, maxLength: ids.length }),
    )),
    ([ids, files, owners]) => withTempDir((root) => {
      const modulesDir = path.join(root, 'modules');
      const expected = new Set();
      const taken = new Set();
      files.forEach((file, fileIdx) => {
        const suffix = { plain: '.feature', pending: '.pending.feature', cn: '.cn.feature' }[file.kind];
        const rel = path.join(...file.dirs, `${file.base}-${fileIdx}${suffix}`);
        if (taken.has(rel)) return;
        taken.add(rel);
        const mine = ids.filter((_, i) => owners[i] % files.length === fileIdx);
        const source = featureSource(mine);
        writeFile(modulesDir, rel, source);
        assert.deepEqual([...collectFeatureCaseIds(source)].sort(), [...mine].sort());
        if (file.kind === 'plain') mine.forEach((id) => expected.add(id));
      });
      assert.deepEqual([...collectAutomatedIds(modulesDir)].sort(), [...expected].sort());
    }),
  ), FS_RUNS);
});

// invariant [TESTED]: buildCaseIndex conserves rows — every data row with a case ID becomes exactly
// one case carrying its (trimmed) title / execution type / notes, whatever those cells contain;
// `automated` is true iff the ID is tagged in a feature; total and automated are the matching counts.
test('buildCaseIndex: one case per CSV row, cells intact, automated iff tagged', () => {
  const row = fc.record({
    title: cellText, notes: cellText, exec: fc.oneof(fc.constantFrom(...EXEC_TYPES_CN, ''), cellText), tagged: fc.boolean(),
  });
  fc.assert(fc.property(
    caseIds(6).chain((ids) => fc.tuple(fc.constant(ids), fc.array(row, { minLength: ids.length, maxLength: ids.length }))),
    fc.constantFrom('\n', '\r\n'),
    ([ids, rows], eol) => withTempDir((root) => {
      const records = rows.map((r, i) => {
        const cells = HEADER.map(() => '');
        cells[ID_COL] = ids[i];
        cells[TITLE_COL] = r.title;
        cells[EXEC_COL] = r.exec;
        cells[NOTES_COL] = r.notes;
        return cells;
      });
      writeFile(root, 'modules/demo/feat/cases/manual-test-cases-cn.csv', toCsv([HEADER, ...records], eol));
      writeFile(root, 'modules/demo/feat/features/demo.feature', featureSource(ids.filter((_, i) => rows[i].tagged)));
      const index = buildCaseIndex(root);
      assert.equal(index.total, ids.length);
      assert.equal(index.automated, rows.filter((r) => r.tagged).length);
      assert.deepEqual(
        index.cases.map((c) => [c.caseId, c.module, c.title, c.executionType, c.notes, c.automated]),
        rows.map((r, i) => [ids[i], 'demo', r.title.trim(), r.exec.trim(), r.notes.trim(), r.tagged]),
      );
    }),
  ), FS_RUNS);
});

// invariant [TESTED]: "automated" means a runnable scenario carries the tag. A scenario that was
// commented out does not count (collectAutomatedIds skips Gherkin comment lines), and commenting one
// scenario out does not hide the live scenario next to it.
test('a commented-out scenario is not counted as automated', () => {
  withTempDir((root) => {
    writeFile(root, 'modules/demo/feat/cases/manual-test-cases-cn.csv', toCsv([HEADER, ['DEMO-FT-001', ...HEADER.slice(1).map(() => '')]]));
    const feature = writeFile(root, 'modules/demo/feat/features/demo.feature',
      'Feature: demo\n\n  # @DEMO-FT-001 @regression\n  # Scenario: disabled until the flaky step is fixed\n  #   Given x\n');
    assert.equal(buildCaseIndex(root).automated, 0);
    fs.appendFileSync(feature, '\n  @DEMO-FT-002 @regression\n  Scenario: live\n    Given x\n');
    assert.deepEqual([...collectAutomatedIds(path.join(root, 'modules'))], ['DEMO-FT-002']);
  });
});

// ── classify-rules ───────────────────────────────────────────────────────

// invariant [PROVED-EXHAUSTIVE]: the three vocabularies of the same fact agree — every class code
// has an English and a Chinese execution type, the Chinese values are exactly lint-bdd's Check G
// vocabulary (guardrails.EXEC_TYPES_CN), values are pairwise distinct, and the Backend-Unit constant
// is shared. Enumerates every key of EXEC_TYPE / EXEC_TYPE_CN.
test('execution-type vocabularies agree across classify-rules and guardrails', () => {
  assert.deepEqual(Object.keys(EXEC_TYPE_CN).sort(), [...CODES].sort());
  for (const code of CODES) {
    assert.equal(typeof EXEC_TYPE[code], 'string', code);
    assert.ok(EXEC_TYPES_CN.includes(EXEC_TYPE_CN[code]), `${code} -> ${EXEC_TYPE_CN[code]}`);
  }
  assert.equal(new Set(Object.values(EXEC_TYPE)).size, CODES.length);
  assert.deepEqual([...EXEC_TYPES_CN].sort(), Object.values(EXEC_TYPE_CN).sort());
  assert.equal(BACKEND_UNIT_CN, EXEC_TYPE_CN.BACKEND);
});

// invariant [TESTED]: classification is total and deterministic — any title / notes / column text
// (what a CSV cell can hold; the two optional arguments may also be omitted) lands in exactly one
// known class, with the execution type of that class, and asking twice gives the same answer
// (no regex state leaks between calls).
test('classify is total and deterministic', () => {
  const text = fc.oneof(classifierText, fc.string({ unit: 'binary', maxLength: 40 }));
  const optional = fc.oneof(text, fc.constant(undefined));
  fc.assert(fc.property(text, optional, optional, (title, notes, exec) => {
    const first = classify(title, notes, exec);
    assert.ok(CODES.includes(first.code), String(first.code));
    assert.equal(first.execType, EXEC_TYPE[first.code]);
    assert.deepEqual(classify(title, notes, exec), first);
  }), RUNS);
});

// invariant [TESTED]: the documented precedence holds for arbitrary surrounding text —
// Backend-Unit (column or Notes marker) beats everything; a Manual-Fault-Injection pin beats every
// non-backend rule; a Manual-Prod-Unsafe pin beats the title / notes heuristics; and for rows that are
// not Backend-Unit the current column value never changes the class.
test('classify precedence: BACKEND > FAULT pin > PROD pin > heuristics; column only matters for Backend-Unit', () => {
  fc.assert(fc.property(classifierText, classifierText, nonBackendExec, nonBackendExec, (title, notes, exec, otherExec) => {
    assert.equal(classify(title, `${notes} Backend-Unit`, exec).code, 'BACKEND');
    assert.equal(classify(title, notes, EXEC_TYPE_CN.BACKEND).code, 'BACKEND');
    assert.equal(classify(title, notes, ` ${EXEC_TYPE.BACKEND} `).code, 'BACKEND');
    const base = classify(title, notes, exec);
    assert.deepEqual(classify(title, notes, otherExec), base);
    if (base.code === 'BACKEND') return;
    assert.equal(classify(title, `${notes} Manual-Fault-Injection`, exec).code, 'FAULT');
    if (base.code !== 'FAULT') assert.equal(classify(title, `${notes} Manual-Prod-Unsafe`, exec).code, 'PROD');
  }), RUNS);
});

// invariant [TESTED]: decideCode is a fixed point of its own write-back. Writing the decided class
// into the Execution Type column and deciding again gives the same class, so `classify-cases --write`
// cannot oscillate. The tally bucket is always one of the five counters main() initialises.
test('decideCode: bucket is a known counter and re-deciding after write-back is stable', () => {
  const BUCKETS = [...CODES, 'Automated'];
  fc.assert(fc.property(classifierText, classifierText, fc.oneof(nonBackendExec, fc.constantFrom(EXEC_TYPE_CN.BACKEND, EXEC_TYPE.BACKEND)), fc.boolean(),
    (title, notes, executionType, automated) => {
      const decided = decideCode({ title, notes, executionType, automated });
      assert.ok(BUCKETS.includes(decided.bucket), decided.bucket);
      assert.equal(decided.execType, EXEC_TYPE[decided.code]);
      if (automated && decided.code !== 'BACKEND') assert.deepEqual([decided.code, decided.bucket], ['AUTO', 'Automated']);
      for (const written of [EXEC_TYPE_CN[decided.code], EXEC_TYPE[decided.code]]) {
        assert.equal(decideCode({ title, notes, executionType: written, automated }).code, decided.code);
      }
    }), RUNS);
});

// ── classify-cases: in-place CSV patching ────────────────────────────────

// invariant [TESTED]: replaceFieldInRecord changes exactly one cell. Every other cell keeps its value
// and its raw bytes (quoting untouched), for any cell content and any in-range column.
test('replaceFieldInRecord replaces only the addressed cell', () => {
  fc.assert(fc.property(
    fc.array(cellText, { minLength: 1, maxLength: 8 }).chain((cells) => fc.tuple(fc.constant(cells), fc.nat(cells.length - 1))),
    fc.constantFrom(...Object.values(EXEC_TYPE_CN), ...Object.values(EXEC_TYPE)),
    ([cells, idx], value) => {
      const encoded = cells.map(csvEncode);
      const out = replaceFieldInRecord(encoded.join(','), idx, value);
      assert.deepEqual(parseCsvLine(out), cells.map((c, i) => (i === idx ? value : c)));
      assert.equal(out, [...encoded.slice(0, idx), value, ...encoded.slice(idx + 1)].join(','));
    },
  ), RUNS);
});

// invariant [TESTED]: a record shorter than the target column keeps its existing cells —
// replaceFieldInRecord returns it unchanged, byte for byte, when the column does not exist.
test('replaceFieldInRecord keeps existing cells when the column does not exist', () => {
  fc.assert(fc.property(fc.array(cellText, { minLength: 1, maxLength: 6 }), fc.integer({ min: 0, max: 4 }), (cells, extra) => {
    const record = cells.map(csvEncode).join(',');
    const out = replaceFieldInRecord(record, cells.length + extra, '自动化测试');
    assert.deepEqual(parseCsvLine(out).slice(0, cells.length), cells);
    assert.equal(out, record);
  }), RUNS);
});

const patchScenario = caseIds(6).chain((ids) => fc.tuple(
  fc.constant(ids),
  fc.array(fc.record({
    cells: fc.array(cellText, { minLength: HEADER.length, maxLength: HEADER.length }),
    exec: fc.constantFrom(...EXEC_TYPES_CN, '', '手工测试', 'Automated'),
    code: fc.option(fc.constantFrom(...CODES), { nil: undefined }),
  }), { minLength: ids.length, maxLength: ids.length }),
  fc.constantFrom('\n', '\r\n'),
));

// invariant [TESTED]: patchCsv rewrites the Execution Type cell of mapped rows and nothing else —
// every other cell of every row is unchanged, unmapped rows are untouched, the returned count is the
// number of cells that differed, a dry run never writes, and a second --write changes nothing
// (idempotent: same bytes, 0 changes).
test('patchCsv: only the Execution Type cell of mapped rows changes; second run is a no-op', () => {
  fc.assert(fc.property(patchScenario, ([ids, rows, eol]) => withTempDir((dir) => {
    const before = rows.map((r, i) => r.cells.map((c, col) => (col === ID_COL ? ids[i] : col === EXEC_COL ? r.exec : c)));
    const codeById = new Map(rows.flatMap((r, i) => (r.code ? [[ids[i], r.code]] : [])));
    const file = writeFile(dir, 'manual-test-cases-cn.csv', toCsv([HEADER, ...before], eol));
    const original = fs.readFileSync(file, 'utf8');
    const expected = before.map((cells, i) => cells.map((c, col) => (col === EXEC_COL && rows[i].code ? EXEC_TYPE_CN[rows[i].code] : c)));
    const expectedChanges = before.filter((cells, i) => rows[i].code && cells[EXEC_COL] !== EXEC_TYPE_CN[rows[i].code]).length;

    assert.equal(patchCsv(file, codeById, false), expectedChanges);
    assert.equal(fs.readFileSync(file, 'utf8'), original, 'dry run must not write');

    assert.equal(patchCsv(file, codeById, true), expectedChanges);
    const written = fs.readFileSync(file, 'utf8');
    assert.deepEqual(splitRecords(written).map(parseCsvLine), [HEADER, ...expected]);

    assert.equal(patchCsv(file, codeById, true), 0);
    assert.equal(fs.readFileSync(file, 'utf8'), written, 'second write must be a no-op');
  })), FS_RUNS);
});

// invariant [TESTED]: `classify-cases --write` never changes a case ID. A row with fewer columns than
// the Execution Type column (a truncated / column-shifted row) has no cell to patch: it is left
// byte-identical and not counted as changed, while the complete rows of the same file are still patched.
test('patchCsv never rewrites the case ID of a short row', () => {
  withTempDir((dir) => {
    const short = ['AUTH-LGN-001', 'REQ', 'auth', '登录', '标题', '冒烟', 'P0'];
    const file = writeFile(dir, 'manual-test-cases-cn.csv', toCsv([HEADER, short]));
    const original = fs.readFileSync(file, 'utf8');
    assert.equal(patchCsv(file, new Map([['AUTH-LGN-001', 'AUTO']]), true), 0);
    const [, row] = splitRecords(fs.readFileSync(file, 'utf8')).map(parseCsvLine);
    assert.equal(row[ID_COL], 'AUTH-LGN-001');
    assert.equal(fs.readFileSync(file, 'utf8'), original);

    const complete = HEADER.map((_, col) => (col === ID_COL ? 'AUTH-LGN-002' : ''));
    fs.writeFileSync(file, toCsv([HEADER, short, complete]));
    assert.equal(patchCsv(file, new Map([['AUTH-LGN-001', 'AUTO'], ['AUTH-LGN-002', 'AUTO']]), true), 1);
    const [, shortAfter, completeAfter] = splitRecords(fs.readFileSync(file, 'utf8')).map(parseCsvLine);
    assert.deepEqual(shortAfter, short);
    assert.deepEqual(completeAfter, complete.map((cell, col) => (col === EXEC_COL ? EXEC_TYPE_CN.AUTO : cell)));
  });
});

// ── guardrails ───────────────────────────────────────────────────────────

const METHODS = ['get', 'post', 'put', 'delete', 'patch', 'head'];
const indent = fc.constantFrom('', '  ', '    ', '\t');
const apiLine = fc.oneof(
  fc.tuple(indent, fc.constantFrom('', 'await ', 'const r = await ', 'return ', 'void ('), fc.constantFrom(...METHODS))
    .map(([pad, lead, method]) => ({ text: `${pad}${lead}page.request.${method}(url);`, violation: true })),
  fc.tuple(indent, fc.constantFrom('// ', '* ', '//', '*'), fc.constantFrom(...METHODS))
    .map(([pad, lead, method]) => ({ text: `${pad}${lead}await page.request.${method}(url)`, violation: false })),
  fc.tuple(indent, fc.constantFrom(...METHODS))
    .map(([pad, method]) => ({ text: `${pad}await page.request.${method}(url); // api-lint-exempt: reason`, violation: false })),
  fc.tuple(indent, fc.constantFrom('this.', 'home.', 'my', 'ctx_'), fc.constantFrom(...METHODS))
    .map(([pad, owner, method]) => ({ text: `${pad}await ${owner}page.request.${method}(url);`, violation: false })),
  fc.constantFrom('const x = 1;', '', 'await page.request.fetch(url);', 'await page.requests.get(url);', 'await api.getJson(url);')
    .map((text) => ({ text, violation: false })),
);

// invariant [TESTED]: Check H flags a line iff it is live code calling page.request.<verb> on the bare
// `page` — comment lines, lines marked api-lint-exempt and POM property access (this.page / xPage) are
// never flagged — and every message carries the file and the 1-based line number of the offender.
test('findApiCallViolations flags exactly the live bare page.request.* lines', () => {
  fc.assert(fc.property(fc.array(apiLine, { maxLength: 12 }), (lines) => {
    const found = findApiCallViolations('demo/steps/x.steps.ts', lines.map((l) => l.text).join('\n'));
    const expected = lines.flatMap((l, i) => (l.violation ? [`demo/steps/x.steps.ts:${i + 1}:`] : []));
    assert.equal(found.length, expected.length);
    found.forEach((message, i) => assert.ok(message.startsWith(expected[i]), message));
  }), RUNS);
});

const waitLine = fc.oneof(
  fc.tuple(indent, fc.constantFrom('controlledWait', 'workaroundSleep'), fc.constantFrom('(', ' ('))
    .map(([pad, name, paren]) => ({ text: `${pad}await ${name}${paren}page, 300, 'debounce');`, calls: 1 })),
  fc.tuple(indent, fc.constantFrom('// ', '* '), fc.constantFrom('controlledWait', 'workaroundSleep'))
    .map(([pad, lead, name]) => ({ text: `${pad}${lead}await ${name}(page, 300, 'x')`, calls: 0 })),
  fc.constantFrom(
    "import { controlledWait, workaroundSleep } from '../../core/helpers/wait-utils';",
    'await utils.controlledWait(page, 1, "x");', 'await mycontrolledWait(page, 1, "x");', 'const controlledWaitMs = 5;', '',
  ).map((text) => ({ text, calls: 0 })),
);

// invariant [TESTED]: with at most one call per line, Check I's counter equals the number of live
// controlledWait / workaroundSleep call sites (comments, imports and look-alike names do not count).
test('countControlledWaits equals the number of call sites when each line holds one call', () => {
  fc.assert(fc.property(fc.array(waitLine, { maxLength: 12 }), (lines) => {
    assert.equal(countControlledWaits(lines.map((l) => l.text).join('\n')), lines.reduce((n, l) => n + l.calls, 0));
  }), RUNS);
});

// invariant [TESTED]: the ratchet counts call sites, not lines — a call added to a line that already
// holds one raises the count, for any number of calls on the line.
test('countControlledWaits counts every call site on a line', () => {
  assert.equal(countControlledWaits("await controlledWait(page, 300, 'a'); await controlledWait(page, 300, 'b');"), 2);
  fc.assert(fc.property(fc.array(fc.constantFrom('controlledWait', 'workaroundSleep'), { minLength: 1, maxLength: 5 }), (names) => {
    assert.equal(countControlledWaits(names.map((name) => `await ${name}(page, 300, 'x');`).join(' ')), names.length);
  }), RUNS);
});

// invariant [TESTED]: Check J only ever speaks about 后端单测 rows. Any other execution type yields no
// violation; a 后端单测 row is flagged for a feature tag iff its ID is tagged, and for its Notes iff
// they name no backend test — the two findings are independent.
test('findBackendUnitViolations: silent for other execution types; two independent findings for 后端单测', () => {
  const pointer = fc.constantFrom('', '后端单测', 'test_account_deletion.py', 'ledger_test.py', '由后端单测覆盖：test_x.py::test_y');
  const filler = fc.array(fc.constantFrom('对应验收：A27', '；', ' ', '页面看不到', 'see README'), { maxLength: 3 }).map((p) => p.join(''));
  fc.assert(fc.property(caseId, fc.oneof(fc.constantFrom(...EXEC_TYPES_CN, ''), cellText), filler, pointer, fc.boolean(),
    (id, exec, text, ptr, tagged) => {
      // a separator, as a person writes it: glued to a preceding ASCII word the file name would be a different word
      const row = { where: 'demo/cases/x.csv:2', caseId: id, exec, notes: `${text}；${ptr}` };
      const found = findBackendUnitViolations(row, new Set(tagged ? [id] : []));
      if (exec !== BACKEND_UNIT_CN) return assert.deepEqual(found, []);
      assert.equal(found.some((m) => m.includes('tagged in a .feature')), tagged);
      assert.equal(found.some((m) => m.includes('Notes do not name the backend test')), ptr === '');
      assert.equal(found.length, Number(tagged) + Number(ptr === ''));
      return undefined;
    }), RUNS);
});

// ── the repository's own case documents and feature files ────────────────
// Enumerated from disk (every CSV row, every scenario), so new cases are covered automatically.

const REAL_MODULES = path.join(AUTOTEST_ROOT, 'modules');
const TYPE_COL = 5;
const TAG_COL = 13;

function walkFiles(dir, accept, out = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walkFiles(full, accept, out);
    else if (accept(entry.name)) out.push(full);
  }
  return out;
}

/** Every scenario of every executable feature: [{ file, title, tags }] (tags = the lines right above it). */
function realScenarios() {
  const executable = (name) => name.endsWith('.feature') && !name.endsWith('.cn.feature') && !name.endsWith('.pending.feature');
  return walkFiles(REAL_MODULES, executable).flatMap((file) => {
    const lines = fs.readFileSync(file, 'utf8').split(/\r?\n/);
    return lines.flatMap((line, i) => {
      if (!/^\s*Scenario( Outline)?:/.test(line)) return [];
      const tags = [];
      for (let j = i - 1; j >= 0 && /^\s*@/.test(lines[j]); j--) tags.unshift(...lines[j].trim().split(/\s+/));
      return [{ file: path.relative(REAL_MODULES, file), title: line.trim(), tags }];
    });
  });
}
function realCaseRows() {
  return walkFiles(REAL_MODULES, (name) => name === 'manual-test-cases-cn.csv').flatMap((file) => {
    const [header, ...rows] = splitRecords(fs.readFileSync(file, 'utf8').replace(/^﻿/, '')).map(parseCsvLine);
    assert.deepEqual(header, HEADER, `${file}: header drifted from the 16-column layout`);
    return rows.map((cells) => ({ file: path.relative(REAL_MODULES, file), cells }));
  });
}
const isCaseTag = (tag) => /^@[A-Z]{2,5}-[A-Z0-9]+-\d{3,4}$/.test(tag);

// invariant [PROVED-EXHAUSTIVE]: the case document and the feature file say the same thing about every
// case (AGENTS.md "修改 Feature 必须同步 Case CSV") — each scenario's case ID is a documented row, each
// row marked 自动化测试 has exactly one scenario, and the row's `BDD 标签` column lists exactly that
// scenario's tags. Enumerates every row of every case CSV and every scenario under modules/.
test('real tree: every scenario is a documented case and its BDD 标签 column equals the scenario tags', () => {
  const scenarios = realScenarios();
  const rows = realCaseRows();
  assert.ok(scenarios.length > 0 && rows.length > 0);
  const byId = new Map();
  for (const scenario of scenarios) {
    const ids = scenario.tags.filter(isCaseTag);
    assert.equal(ids.length, 1, `${scenario.file}: ${scenario.title}`);
    assert.ok(!byId.has(ids[0]), `${ids[0]} tagged twice`);
    byId.set(ids[0], scenario);
  }
  const documented = new Set(rows.map((row) => `@${row.cells[ID_COL]}`));
  assert.equal(documented.size, rows.length, 'duplicate 用例编号');
  for (const id of byId.keys()) assert.ok(documented.has(id), `${id} is tagged in ${byId.get(id).file} but has no case row`);
  for (const { file, cells } of rows) {
    const scenario = byId.get(`@${cells[ID_COL]}`);
    assert.equal(cells[EXEC_COL] === EXEC_TYPE_CN.AUTO, scenario !== undefined, `${file}: ${cells[ID_COL]} execution type vs feature`);
    if (scenario) assert.deepEqual(cells[TAG_COL].trim().split(/\s+/).sort(), [...scenario.tags].sort(), `${file}: ${cells[ID_COL]}`);
  }
});

// bug 79f4024 (enumerated guard, not a quantified property — the fix is tagging plus browser code):
// @smoke gated every `verify` run on the placeholder home page that each downstream product replaces
// first. Law kept by the fix: no scenario of the placeholder module (modules/home) is tagged @smoke.
test('real tree: no @smoke scenario lives in the placeholder home module', () => {
  const scenarios = realScenarios();
  assert.ok(scenarios.some((s) => s.tags.includes('@smoke')), 'the smoke run must not be empty');
  for (const scenario of scenarios.filter((s) => s.file.split(path.sep)[0] === 'home')) {
    assert.ok(!scenario.tags.includes('@smoke'), `${scenario.file}: ${scenario.title}`);
  }
});

// invariant [PROVED-EXHAUSTIVE]: a row's 用例类型 and its execution tag are the same fact written twice
// (prd-to-bdd SKILL.md "Case Type values": 冒烟 = @smoke, 回归 = @regression / @slow, 负向 = @negative).
// Enumerates every row of every case CSV. (79f4024 moved AUTH-LGN-005 to @smoke but left its 用例类型
// at 回归; the row now says 冒烟.)
test('real tree: 用例类型 agrees with the execution tag of every case', () => {
  const TAGS_OF_TYPE = { 冒烟: ['@smoke'], 回归: ['@regression', '@slow'], 负向: ['@negative'] };
  for (const { cells } of realCaseRows()) {
    const executionTags = cells[TAG_COL].trim().split(/\s+/).filter((tag) => tag && !isCaseTag(tag));
    if (executionTags.length === 0) continue;
    const allowed = TAGS_OF_TYPE[cells[TYPE_COL]];
    assert.ok(allowed, `${cells[ID_COL]}: unknown 用例类型 ${cells[TYPE_COL]}`);
    assert.ok(executionTags.some((tag) => allowed.includes(tag)), `${cells[ID_COL]}: ${cells[TYPE_COL]} vs ${executionTags.join(' ')}`);
  }
});
