// Property tests for the AutoTest runtime pieces that have no test directory of their own:
// core/helpers/wait-utils.ts, core/api/registry.ts, and the wiring between
// config/playwright.config.ts, core/runner/run-bdd.sh, package.json and the runner scripts.
// They live here because `npm run test:release-check` is the only suite that runs TypeScript tests.
// Each test names the fixed bug (`// bug <sha>: …`) or the invariant with its evidence level
// (`// invariant [PROVED-EXHAUSTIVE | PROVED-STATIC | TESTED | COUNTEREXAMPLE]: …`).
// PROVED-EXHAUSTIVE means the domain is read from the code and complete; a range chosen by hand is
// TESTED with the bound in the bracket. Counterexamples assert the invariant and are registered
// with counterexample(): a strict expected failure (see tests/runner/counterexample.mjs); their bracket may add
// `latent, <why>`. None is open in this file. Nothing here starts a browser or the app.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { execFileSync } from 'child_process';
import fc from 'fast-check';
import type { Page, Response } from '@playwright/test';
import { createCleanupRegistry } from '../../api/registry';
import { TIMEOUTS } from '../../helpers/constants';
import { controlledWait, gotoWithRetry, withResponse, workaroundSleep } from '../../helpers/wait-utils';

const RUNS = { seed: 20261205, numRuns: 150 };
const AUTOTEST = path.resolve(__dirname, '../../..');
const read = (rel: string) => fs.readFileSync(path.join(AUTOTEST, rel), 'utf-8');

// ── wait-utils ───────────────────────────────────────────────────────────

/** Run `fn` with setTimeout replaced by a recorder that fires on the next microtask (no real waiting). */
async function withInstantTimers<T>(fn: (delays: number[]) => Promise<T>): Promise<T> {
  const real = globalThis.setTimeout;
  const delays: number[] = [];
  const instant = (callback: () => void, ms?: number) => {
    delays.push(ms ?? 0);
    queueMicrotask(callback);
    return 0;
  };
  (globalThis as { setTimeout: unknown }).setTimeout = instant;
  try {
    return await fn(delays);
  } finally {
    globalThis.setTimeout = real;
  }
}

/** The error-message markers gotoWithRetry treats as transient, read from its source. */
const TRANSIENT_MARKERS = [...read('core/helpers/wait-utils.ts').matchAll(/message\.includes\('([A-Z_]+)'\)/g)].map(m => m[1]);

type Outcome = { kind: 'ok' } | { kind: 'transient' | 'fatal'; error: unknown };
function outcomeAlphabet(): Outcome[] {
  return [
    { kind: 'ok' },
    ...TRANSIENT_MARKERS.map(marker => ({ kind: 'transient' as const, error: new Error(`page.goto: net::${marker} at http://app/`) })),
    { kind: 'transient', error: `net::${TRANSIENT_MARKERS[0]} (thrown as a string)` },
    { kind: 'fatal', error: new Error('page.goto: net::ERR_NAME_NOT_RESOLVED at http://app/') },
    { kind: 'fatal', error: 'Timeout 30000ms exceeded (thrown as a string)' },
  ];
}
function* sequences<T>(alphabet: T[], length: number): Generator<T[]> {
  if (length === 0) {
    yield [];
    return;
  }
  for (const head of alphabet) for (const tail of sequences(alphabet, length - 1)) yield [head, ...tail];
}

