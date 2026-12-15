import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { getSystemMessageText } from '@earendil-works/pi-ai';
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
    await mkdir(join(agentDir, 'skills', 'project'), { recursive: true });
    await (await import('node:fs/promises')).writeFile(join(agentDir, 'skills', 'project', 'SKILL.md'), '---\nname: project\ndescription: Project knowledge\n---\nProject details');
    faux.setResponses([
      (context) => {
        systemPrompt = context.messages.filter((message) => message.role === 'system').map((message) => getSystemMessageText(message)).join('\n');
        return fauxAssistantMessage([fauxText('ok')]);
      },
    ]);
    const conversation = await openConversation({ sessionDir, cwd: directory, agentDir, models, model, instructions: 'Base instructions.' });
    try {
      assert.equal(await conversation.complete('Hello', 'turn-1', 'Turn instructions.'), 'ok');
      assert.match(systemPrompt, /Base instructions\./);
      assert.match(systemPrompt, /Turn instructions\./);
      assert.match(systemPrompt, /Project knowledge/);
      assert.match(systemPrompt, /Current local date and time:.*UTC[+-]\d{2}:\d{2}/);
      assert.match(systemPrompt, /read/);
    } finally {
      await conversation.close();
    }
  } finally {
    await cleanup();
  }
});

test('reset starts a fresh conversation and drops the request replay cache', async () => {
  const { directory, agentDir, faux, models, model, sessionDir, cleanup } = await fixture();
  try {
    faux.setResponses([
      fauxAssistantMessage([fauxText('First reply')]),
      fauxAssistantMessage([fauxText('Second reply')]),
      fauxAssistantMessage([fauxText('Third reply')]),
    ]);
    const conversation = await openConversation({ sessionDir, cwd: directory, agentDir, models, model });
    try {
      const firstId = conversation.id;
      assert.equal(await conversation.complete('Hello', 'turn-1'), 'First reply');
      assert.equal(faux.state.callCount, 1);

      const newId = await conversation.reset();
      assert.equal(conversation.id, newId);
      assert.notEqual(newId, firstId);
      assert.equal(faux.state.callCount, 1);

      // The old request id is no longer replayed from cache: the model runs again.
      assert.equal(await conversation.complete('Hello again', 'turn-1'), 'Second reply');
      assert.equal(faux.state.callCount, 2);
      assert.equal(await conversation.complete('Fresh', 'turn-2'), 'Third reply');
      assert.equal(faux.state.callCount, 3);
    } finally {
      await conversation.close();
    }
  } finally {
    await cleanup();
  }
});


test('built-in tools remain active alongside custom tools', async () => {
  const f = await fixture();
  try {
    const conversation = await openConversation({ ...f, cwd: f.directory, env: { HASS_URL: 'http://ha.local:8123', HASS_TOKEN: 'secret', SEARXNG_URL: 'http://search.local' } });
    try { for (const name of ['read', 'bash', 'edit', 'write', 'home_assistant', 'web_search']) assert.ok(conversation.tools().includes(name), name); }
    finally { await conversation.close(); }
  } finally { await f.cleanup(); }
});

test('idle expiry survives restart and does not expire replay requests', async () => {
  const f = await fixture();
  let now = 100000000;
  const options = { ...f, cwd: f.directory, env: { PI_SESSION_IDLE_SECONDS: '1800' }, now: () => now };
  try {
    f.faux.setResponses([fauxAssistantMessage([fauxText('one')]), fauxAssistantMessage([fauxText('two')]), fauxAssistantMessage([fauxText('three')])]);
    let c = await openConversation(options);
    const original = c.id;
    await c.complete('one', 'one');
    now += 1799000;
    await c.complete('two', 'two');
    assert.equal(c.id, original);
    await c.close();
    now += 1800000;
    c = await openConversation(options);
    assert.equal(await c.complete('two', 'two'), 'two');
    assert.equal(c.id, original);
    await c.complete('three', 'three');
    assert.notEqual(c.id, original);
    await c.close();
  } finally { await f.cleanup(); }
});


test('idle setting validates values and zero disables reset', async () => {
  const f = await fixture();
  try {
    await assert.rejects(openConversation({ ...f, cwd: f.directory, env: { PI_SESSION_IDLE_SECONDS: '-1' } }), /invalid PI_SESSION_IDLE_SECONDS/);
    let now = 100000;
    f.faux.setResponses([fauxAssistantMessage([fauxText('one')]), fauxAssistantMessage([fauxText('two')])]);
    const c = await openConversation({ ...f, cwd: f.directory, env: { PI_SESSION_IDLE_SECONDS: '0' }, now: () => now });
    try {
      const id = c.id;
      await c.complete('one');
      now += 999999999;
      await c.complete('two');
      assert.equal(c.id, id);
    } finally { await c.close(); }
  } finally { await f.cleanup(); }
});

test('empty idle setting falls back to the 1800 second default', async () => {
  const f = await fixture();
  let now = 100000000;
  try {
    f.faux.setResponses([fauxAssistantMessage([fauxText('one')]), fauxAssistantMessage([fauxText('two')]), fauxAssistantMessage([fauxText('three')])]);
    const options = { ...f, cwd: f.directory, env: { PI_SESSION_IDLE_SECONDS: '' }, now: () => now };
    const c = await openConversation(options);
    const original = c.id;
    await c.complete('one', 'one');
    now += 1799000;
    await c.complete('two', 'two');
    assert.equal(c.id, original);
    now += 1800000;
    await c.complete('three', 'three');
    assert.notEqual(c.id, original);
    await c.close();
  } finally { await f.cleanup(); }
});

test('current local time is refreshed on each turn', async () => {
  const f = await fixture();
  let now = Date.UTC(2026, 0, 1, 12);
  const prompts = [];
  try {
    f.faux.setResponses(Array.from({ length: 2 }, () => context => {
      prompts.push(context.messages.filter(m => m.role === 'system').map(getSystemMessageText).join('\n'));
      return fauxAssistantMessage([fauxText('ok')]);
    }));
    const c = await openConversation({ ...f, cwd: f.directory, env: { PI_SESSION_IDLE_SECONDS: '0' }, now: () => now });
    try {
      await c.complete('one');
      now += 60000;
      await c.complete('two');
      assert.notEqual([...prompts[0].matchAll(/Current local date and time: [^.]+/g)].at(-1)[0], [...prompts[1].matchAll(/Current local date and time: [^.]+/g)].at(-1)[0]);
    } finally { await c.close(); }
  } finally { await f.cleanup(); }
});
