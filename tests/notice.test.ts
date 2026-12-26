import { expect, test } from 'bun:test';
import { join } from 'node:path';
import notices, { warnings } from '../omp';

const attention = JSON.stringify({ format: 1, program: 'mac-ci', state: 'attention',
  messages: [{ text: 'check failed', do: 'inspect log' }, { text: 'expired', do: 'refresh' }] });

test('only attention reports display messages', () => {
  expect(warnings(0, JSON.stringify({ format: 1, program: 'mac-ci', state: 'ok', messages: [] }))).toEqual([]);
  expect(warnings(1, attention)).toEqual(['check failed; inspect log', 'expired; refresh']);
});

test('settings, timeouts and broken output yield one warning', () => {
  for (const code of [78, -1, 1, 0]) {
    expect(warnings(code, '{')).toEqual(['mac-ci status did not answer']);
  }
});

test('two startup events with missing settings show one warning', async () => {
  const previous = process.env.PATH;
  process.env.PATH = `${join(import.meta.dir, '..')}:${previous}`;
  const lines: string[] = [];
  try {
    const { promise, resolve } = Promise.withResolvers<void>();
    const ctx = { ui: { notify(text: string) { lines.push(text); resolve(); } } };
    notices({
      registerFlag() {},
      getFlag: () => join(import.meta.dir, 'missing-settings.yml'),
      on(_name, start) {
        start({ reason: 'startup' }, ctx);
        start({ reason: 'startup' }, ctx);
      },
    });
    await promise;
    expect(lines).toEqual(['mac-ci status did not answer']);
  } finally {
    process.env.PATH = previous;
  }
});
