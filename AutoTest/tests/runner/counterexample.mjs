// Strict expected failure for node:test (its `todo` exits 0 whether the body passes or crashes): the test
// passes only while `body` fails an assertion, directly or as the cause of a fast-check property failure.
// It fails once the counterexample stops reproducing and re-throws any other error (a crash) unchanged.
// The TypeScript suites import this same file; its types are declared in counterexample.d.mts.
import { test } from 'node:test';
import assert from 'node:assert/strict';

export function counterexample(name, reason, body) {
  test(`[counterexample] ${name}`, async () => {
    let failed = false;
    let failure;
    try {
      await body();
    } catch (error) {
      failed = true;
      failure = error;
    }
    if (!failed) assert.fail(`counterexample no longer reproduces — remove this marker (${reason})`);
    const assertion = failure instanceof assert.AssertionError
      || (failure instanceof Error && /^Property failed/.test(failure.message) && failure.cause instanceof assert.AssertionError);
    if (!assertion) throw failure;
  });
}
