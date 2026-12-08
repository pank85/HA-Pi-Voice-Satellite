import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createHomeAssistant, runHomeAssistant } from './home-assistant.mjs';

async function withServer(handler, run) {
  const requests = [];
  const server = createServer((req, res) => {
    const chunks = [];
    req.on('data', (chunk) => chunks.push(chunk));
    req.on('end', () => {
      const entry = {
        method: req.method,
        url: req.url,
        auth: req.headers.authorization,
        body: Buffer.concat(chunks).toString('utf8'),
      };
      requests.push(entry);
      handler(req, res, entry);
    });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  try {
    await run(`http://127.0.0.1:${port}`, requests);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

async function withTempDir(run) {
  const directory = mkdtempSync(join(tmpdir(), 'ha-cache-'));
  try {
    return await run(directory);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

const STATES = [
  { entity_id: 'light.kitchen', state: 'on', attributes: { friendly_name: 'Kitchen' } },
  { entity_id: 'switch.pump', state: 'off', attributes: {} },
  { entity_id: 'sensor.temperature', state: '21.5', attributes: { unit_of_measurement: '°C' } },
];

const CACHED = {
  updated_at: 1700000000,
  entities: [
    { entity_id: 'light.kitchen', friendly_name: 'Kitchen', domain: 'light', aliases: ['counter light'] },
    { entity_id: 'switch.pump', friendly_name: 'Pump', domain: 'switch', aliases: [] },
  ],
};

function respondStates(res) {
  res.writeHead(200, { 'content-type': 'application/json' });
  res.end(JSON.stringify(STATES));
}

// Minimal WebSocket stand-in for the Home Assistant entity registry handshake.
class FakeWebSocket {
  static instances = [];

  static registry = { 'light.kitchen': ['new alias'], 'switch.pump': [] };

  constructor(url) {
    this.url = url;
    this.sent = [];
    this.listeners = new Map();
    this.greeted = false;
    this.closed = false;
    FakeWebSocket.instances.push(this);
  }

  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) ?? [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
    if (type === 'message' && !this.greeted) {
      this.greeted = true;
      queueMicrotask(() => this.emit('message', { data: JSON.stringify({ type: 'auth_required' }) }));
    }
  }

  emit(type, event) {
    for (const listener of this.listeners.get(type) ?? []) listener(event);
  }

  send(raw) {
    const message = JSON.parse(raw);
    this.sent.push(message);
    queueMicrotask(() => {
      if (message.type === 'auth') {
        this.emit('message', { data: JSON.stringify({ type: 'auth_ok' }) });
      } else if (message.type === 'config/entity_registry/list') {
        this.emit('message', {
          data: JSON.stringify({
            id: message.id,
            type: 'result',
            success: true,
            result: Object.keys(FakeWebSocket.registry).map((entity_id) => ({ entity_id })),
          }),
        });
      } else if (message.type === 'config/entity_registry/get') {
        this.emit('message', {
          data: JSON.stringify({
            id: message.id,
            type: 'result',
            success: true,
            result: {
              entity_id: message.entity_id,
              aliases: FakeWebSocket.registry[message.entity_id] ?? [],
            },
          }),
        });
      }
    });
  }

  close() {
    this.closed = true;
  }
}

// A socket that cannot reach the registry, used to check the cached-alias fallback.
class OfflineWebSocket {
  constructor() {
    this.listeners = new Map();
  }

  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) ?? [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
    if (type === 'message') {
      queueMicrotask(() => {
        for (const errorListener of this.listeners.get('error') ?? []) errorListener({});
      });
    }
  }

  send() {}

  close() {}
}

test('requires both a valid URL and a token', () => {
  assert.equal(createHomeAssistant({}), null);
  assert.equal(createHomeAssistant({ HASS_URL: 'http://ha.local:8123' }), null);
  assert.equal(createHomeAssistant({ HASS_TOKEN: 'secret' }), null);
  assert.equal(createHomeAssistant({ HASS_URL: 'file:///tmp/ha', HASS_TOKEN: 'secret' }), null);
});

test('lists entities for one domain with an authenticated request', async () => {
  await withTempDir(async (directory) => {
    await withServer((req, res) => respondStates(res), async (url, requests) => {
      const client = createHomeAssistant({
        HASS_URL: `${url}/`,
        HASS_TOKEN: 'secret',
        HA_ENTITIES_CACHE: join(directory, 'ha_entities.json'),
      });
      const text = await runHomeAssistant(client, { action: 'list_entities', domain: 'light' });
      assert.match(text, /light\.kitchen \(Kitchen\)/);
      assert.doesNotMatch(text, /switch\.pump/);
      assert.equal(requests.length, 1);
      assert.equal(requests[0].url, '/api/states');
      assert.equal(requests[0].auth, 'Bearer secret');
    });
  });
});

test('serves list_entities from the cache without calling Home Assistant', async () => {
  await withTempDir(async (directory) => {
    const cachePath = join(directory, 'ha_entities.json');
    writeFileSync(cachePath, JSON.stringify(CACHED));
    await withServer((req, res) => {
      res.writeHead(500);
      res.end();
    }, async (url, requests) => {
      const client = createHomeAssistant({ HASS_URL: url, HASS_TOKEN: 'secret', HA_ENTITIES_CACHE: cachePath });
      const text = await runHomeAssistant(client, { action: 'list_entities', domain: 'light' });
      assert.match(text, /light\.kitchen \(Kitchen\)/);
      assert.doesNotMatch(text, /switch\.pump/);
      assert.equal(requests.length, 0);
    });
  });
});

test('search matches entity ids, names and aliases case-insensitively', async () => {
  await withTempDir(async (directory) => {
    const cachePath = join(directory, 'ha_entities.json');
    writeFileSync(cachePath, JSON.stringify(CACHED));
    await withServer((req, res) => {
      res.writeHead(500);
      res.end();
    }, async (url, requests) => {
      const client = createHomeAssistant({ HASS_URL: url, HASS_TOKEN: 'secret', HA_ENTITIES_CACHE: cachePath });
      const byAlias = await runHomeAssistant(client, { action: 'search_entities', query: 'COUNTER' });
      assert.match(byAlias, /light\.kitchen/);
      assert.doesNotMatch(byAlias, /switch\.pump/);
      const byName = await runHomeAssistant(client, { action: 'search_entities', query: 'pump' });
      assert.match(byName, /switch\.pump/);
      const byEntityId = await runHomeAssistant(client, { action: 'search_entities', query: 'light.kit' });
      assert.match(byEntityId, /light\.kitchen/);
      assert.equal(await runHomeAssistant(client, { action: 'search_entities', query: 'missing' }), 'No matching entities');
      assert.equal(requests.length, 0);
    });
  });
});

test('refresh fetches states and atomically rewrites the cache', async () => {
  await withTempDir(async (directory) => {
    const cachePath = join(directory, 'ha_entities.json');
    writeFileSync(cachePath, JSON.stringify({
      updated_at: 1,
      entities: [{ entity_id: 'light.kitchen', friendly_name: 'Old name', domain: 'light', aliases: ['counter light'] }],
    }));
    await withServer((req, res) => respondStates(res), async (url, requests) => {
      const client = createHomeAssistant(
        { HASS_URL: url, HASS_TOKEN: 'secret', HA_ENTITIES_CACHE: cachePath },
        { webSocket: OfflineWebSocket },
      );
      const text = await runHomeAssistant(client, { action: 'list_entities', refresh: true });
      assert.match(text, /light\.kitchen \(Kitchen\)/);
      assert.equal(requests.length, 1);
      assert.equal(requests[0].url, '/api/states');
      const cache = JSON.parse(readFileSync(cachePath, 'utf8'));
      assert.equal(typeof cache.updated_at, 'number');
      assert.deepEqual(cache.entities.map((entity) => entity.entity_id).sort(),
        ['light.kitchen', 'sensor.temperature', 'switch.pump']);
      const kitchen = cache.entities.find((entity) => entity.entity_id === 'light.kitchen');
      assert.deepEqual(kitchen, {
        entity_id: 'light.kitchen',
        friendly_name: 'Kitchen',
        domain: 'light',
        aliases: ['counter light'],
      });
      assert.equal(statSync(cachePath).mode & 0o777, 0o600);
      assert.deepEqual(readdirSync(directory), ['ha_entities.json']);
      // A search after the refresh reads the fresh cache without another request.
      const searched = await runHomeAssistant(client, { action: 'search_entities', query: 'kitchen' });
      assert.match(searched, /light\.kitchen/);
      assert.equal(requests.length, 1);
    });
  });
});

test('refresh replaces cached aliases with the entity registry', async () => {
  await withTempDir(async (directory) => {
    const cachePath = join(directory, 'ha_entities.json');
    writeFileSync(cachePath, JSON.stringify({
      updated_at: 1,
      entities: [{ entity_id: 'light.kitchen', friendly_name: 'Kitchen', domain: 'light', aliases: ['old alias'] }],
    }));
    FakeWebSocket.instances.length = 0;
    await withServer((req, res) => respondStates(res), async (url) => {
      const client = createHomeAssistant(
        { HASS_URL: url, HASS_TOKEN: 'secret', HA_ENTITIES_CACHE: cachePath },
        { webSocket: FakeWebSocket },
      );
      await runHomeAssistant(client, { action: 'list_entities', refresh: true });
      const socket = FakeWebSocket.instances[0];
      assert.equal(socket.url, `${url.replace(/^http/, 'ws')}/api/websocket`);
      assert.deepEqual(socket.sent[0], { type: 'auth', access_token: 'secret' });
      assert.deepEqual(socket.sent[1], { id: 1, type: 'config/entity_registry/list' });
      assert.deepEqual(socket.sent.slice(2).map((message) => message.entity_id).sort(),
        ['light.kitchen', 'switch.pump']);
      const cache = JSON.parse(readFileSync(cachePath, 'utf8'));
      assert.deepEqual(cache.entities.find((entity) => entity.entity_id === 'light.kitchen').aliases,
        ['new alias']);
      assert.deepEqual(cache.entities.find((entity) => entity.entity_id === 'switch.pump').aliases, []);
      const found = await runHomeAssistant(client, { action: 'search_entities', query: 'new alias' });
      assert.match(found, /light\.kitchen/);
      assert.equal(socket.closed, true);
    });
  });
});

test('falls back to Home Assistant when the cache is unreadable or empty', async () => {
  await withTempDir(async (directory) => {
    const cachePath = join(directory, 'ha_entities.json');
    writeFileSync(cachePath, '{not json');
    await withServer((req, res) => respondStates(res), async (url, requests) => {
      const client = createHomeAssistant({ HASS_URL: url, HASS_TOKEN: 'secret', HA_ENTITIES_CACHE: cachePath });
      const text = await runHomeAssistant(client, { action: 'list_entities' });
      assert.match(text, /light\.kitchen/);
      assert.equal(requests.length, 1);
      assert.equal(JSON.parse(readFileSync(cachePath, 'utf8')).entities.length, 3);

      writeFileSync(cachePath, JSON.stringify({ updated_at: 2, entities: [] }));
      await runHomeAssistant(client, { action: 'list_entities' });
      assert.equal(requests.length, 2);
    });
  });
});

test('derives the cache path from CONFIG_PATH when no override is set', async () => {
  await withTempDir(async (directory) => {
    await withServer((req, res) => respondStates(res), async (url) => {
      const client = createHomeAssistant({
        HASS_URL: url,
        HASS_TOKEN: 'secret',
        CONFIG_PATH: join(directory, 'satellite.toml'),
      });
      await runHomeAssistant(client, { action: 'list_entities' });
      const cache = JSON.parse(readFileSync(join(directory, 'ha_entities.json'), 'utf8'));
      assert.equal(cache.entities.length, 3);
    });
  });
});

test('rejects a missing or invalid search query', async () => {
  assert.equal(await runHomeAssistant(null, { action: 'search_entities' }), 'Invalid query');
  assert.equal(await runHomeAssistant(null, { action: 'search_entities', query: '   ' }), 'Invalid query');
  assert.equal(await runHomeAssistant(null, { action: 'search_entities', query: 42 }), 'Invalid query');
});

test('rejects malformed entity and service arguments without a request', async () => {
  const text = await runHomeAssistant(null, { action: 'get_state', entity_id: 'not an entity' });
  assert.equal(text, 'Invalid entity_id');
  assert.equal(await runHomeAssistant(null, { action: 'call_service', domain: 'light', service: '../x' }), 'Invalid service');
  assert.equal(await runHomeAssistant(null, { action: 'nope' }), 'Invalid action');
});

test('calls a service with entity data and reports changed entities', async () => {
  await withServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify([{ entity_id: 'light.kitchen', state: 'on', attributes: {} }]));
  }, async (url, requests) => {
    const client = createHomeAssistant({ HASS_URL: url, HASS_TOKEN: 'secret' });
    const text = await runHomeAssistant(client, {
      action: 'call_service',
      domain: 'light',
      service: 'turn_on',
      entity_id: 'light.kitchen',
      data: { brightness: 128 },
    });
    assert.match(text, /light\.kitchen: on/);
    assert.equal(requests[0].method, 'POST');
    assert.equal(requests[0].url, '/api/services/light/turn_on');
    assert.deepEqual(JSON.parse(requests[0].body), { brightness: 128, entity_id: 'light.kitchen' });
  });
});

test('reports authentication failures without leaking the token', async () => {
  await withServer((req, res) => {
    res.writeHead(401);
    res.end();
  }, async (url) => {
    const client = createHomeAssistant({ HASS_URL: url, HASS_TOKEN: 'secret-token' });
    const text = await runHomeAssistant(client, { action: 'config' });
    assert.equal(text, 'Home Assistant authentication failed');
    assert.doesNotMatch(text, /secret-token/);
  });
});

test('returns only installation identity from config', async () => {
  await withServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ location_name: 'Home', version: '2026.1', time_zone: 'Europe/Athens', latitude: 37.9 }));
  }, async (url) => {
    const client = createHomeAssistant({ HASS_URL: url, HASS_TOKEN: 'secret' });
    const text = await runHomeAssistant(client, { action: 'config' });
    assert.match(text, /"location_name": "Home"/);
    assert.match(text, /"time_zone": "Europe\/Athens"/);
    assert.doesNotMatch(text, /latitude/);
  });
});
