import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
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

test('custom OpenAI-compatible provider sends a durable turn to the configured endpoint', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'pi-provider-'));
  const prior = process.env.PI_API_KEY;
  process.env.PI_API_KEY = 'test-key';
  try {
    const cliDir = join(directory, 'cli');
    await mkdir(cliDir);
    await writeFile(join(cliDir, 'models.json'), JSON.stringify({ providers: { bad: { baseUrl: 'http://127.0.0.1:1/v1', api: 'openai-completions', models: [{ id: 'bad' }] } } }));
    await writeFile(join(cliDir, 'settings.json'), JSON.stringify({ defaultProvider: 'bad', defaultModel: 'bad' }));
    await withChatServer(async (baseUrl, requests) => {
      const env = {
        PI_CODING_AGENT_DIR: cliDir,
        PI_PROVIDER: 'openai-compatible', PI_MODEL: 'local-model', PI_BASE_URL: baseUrl, PI_API_KEY: 'test-key',
      };
      const models = await createConfiguredModels(env);
      const model = models.getModel(env.PI_PROVIDER, env.PI_MODEL);
      const conversation = await openConversation({ sessionDir: join(directory, 'sessions'), cwd: directory, agentDir: cliDir, models, model });
      try {
        assert.equal(await conversation.complete('Hello'), 'Local answer');
        assert.equal(requests[0].path, '/v1/chat/completions');
        assert.equal(requests[0].auth, 'Bearer test-key');
        assert.equal(requests[0].body.model, 'local-model');
      } finally { await conversation.close(); }
    });
  } finally {
    if (prior === undefined) delete process.env.PI_API_KEY; else process.env.PI_API_KEY = prior;
    await rm(directory, { recursive: true, force: true });
  }
});

test('custom endpoint requires a safe URL', async () => {
  for (const url of ['', 'file:///secret', 'https://user:pass@example.com/v1', 'https://example.com/v1?token=secret']) {
    await assert.rejects(
      () => createConfiguredModels({ PI_CODING_AGENT_DIR: '/nonexistent', PI_PROVIDER: 'openai-compatible', PI_MODEL: 'm', PI_BASE_URL: url }),
      /PI_BASE_URL/,
    );
  }
});

test('Pi CLI configuration supplies providers and the default model', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'pi-cli-config-'));
  try {
    await withChatServer(async (baseUrl, requests) => {
      await writeFile(join(directory, 'models.json'), JSON.stringify({
        providers: {
          local: { baseUrl, api: 'openai-completions', apiKey: 'cli-key', models: [{ id: 'cli-model' }] },
        },
      }));
      await writeFile(join(directory, 'settings.json'), JSON.stringify({ defaultProvider: 'local', defaultModel: 'cli-model' }));
      const env = { PI_CODING_AGENT_DIR: directory };
      const models = await createConfiguredModels(env);
      const selected = await resolveModel(models, env);
      assert.deepEqual(selected, { provider: 'local', modelId: 'cli-model' });
      const model = models.getModel(selected.provider, selected.modelId);
      const conversation = await openConversation({ sessionDir: join(directory, 'sessions'), cwd: directory, agentDir: directory, models, model });
      try {
        assert.equal(await conversation.complete('Hello'), 'Local answer');
        assert.equal(requests[0].auth, 'Bearer cli-key');
        assert.equal(requests[0].body.model, 'cli-model');
      } finally { await conversation.close(); }
    });
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});
