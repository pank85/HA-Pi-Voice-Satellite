import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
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

test('requires both a valid URL and a token', () => {
  assert.equal(createHomeAssistant({}), null);
  assert.equal(createHomeAssistant({ HASS_URL: 'http://ha.local:8123' }), null);
  assert.equal(createHomeAssistant({ HASS_TOKEN: 'secret' }), null);
  assert.equal(createHomeAssistant({ HASS_URL: 'file:///tmp/ha', HASS_TOKEN: 'secret' }), null);
});

test('lists entities for one domain with an authenticated request', async () => {
  await withServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify([
      { entity_id: 'light.kitchen', state: 'on', attributes: { friendly_name: 'Kitchen' } },
      { entity_id: 'switch.pump', state: 'off', attributes: {} },
      { entity_id: 'sensor.temperature', state: '21.5', attributes: { unit_of_measurement: '°C' } },
    ]));
  }, async (url, requests) => {
    const client = createHomeAssistant({ HASS_URL: `${url}/`, HASS_TOKEN: 'secret' });
    const text = await runHomeAssistant(client, { action: 'list_entities', domain: 'light' });
    assert.match(text, /light\.kitchen: on \(Kitchen\)/);
    assert.doesNotMatch(text, /switch\.pump/);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, '/api/states');
    assert.equal(requests[0].auth, 'Bearer secret');
  });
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