// invariant [TESTED; exhaustive for maxAttempts 1..4 × every outcome sequence]: gotoWithRetry
// retries only transient transport errors, at most
// maxAttempts times, with a growing pause, and never hides the final error. For every sequence of
// per-attempt outcomes it navigates exactly up to the first non-transient outcome (or maxAttempts),
// resolves iff that last outcome succeeded, otherwise rejects with that attempt's own error object,
// and sleeps 1200 ms × attempt between attempts and never after the last one.
// Bounds: maxAttempts 1..4 × every sequence over {ok, each transient marker in the source (as Error
// and as a thrown string), non-transient error (Error / string)} — 8^1 + 8^2 + 8^3 + 8^4 = 4680 runs.
test('gotoWithRetry: attempts, pauses and final result for every outcome sequence', async () => {
  assert.ok(TRANSIENT_MARKERS.length >= 4, 'transient markers not found in wait-utils.ts');
  let explored = 0;
  for (let maxAttempts = 1; maxAttempts <= 4; maxAttempts++) {
    for (const outcomes of sequences(outcomeAlphabet(), maxAttempts)) {
      explored++;
      const calls: unknown[][] = [];
      let evaluations = 0;
      const page = {
        goto: async (...args: unknown[]) => {
          const outcome = outcomes[calls.length];
          calls.push(args);
          if (outcome.kind !== 'ok') throw outcome.error;
          return null;
        },
        evaluate: async () => { evaluations++; },
      } as unknown as Page;
      const options = { waitUntil: 'load' as const };
      const result = await withInstantTimers(async delays => {
        const settled = await gotoWithRetry(page, '/login', options, maxAttempts).then(() => ({ ok: true as const }), (error: unknown) => ({ ok: false as const, error }));
        return { settled, delays };
      });

      const firstFinal = outcomes.findIndex(o => o.kind !== 'transient');
      const attempts = firstFinal === -1 ? maxAttempts : firstFinal + 1;
      const last = outcomes[attempts - 1];
      const label = `maxAttempts=${maxAttempts} outcomes=${outcomes.map(o => o.kind).join(',')}`;
      assert.equal(calls.length, attempts, label);
      for (const args of calls) assert.deepEqual(args, ['/login', options], label);
      assert.deepEqual(result.delays, Array.from({ length: attempts - 1 }, (_, i) => 1200 * (i + 1)), label);
      assert.equal(evaluations, attempts - 1, label);
      if (last.kind === 'ok') assert.deepEqual(result.settled, { ok: true }, label);
      else assert.ok(!result.settled.ok && result.settled.error === last.error, `${label}: must reject with the last attempt's error`);
    }
  }
  assert.equal(explored, 8 + 8 ** 2 + 8 ** 3 + 8 ** 4);
});

// invariant [TESTED; exhaustive for ms 0..4000]: workaroundSleep never sleeps longer than its
// 2000 ms cap — for every
// whole number of milliseconds from 0 to 4000 it either sleeps exactly that long, once, or (above
// 2000) rejects without sleeping at all.
test('workaroundSleep: sleeps exactly ms up to 2000, rejects above, for every ms in 0..4000', async () => {
  const page = { evaluate: async () => undefined } as unknown as Page;
  for (let ms = 0; ms <= 4000; ms++) {
    const { rejected, delays } = await withInstantTimers(async recorded => {
      const failed = await workaroundSleep(page, ms, 'debounce').then(() => false, () => true);
      return { rejected: failed, delays: recorded };
    });
    assert.equal(rejected, ms > 2000, `ms=${ms}`);
    assert.deepEqual(delays, ms > 2000 ? [] : [ms], `ms=${ms}`);
  }
});

// invariant [TESTED]: every fixed delay is reviewable — controlledWait (and workaroundSleep through
// it) refuses a blank reason before touching the page or the clock, whatever whitespace the reason is
// made of; with a real reason it sleeps exactly once for exactly ms, even when the page is already
// closed (page.evaluate rejects).
test('controlledWait: blank reason is refused before any wait; otherwise one sleep of exactly ms', async () => {
  const blank = fc.array(fc.constantFrom(' ', '\t', '\n', '\r', ' ', '　', ' ', '﻿'), { maxLength: 6 }).map(chars => chars.join(''));
  const reason = fc.oneof(blank.map(text => ({ text, blank: true })), fc.string({ unit: 'grapheme', minLength: 1, maxLength: 12 }).map(text => ({ text, blank: text.trim() === '' })));
  await fc.assert(fc.asyncProperty(reason, fc.integer({ min: 0, max: 2000 }), fc.boolean(), fc.boolean(), async (why, ms, pageClosed, viaWorkaround) => {
    let evaluations = 0;
    const page = { evaluate: async () => { evaluations++; if (pageClosed) throw new Error('Target page, context or browser has been closed'); } } as unknown as Page;
    const { rejected, delays } = await withInstantTimers(async recorded => {
      const failed = await (viaWorkaround ? workaroundSleep : controlledWait)(page, ms, why.text).then(() => false, () => true);
      return { rejected: failed, delays: recorded };
    });
    assert.equal(rejected, why.blank);
    assert.deepEqual(delays, why.blank ? [] : [ms]);
    assert.equal(evaluations, why.blank ? 0 : 1);
  }), RUNS);
});

