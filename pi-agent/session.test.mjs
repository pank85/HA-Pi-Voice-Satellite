import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { ModelRuntime } from '@earendil-works/pi-coding-agent';
import { fauxAssistantMessage, fauxProvider, fauxText } from '@earendil-works/pi-ai/providers/faux';
import { openConversation } from './runtime.mjs';

async function fixture() {
  const directory = await mkdtemp(join(tmpdir(), 'pi-voice-sdk-'));
  const agentDir = join(directory, 'agent');
  await mkdir(agentDir);
  const faux = fauxProvider();
  const models = await ModelRuntime.create({ authPath: join(agentDir, 'auth.json'), modelsPath: join(agentDir, 'models.json'), allowModelNetwork: false });
  models.registerNativeProvider(faux.provider);
  return {
    directory,
    agentDir,
    faux,
    models,
    model: models.getModel(faux.provider.id, faux.getModel().id),
    sessionDir: join(directory, 'sessions'),
    cleanup: () => rm(directory, { recursive: true, force: true }),
  };
}

test('SDK conversation answers, replays request ids, and survives a restart', async () => {
  const { directory, agentDir, faux, models, model, sessionDir, cleanup } = await fixture();
  const options = { sessionDir, cwd: directory, agentDir, models, model };
  try {
    faux.setResponses([fauxAssistantMessage([fauxText('First reply')])]);
    let conversation = await openConversation(options);
    const id = conversation.id;
    assert.equal(await conversation.complete('Hello', 'turn-1'), 'First reply');
    await conversation.close();

    faux.setResponses([fauxAssistantMessage([fauxText('Second reply')])]);
    conversation = await openConversation(options);
    try {
      assert.equal(conversation.id, id);
      assert.equal(await conversation.complete('Hello', 'turn-1'), 'First reply');
      assert.equal(await conversation.complete('Again', 'turn-2'), 'Second reply');
      assert.equal(faux.state.callCount, 2);
    } finally {
      await conversation.close();
    }
  } finally {
    await cleanup();
  }
});

test('Home Assistant tool is active when its credentials are configured', async () => {
  const { directory, agentDir, models, model, sessionDir, cleanup } = await fixture();
  try {
    const conversation = await openConversation({
      sessionDir, cwd: directory, agentDir, models, model,
      env: { HASS_URL: 'http://ha.local:8123', HASS_TOKEN: 'secret' },
    });
    try {
      assert.ok(conversation.tools().includes('home_assistant'));
    } finally {
      await conversation.close();
    }
  } finally {
    await cleanup();
  }
});

test('per-turn instructions are appended to the Pi system prompt', async () => {
  const { directory, agentDir, faux, models, model, sessionDir, cleanup } = await fixture();
  try {
    let systemPrompt = '';
    faux.setResponses([
      (context) => {
        systemPrompt = context.messages.filter((message) => message.role === 'system').map((message) => message.content).join('\n');
        return fauxAssistantMessage([fauxText('ok')]);
      },
    ]);
    const conversation = await openConversation({ sessionDir, cwd: directory, agentDir, models, model, instructions: 'Base instructions.' });
    try {
      assert.equal(await conversation.complete('Hello', 'turn-1', 'Turn instructions.'), 'ok');
      assert.match(systemPrompt, /Base instructions\./);
      assert.match(systemPrompt, /Turn instructions\./);
    } finally {
      await conversation.close();
    }
  } finally {
    await cleanup();
  }
});
