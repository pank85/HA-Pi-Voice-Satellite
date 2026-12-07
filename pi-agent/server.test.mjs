import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createAgentServer, mergeRuntimeEnv } from './server.mjs';

test('private API validates and forwards a turn', async () => {
  const calls = [];
  const resets = [];
  const server = createAgentServer({
    complete: async (...args) => { calls.push(args); return 'reply'; },
    reset: async () => { resets.push('reset'); return 'session-2'; },
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    assert.equal((await fetch(`${base}/health`)).status, 200);
    const response = await fetch(`${base}/turn`, { method: 'POST', body: JSON.stringify({ text: 'Hello', requestId: 'one' }) });
    assert.deepEqual(await response.json(), { text: 'reply' });
    assert.deepEqual(calls, [['Hello', 'one', undefined]]);
    const resetResponse = await fetch(`${base}/reset`, { method: 'POST' });
    assert.equal(resetResponse.status, 200);
    assert.deepEqual(await resetResponse.json(), { id: 'session-2' });
    assert.deepEqual(resets, ['reset']);
    assert.equal((await fetch(`${base}/reset`)).status, 404);
    assert.equal((await fetch(`${base}/turn`, { method: 'POST', body: '{}' })).status, 400);
    assert.equal((await fetch(`${base}/turn`, { method: 'POST', body: '{' })).status, 400);
    assert.equal((await fetch(`${base}/turn`, { method: 'POST', body: 'x'.repeat(65537) })).status, 413);
    assert.equal((await fetch(`${base}/missing`)).status, 404);
  } finally {
    await new Promise((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  }
});

test('agent, LLM and Home Assistant settings come from the shared env file', () => {
  const merged = mergeRuntimeEnv({ PI_PORT: '8091' }, [
    '# shared config',
    'LLM_URL=https://example.test/v1',
    'LLM_MODEL="gpt-5"',
    'LLM_API_KEY=',
    'PI_SESSION_DIR=/data/sessions',
    'HASS_URL=http://ha.local:8123',
    'HASS_TOKEN=not-for-the-model',
    'HASS_ONLY=false',
  ].join('\n'));
  assert.equal(merged.LLM_URL, 'https://example.test/v1');
  assert.equal(merged.LLM_MODEL, 'gpt-5');
  assert.equal(merged.LLM_API_KEY, undefined);
  assert.equal(merged.PI_SESSION_DIR, '/data/sessions');
  assert.equal(merged.PI_PORT, '8091');
  assert.equal(merged.HASS_URL, 'http://ha.local:8123');
  assert.equal(merged.HASS_TOKEN, 'not-for-the-model');
  assert.equal(merged.HASS_ONLY, undefined);
});