// invariant [TESTED]: withResponse cannot miss a fast response — the listener is armed exactly once,
// before the action starts, with the caller's matcher and timeout (api_response by default), and the
// helper resolves to the very Response the listener delivers, only after the action has finished.
test('withResponse: listener is armed before the action and its response is returned', async () => {
  const matcher: fc.Arbitrary<string | RegExp | ((r: Response) => boolean)> = fc.constantFrom<string | RegExp | ((r: Response) => boolean)>(
    '/api/v1/files', '/api/v1/chat', /\/api\/v1\/files\/\d+/, (r: Response) => r.status() === 204,
  );
  await fc.assert(fc.asyncProperty(matcher, fc.option(fc.integer({ min: 1, max: 120_000 }), { nil: undefined }), fc.boolean(), async (match, timeout, responseFirst) => {
    const events: string[] = [];
    const response = { marker: Symbol('response') } as unknown as Response;
    let deliver: (r: Response) => void = () => {};
    const armed: unknown[][] = [];
    const page = {
      waitForResponse: (...args: unknown[]) => {
        armed.push(args);
        events.push('armed');
        return new Promise<Response>(resolve => { deliver = resolve; });
      },
    } as unknown as Page;
    const action = async () => {
      events.push('action-start');
      if (responseFirst) deliver(response);
      await Promise.resolve();
      events.push('action-end');
      if (!responseFirst) deliver(response);
    };
    const result = await (timeout === undefined ? withResponse(action, match, page) : withResponse(action, match, page, timeout));
    assert.equal(result, response);
    assert.deepEqual(events, ['armed', 'action-start', 'action-end']);
    assert.deepEqual(armed, [[match, { timeout: timeout ?? TIMEOUTS.api_response }]]);
  }), RUNS);
});

// invariant [TESTED]: a failing action leaves nothing behind. withResponse awaits the action before
// it awaits the armed listener, so when the action throws (the click fails) nobody awaits the
// listener any more; it carries a rejection handler from the moment it is armed, so its later
// rejection — on its timeout or when the page closes — does not surface as an unhandled rejection
// away from the failing step.
// The listener here never settles and the test only observes whether a rejection handler was
// attached to it; the next test lets it reject for real.
test('withResponse: a failing action does not leave the armed listener without a rejection handler', async () => {
  const listener = new Promise<Response>(() => {});
  let rejectionHandlers = 0;
  const attach = listener.then.bind(listener);
  listener.then = ((...handlers: Parameters<typeof attach>) => {
    if (handlers[1]) rejectionHandlers++;
    return attach(...handlers);
  }) as typeof listener.then;
  const page = { waitForResponse: () => listener } as unknown as Page;
  await assert.rejects(withResponse(async () => { throw new Error('locator.click: Timeout 30000ms exceeded'); }, '/api/v1/files', page), /locator\.click/);
  assert.ok(rejectionHandlers > 0, 'the armed waitForResponse promise was left without a rejection handler');
});

// invariant [TESTED; both outcomes of the action]: handling the abandoned listener's rejection hides
// no real failure. When the action succeeds and the listener rejects (its timeout, the page closing),
// withResponse rejects with the listener's own error; when the action fails, the action's error is
// the one reported and the listener's later rejection goes nowhere (an unhandled rejection would be
// charged to this test by node:test).
test('withResponse: the listener rejection reaches the caller iff the action succeeded', async () => {
  const listenerTimeout = new Error('page.waitForResponse: Timeout 10000ms exceeded');
  const clickFailed = new Error('locator.click: Timeout 30000ms exceeded');
  for (const actionFails of [false, true]) {
    let rejectListener: (error: Error) => void = () => {};
    const page = { waitForResponse: () => new Promise<Response>((_, reject) => { rejectListener = reject; }) } as unknown as Page;
    const settled = withResponse(async () => { if (actionFails) throw clickFailed; }, '/api/v1/files', page)
      .then(() => null, (error: unknown) => error);
    await Promise.resolve();
    rejectListener(listenerTimeout);
    assert.equal(await settled, actionFails ? clickFailed : listenerTimeout);
    // Give an unhandled rejection the chance to be reported while this test is still running.
    await new Promise(resolve => setImmediate(resolve));
  }
});

// ── cleanup registry ─────────────────────────────────────────────────────

