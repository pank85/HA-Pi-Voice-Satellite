import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createAgentServer, mergePiEnv } from './server.mjs';

test('private API validates and forwards a turn', async () => {
  const calls = [];
  const server = createAgentServer({ complete: async (...args) => { calls.push(args); return 'reply'; } });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    assert.equal((await fetch(`${base}/health`)).status, 200);
    const response = await fetch(`${base}/turn`, { method: 'POST', body: JSON.stringify({ text: 'Hello', requestId: 'one' }) });
    assert.deepEqual(await response.json(), { text: 'reply' });
    assert.deepEqual(calls, [['Hello', 'one', undefined]]);
    assert.equal((await fetch(`${base}/turn`, { method: 'POST', body: '{}' })).status, 400);
    assert.equal((await fetch(`${base}/turn`, { method: 'POST', body: '{' })).status, 400);
    assert.equal((await fetch(`${base}/turn`, { method: 'POST', body: 'x'.repeat(65537) })).status, 413);
    assert.equal((await fetch(`${base}/missing`)).status, 404);
  } finally {
    await new Promise((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  }
});

test('Pi runtime settings come from the shared env file', () => {
  const merged = mergePiEnv({ PI_PROVIDER: 'compose', PI_PORT: '8091' }, [
    '# shared config',
    'PI_PROVIDER=openai',
    'PI_MODEL="gpt-5"',
    'PI_BASE_URL=https://example.test/v1',
    'PI_API_KEY=',
    'HASS_TOKEN=not-for-pi',
  ].join('\n'));
  assert.equal(merged.PI_PROVIDER, 'openai');
  assert.equal(merged.PI_MODEL, 'gpt-5');
  assert.equal(merged.PI_BASE_URL, 'https://example.test/v1');
  assert.equal(merged.PI_PORT, '8091');
  assert.equal(merged.HASS_TOKEN, undefined);
});
