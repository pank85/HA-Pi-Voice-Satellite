import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { createConfiguredModels, resolveModel } from './models.mjs';
import { openConversation } from './runtime.mjs';

async function withChatServer(run) {
  const requests = [];
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    requests.push({ path: req.url, auth: req.headers.authorization, body: JSON.parse(Buffer.concat(chunks)) });
    res.writeHead(200, { 'content-type': 'text/event-stream' });
    const base = { id: 'test', object: 'chat.completion.chunk', created: 1, model: 'local-model' };
    res.write(`data: ${JSON.stringify({ ...base, choices: [{ index: 0, delta: { role: 'assistant', content: 'Local answer' }, finish_reason: null }] })}\n\n`);
    res.write(`data: ${JSON.stringify({ ...base, choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] })}\n\n`);
    res.end('data: [DONE]\n\n');
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  try {
    await run(`http://127.0.0.1:${server.address().port}/v1`, requests);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

test('OpenAI-compatible provider sends a durable turn to the configured endpoint', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'pi-provider-'));
  try {
    await withChatServer(async (baseUrl, requests) => {
      const env = {
        LLM_OPENAI_COMPATIBLE_URL: baseUrl,
        LLM_OPENAI_COMPATIBLE_API_KEY: 'test-key',
        LLM_MODEL: 'local-model',
      };
      const models = await createConfiguredModels(env);
      const selected = await resolveModel(models, env);
      assert.deepEqual(selected, { provider: 'openai-compatible', modelId: 'local-model' });
      const model = models.getModel(selected.provider, selected.modelId);
      const conversation = await openConversation({
        sessionDir: join(directory, 'sessions'), cwd: directory, agentDir: directory, models, model,
      });
      try {
        assert.equal(await conversation.complete('Hello'), 'Local answer');
        assert.equal(requests[0].path, '/v1/chat/completions');
        assert.equal(requests[0].auth, 'Bearer test-key');
        assert.equal(requests[0].body.model, 'local-model');
      } finally { await conversation.close(); }
    });
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});

test('OpenAI-compatible endpoint requires a safe URL and a model', async () => {
  for (const url of ['', 'file:///secret', 'https://user:pass@example.com/v1', 'https://example.com/v1?token=secret']) {
    await assert.rejects(
      () => createConfiguredModels({ LLM_OPENAI_COMPATIBLE_URL: url, LLM_MODEL: 'm' }),
      /LLM_OPENAI_COMPATIBLE_URL/,
    );
  }
  await assert.rejects(
    () => createConfiguredModels({ LLM_OPENAI_COMPATIBLE_URL: 'https://example.com/v1' }),
    /LLM_MODEL/,
  );
});