// invariant [TESTED]: nothing registered for cleanup is lost or cleaned twice. Against a plain model,
// for any interleaving of register / peek / flushAll: a flush returns every id registered since the
// previous flush exactly once per type (trimmed, blank and null ids ignored, first-registration
// order), leaves the registry empty, never reports an empty type, and peek hands out a copy.
test('cleanup registry: flushAll returns each registered id once and empties the registry', () => {
  const type = fc.constantFrom('conversation', 'document', 'file', 'agent-config');
  const id: fc.Arbitrary<string | number | null | undefined> = fc.constantFrom<string | number | null | undefined>(
    'a1', ' a1 ', 'b2', '', '   ', '0', 0, 1, 2, null, undefined,
  );
  const op = fc.oneof(
    { weight: 6, arbitrary: fc.record({ op: fc.constant('register' as const), type, id }) },
    { weight: 2, arbitrary: fc.record({ op: fc.constant('peek' as const), type }) },
    { weight: 1, arbitrary: fc.record({ op: fc.constant('flush' as const) }) },
  );
  fc.assert(fc.property(fc.array(op, { maxLength: 30 }), ops => {
    const registry = createCleanupRegistry();
    const model = new Map<string, string[]>();
    for (const step of [...ops, { op: 'flush' as const }, { op: 'flush' as const }]) {
      if (step.op === 'register') {
        registry.register(step.type, step.id);
        const value = step.id === null || step.id === undefined ? '' : String(step.id).trim();
        if (value && !(model.get(step.type) ?? []).includes(value)) model.set(step.type, [...(model.get(step.type) ?? []), value]);
      } else if (step.op === 'peek') {
        const seen = registry.peek(step.type);
        assert.deepEqual(seen, model.get(step.type) ?? []);
        seen.push('mutated-by-caller');
        assert.deepEqual(registry.peek(step.type), model.get(step.type) ?? []);
      } else {
        assert.deepEqual(registry.flushAll(), Object.fromEntries(model));
        model.clear();
      }
    }
    assert.deepEqual(registry.flushAll(), {});
  }), RUNS);
});

// ── Playwright config ↔ runner scripts ───────────────────────────────────

interface BddProjectConfig { features: string; steps: string[] }
interface LoadedConfig {
  outputDir: string;
  reporter: [string, { outputFolder?: string; outputFile?: string }?][];
  projects: { name: string }[];
}
/** Load the real config/playwright.config.ts (it only needs the three E2E_* variables to be present). */
function loadPlaywrightConfig(): { config: LoadedConfig; bdd: BddProjectConfig[] } {
  process.env.E2E_BASE_URL ??= 'http://localhost:5173';
  process.env.E2E_USERNAME ??= 'e2e-fixture-user-a';
  process.env.E2E_PASSWORD ??= 'not-used';
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const config = (require(path.join(AUTOTEST, 'config/playwright.config.ts')) as { default: LoadedConfig }).default;
  const bdd = Object.values(JSON.parse(process.env.PLAYWRIGHT_BDD_CONFIGS ?? '{}') as Record<string, BddProjectConfig>);
  return { config, bdd };
}
const CONFIG_DIR = '/autotest/config';
const fromConfigDir = (rel: string) => path.posix.resolve(CONFIG_DIR, rel);
const within = (child: string, parent: string) => child === parent || child.startsWith(`${parent}/`);

// bug 3c7cf72 (enumerated guard on the real config, not a quantified property — the quantified
// half, over generated reports, is in tests/runner/runner-scripts.property.test.mjs):
// Playwright's outputDir was report/test-results — the directory it wipes at the start
// of every run and the one gen-failed-cases-csv.mjs keeps its history in, so every run deleted the
// failed-case CSVs of all earlier runs. Law: the directory the real generator writes to (observed by
// running it) is neither Playwright's outputDir nor inside it, nor does it contain it.
test('failed-case CSV history lives outside the directory Playwright wipes', () => {
  const { config } = loadPlaywrightConfig();
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'autotest-runtime-prop-'));
  try {
    fs.mkdirSync(path.join(root, 'core/runner'), { recursive: true });
    fs.copyFileSync(path.join(AUTOTEST, 'core/runner/gen-failed-cases-csv.mjs'), path.join(root, 'core/runner/gen-failed-cases-csv.mjs'));
    fs.mkdirSync(path.join(root, 'report/test-reports-probe/playwright'), { recursive: true });
    const failing = { suites: [{ specs: [{ title: 'probe', ok: false, tags: [], tests: [{ status: 'unexpected', results: [{ status: 'failed', steps: [], errors: [{ message: 'boom' }] }] }] }] }] };
    fs.writeFileSync(path.join(root, 'report/test-reports-probe/playwright/results.json'), JSON.stringify(failing));
    execFileSync(process.execPath, [path.join(root, 'core/runner/gen-failed-cases-csv.mjs'), 'probe'], { encoding: 'utf8' });
    const written = fs.readdirSync(root, { recursive: true, encoding: 'utf8' }).filter(rel => /failed-cases-probe-.*\.csv$/.test(rel));
    assert.equal(written.length, 1, 'the generator must write exactly one CSV for a failing run');
    const csvDir = path.posix.resolve('/autotest', path.dirname(written[0]).split(path.sep).join('/'));
    const wiped = fromConfigDir(config.outputDir);
    assert.ok(!within(csvDir, wiped) && !within(wiped, csvDir), `failed-case CSVs go to ${csvDir}, Playwright wipes ${wiped}`);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

// invariant [PROVED-STATIC]: results.json survives the HTML report. Playwright's HTML reporter deletes
// its output folder when a run ends (playwright/lib/reporters/html.js, `removeFolders` in onEnd) and
// reporters finish in list order (multiplexer.js), so a reporter that writes a file inside that
// folder must be listed after `html` — otherwise gen-failed-cases-csv finds no results.json and
// silently writes nothing. Asserts the mechanism (the order) on the real config, and that the JSON
// report is where the CSV generator reads it.
test('reporters that write into the HTML report folder are listed after the html reporter', () => {
  const { config } = loadPlaywrightConfig();
  const htmlIndex = config.reporter.findIndex(([name]) => name === 'html');
  const jsonIndex = config.reporter.findIndex(([name]) => name === 'json');
  assert.ok(htmlIndex >= 0 && jsonIndex >= 0, 'html and json reporters are both configured');
  const htmlFolder = fromConfigDir(config.reporter[htmlIndex][1]?.outputFolder ?? '');
  config.reporter.forEach(([name, options], index) => {
    if (options?.outputFile && within(fromConfigDir(options.outputFile), htmlFolder)) {
      assert.ok(index > htmlIndex, `${name} writes ${options.outputFile} inside the html folder but runs before html deletes it`);
    }
  });
  const env = process.env.E2E_ENV ?? 'custom';
  assert.equal(fromConfigDir(config.reporter[jsonIndex][1]?.outputFile ?? ''), `/autotest/report/test-reports-${env}/playwright/results.json`);
  assert.ok(read('core/runner/gen-failed-cases-csv.mjs').includes('`report/test-reports-${env}/playwright/results.json`'));
});

// invariant [PROVED-EXHAUSTIVE]: a module is wired in every place that names it. Enumerates every
// directory under modules/ (except common), every Playwright project, every `case` arm of
// run-bdd.sh and every test:*:local npm script: each module has a same-named project whose feature
// and step globs point at it (plus the common steps), an arm that selects that project, and an npm
// script that calls the arm; nothing names a module that does not exist.
test('modules ↔ Playwright projects ↔ run-bdd.sh ↔ npm scripts agree', () => {
  const { config, bdd } = loadPlaywrightConfig();
  const modules = fs.readdirSync(path.join(AUTOTEST, 'modules'), { withFileTypes: true }).filter(e => e.isDirectory() && e.name !== 'common').map(e => e.name).sort();
  assert.ok(modules.length > 0);
  assert.deepEqual(config.projects.map(p => p.name).sort(), ['bdd', ...modules].sort());

  const arms = new Map([...read('core/runner/run-bdd.sh').matchAll(/^\s*([a-z][\w-]*)\)\s+PROJECT="([\w-]+)"/gm)].map(m => [m[1], m[2]] as [string, string]));
  assert.deepEqual([...arms.keys()].sort(), ['all', 'smoke', ...modules].sort());
  for (const name of modules) assert.equal(arms.get(name), name);
  for (const project of arms.values()) assert.ok(config.projects.some(p => p.name === project), `run-bdd.sh selects unknown project ${project}`);

  const scripts = (JSON.parse(read('package.json')) as { scripts: Record<string, string> }).scripts;
  const runScripts = Object.entries(scripts).filter(([name]) => /^test:.+:local$/.test(name));
  assert.deepEqual(runScripts.map(([name]) => name.split(':')[1]).sort(), [...arms.keys()].sort());
  for (const [name, command] of runScripts) assert.match(command, new RegExp(`run-bdd\\.sh ${name.split(':')[1]} local$`));

  assert.equal(bdd.length, config.projects.length);
  for (const name of modules) {
    const project = bdd.find(b => b.features.startsWith(`../modules/${name}/`));
    assert.ok(project, `no project runs the features of modules/${name}`);
    assert.deepEqual(project.steps, [`../modules/${name}/**/steps/**/*.ts`, '../modules/common/steps/**/*.ts']);
  }
});

// ── which feature files run vs which count as automated ──────────────────

interface CaseIndexLib { collectAutomatedIds(modulesDir: string): Set<string> }
interface BddPaths { resolveFiles(cwd: string, patterns: string[], extension: string): Promise<{ files: string[] }> }
// eslint-disable-next-line @typescript-eslint/no-require-imports
const caseIndex = require(path.join(AUTOTEST, 'core/runner/lib/case-index.mjs')) as CaseIndexLib;
// playwright-bdd's own glob resolver (what bddgen uses to pick feature files).
// eslint-disable-next-line @typescript-eslint/no-require-imports
const bddPaths = require(path.join(AUTOTEST, 'node_modules/playwright-bdd/dist/utils/paths.js')) as BddPaths;

const dirSegment = fc.stringMatching(/^[a-z]{1,5}$/);
const plainWord = fc.stringMatching(/^[a-z][a-z0-9-]{0,7}$/);
const featureFile = (base: fc.Arbitrary<string>) => fc.record({ dirs: fc.array(dirSegment, { minLength: 1, maxLength: 3 }), base });

/** Write the files (one uniquely tagged scenario each); return what Playwright runs and what coverage counts. */
async function runVersusCounted(files: { dirs: string[]; base: string }[]): Promise<{ run: string[]; counted: string[] }> {
  const { bdd } = loadPlaywrightConfig();
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'autotest-glob-prop-')));
  try {
    const idOf = new Map<string, string>();
    files.forEach((file, i) => {
      const rel = path.posix.join(...file.dirs, `${file.base}.feature`);
      if (idOf.has(rel)) return;
      const id = `GL-OB-${String(i + 1).padStart(3, '0')}`;
      idOf.set(rel, id);
      fs.mkdirSync(path.dirname(path.join(root, 'modules', rel)), { recursive: true });
      fs.writeFileSync(path.join(root, 'modules', rel), `Feature: generated\n\n  @${id} @regression\n  Scenario: ${id}\n    Given x\n`);
    });
    fs.mkdirSync(path.join(root, 'config'));
    const resolved = await bddPaths.resolveFiles(path.join(root, 'config'), [bdd[0].features], 'feature');
    const run = resolved.files.map(file => path.relative(path.join(root, 'modules'), file).split(path.sep).join('/')).sort();
    const countedIds = caseIndex.collectAutomatedIds(path.join(root, 'modules'));
    const counted = [...idOf].filter(([, id]) => countedIds.has(id)).map(([rel]) => rel).sort();
    return { run, counted };
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
}

// invariant [TESTED]: coverage counts a feature file as automated iff Playwright runs it — for file
// names that do not end in "cn" or "pending" before `.feature`, plus the two documented exclusions
// (*.cn.feature, *.pending.feature), at any directory depth. Uses the real feature glob from
// playwright.config.ts with playwright-bdd's resolver against case-index's collectAutomatedIds.
test('feature glob and coverage agree on which feature files are executable (ordinary names)', async () => {
  const base = fc.oneof(
    plainWord.filter(word => !/(cn|pending)$/.test(word)),
    plainWord.map(word => `${word}.pending`), plainWord.map(word => `${word}.cn`), plainWord.map(word => `.${word}x`),
  );
  await fc.assert(fc.asyncProperty(fc.array(featureFile(base), { minLength: 1, maxLength: 6 }), async files => {
    const { run, counted } = await runVersusCounted(files);
    assert.deepEqual(counted, run);
  }), { ...RUNS, numRuns: 30 });
});

// invariant [TESTED]: the same agreement for every file name. The glob `!(*cn|*pending).feature`
// excludes any base name that merely ends in "cn" or "pending" (spending.feature, pending.feature,
// vcn.feature), not only the `.cn.feature` / `.pending.feature` suffixes; coverage repeats the glob's
// rule (case-index.mjs), so a file bddgen never generates a test for is not counted as automated.
test('feature glob and coverage agree on which feature files are executable (any name)', async () => {
  const base = fc.oneof(plainWord, plainWord.map(word => `${word}pending`), plainWord.map(word => `${word}cn`), fc.constantFrom('pending', 'cn', 'spending'));
  await fc.assert(fc.asyncProperty(fc.array(featureFile(base), { minLength: 1, maxLength: 6 }), async files => {
    const { run, counted } = await runVersusCounted(files);
    assert.deepEqual(counted, run);
  }), { ...RUNS, numRuns: 30 });
});
