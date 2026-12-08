import { mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';

const TIMEOUT_MS = 10000;
const REGISTRY_TIMEOUT_MS = 15000;
const MAX_OUTPUT = 12000;
const MAX_ENTITIES = 200;
const ENTITY_ID = /^[a-z0-9_]+\.[a-z0-9_]+$/;
const SERVICE_NAME = /^[a-z0-9_]+$/;
const CACHE_FILE_NAME = 'ha_entities.json';

function clip(value, max) {
  return String(value ?? '').replace(/\s+/g, ' ').trim().slice(0, max);
}

function formatState(item) {
  const entityId = clip(item?.entity_id, 100);
  const state = clip(item?.state, 100);
  const unit = clip(item?.attributes?.unit_of_measurement, 20);
  const name = clip(item?.attributes?.friendly_name, 80);
  return `${entityId}: ${state}${unit ? ` ${unit}` : ''}${name ? ` (${name})` : ''}`;
}

function formatEntity(entity) {
  const aliases = entity.aliases.length ? ` [aliases: ${entity.aliases.join(', ')}]` : '';
  return `${entity.entity_id} (${entity.friendly_name})${aliases}`;
}

function formatEntities(entities) {
  const lines = entities.slice(0, MAX_ENTITIES).map(formatEntity);
  if (entities.length > MAX_ENTITIES) lines.push(`... ${entities.length - MAX_ENTITIES} more`);
  return clip(lines.join('\n') || 'No entities found', MAX_OUTPUT);
}

// The satellite keeps ha_entities.json next to satellite.toml; HA_ENTITIES_CACHE overrides it.
function entityCachePath(env) {
  const override = typeof env.HA_ENTITIES_CACHE === 'string' ? env.HA_ENTITIES_CACHE.trim() : '';
  if (override) return override;
  const configPath = typeof env.CONFIG_PATH === 'string' ? env.CONFIG_PATH.trim() : '';
  if (configPath) return join(dirname(configPath), CACHE_FILE_NAME);
  return join(process.cwd(), CACHE_FILE_NAME);
}

function toEntity(item, fallbackAliases = []) {
  const entityId = typeof item?.entity_id === 'string' ? item.entity_id : '';
  if (!entityId.includes('.')) return null;
  const [domain, objectId] = entityId.split('.', 2);
  const name = item?.friendly_name ?? item?.attributes?.friendly_name;
  const aliases = Array.isArray(item?.aliases) ? item.aliases : fallbackAliases;
  return {
    entity_id: entityId,
    friendly_name: typeof name === 'string' && name ? name : objectId,
    domain: typeof item?.domain === 'string' && item.domain ? item.domain : domain,
    aliases: aliases.filter((alias) => typeof alias === 'string'),
  };
}

function readEntityCache(path) {
  let raw;
  try {
    raw = JSON.parse(readFileSync(path, 'utf8'));
  } catch {
    return null;
  }
  if (!raw || typeof raw !== 'object' || !Array.isArray(raw.entities)) return null;
  const entities = raw.entities.map((item) => toEntity(item)).filter(Boolean);
  if (entities.length === 0) return null;
  return { updated_at: Number.isFinite(raw.updated_at) ? raw.updated_at : null, entities };
}

function writeEntityCache(path, entities) {
  const payload = JSON.stringify({
    updated_at: Math.floor(Date.now() / 1000),
    entities,
  });
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.${process.pid}.${Date.now()}.tmp`;
  try {
    writeFileSync(tmp, payload, { mode: 0o600 });
    renameSync(tmp, path);
  } catch (error) {
    try {
      unlinkSync(tmp);
    } catch {
      // The temporary file may not exist; keep the original error.
    }
    throw error;
  }
}

// The entity registry lives behind HA's WebSocket API; REST states carry no aliases.
function websocketUrl(rawUrl) {
  const url = new URL(rawUrl);
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  url.pathname = `${url.pathname.replace(/\/+$/, '')}/api/websocket`;
  url.search = '';
  url.hash = '';
  return url.toString();
}

function registryAliases(root, token, WebSocketImpl = globalThis.WebSocket) {
  return new Promise((resolve, reject) => {
    if (typeof WebSocketImpl !== 'function') {
      reject(new Error('WebSocket unavailable'));
      return;
    }
    const socket = new WebSocketImpl(websocketUrl(root));
    const aliases = new Map();
    const pending = new Map();
    let nextId = 2;
    let settled = false;
    let timer;
    const finish = (error) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      try {
        socket.close();
      } catch {
        // Closing an already closed socket is harmless.
      }
      if (error) reject(error);
      else resolve(aliases);
    };
    timer = setTimeout(() => finish(new Error('timeout')), REGISTRY_TIMEOUT_MS);
    const send = (message) => socket.send(JSON.stringify(message));
    socket.addEventListener('message', (event) => {
      let message;
      try {
        message = JSON.parse(String(event.data));
      } catch {
        return;
      }
      if (message.type === 'auth_required') {
        send({ type: 'auth', access_token: token });
      } else if (message.type === 'auth_invalid') {
        finish(new Error('authentication failed'));
      } else if (message.type === 'auth_ok') {
        send({ id: 1, type: 'config/entity_registry/list' });
      } else if (message.type === 'result' && message.id === 1) {
        if (!message.success) {
          finish(new Error('registry list failed'));
          return;
        }
        const ids = (Array.isArray(message.result) ? message.result : [])
          .map((entry) => entry?.entity_id)
          .filter((id) => typeof id === 'string' && id);
        if (ids.length === 0) {
          finish(null);
          return;
        }
        for (const id of ids) {
          const requestId = nextId++;
          pending.set(requestId, id);
          send({ id: requestId, type: 'config/entity_registry/get', entity_id: id });
        }
      } else if (message.type === 'result' && pending.has(message.id)) {
        const entityId = pending.get(message.id);
        pending.delete(message.id);
        const values = message.success && Array.isArray(message.result?.aliases)
          ? message.result.aliases
          : [];
        const clean = values.filter((alias) => typeof alias === 'string' && alias.trim());
        if (clean.length) aliases.set(entityId, clean);
        if (pending.size === 0) finish(null);
      }
    });
    socket.addEventListener('error', () => finish(new Error('registry request failed')));
    socket.addEventListener('close', () => {
      if (!settled) finish(new Error('registry connection closed'));
    });
  });
}

// Serves the shared cache; fetches /api/states only when it is unusable or refresh is asked for.
async function cachedEntities(client, refresh) {
  const cached = readEntityCache(client.cachePath);
  if (cached && !refresh) return cached.entities;
  const states = await client.states();
  // REST states carry no Assist aliases, so merge the registry when it is reachable.
  let aliases = new Map((cached?.entities ?? []).map((entity) => [entity.entity_id, entity.aliases]));
  if (refresh) {
    try {
      const registry = await client.registryAliases();
      if (registry) aliases = registry;
    } catch {
      // Keep the aliases already cached when the registry request fails.
    }
  }
  const entities = (Array.isArray(states) ? states : [])
    .map((item) => toEntity(item, aliases.get(item?.entity_id) ?? []))
    .filter(Boolean);
  writeEntityCache(client.cachePath, entities);
  return entities;
}

// Returns a small Home Assistant REST client, or null when HA is not configured.
export function createHomeAssistant(env = process.env, options = {}) {
  const rawUrl = typeof env.HASS_URL === 'string' ? env.HASS_URL.trim() : '';
  const token = typeof env.HASS_TOKEN === 'string' ? env.HASS_TOKEN.trim() : '';
  if (!rawUrl || !token) return null;

  let base;
  try {
    base = new URL(rawUrl);
  } catch {
    return null;
  }
  if (!['http:', 'https:'].includes(base.protocol) || base.username || base.password) return null;
  const root = base.toString().replace(/\/+$/, '');

  const request = async (path, options = {}) => {
    const response = await fetch(`${root}${path}`, {
      ...options,
      headers: {
        authorization: `Bearer ${token}`,
        ...(options.body ? { 'content-type': 'application/json' } : {}),
      },
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    if (response.status === 401 || response.status === 403) throw new Error('authentication failed');
    if (!response.ok) throw new Error(`status ${response.status}`);
    return response.json();
  };

  return {
    cachePath: entityCachePath(env),
    registryAliases: () => registryAliases(root, token, options.webSocket),
    config: () => request('/api/config'),
    states: () => request('/api/states'),
    state: (entityId) => request(`/api/states/${encodeURIComponent(entityId)}`),
    callService: (domain, service, data) => request(`/api/services/${domain}/${service}`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  };
}

// Validates model-supplied arguments, calls HA, and returns text safe to show the model.
export async function runHomeAssistant(client, raw) {
  const params = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {};
  try {
    switch (params.action) {
      case 'config': {
        const config = await client.config();
        return JSON.stringify({
          location_name: config?.location_name,
          version: config?.version,
          time_zone: config?.time_zone,
        }, null, 2);
      }
      case 'list_entities': {
        const domain = typeof params.domain === 'string' ? params.domain.trim() : '';
        if (domain && !SERVICE_NAME.test(domain)) return 'Invalid domain';
        const entities = await cachedEntities(client, params.refresh === true);
        const filtered = domain
          ? entities.filter((entity) => entity.entity_id.startsWith(`${domain}.`))
          : entities;
        return formatEntities(filtered);
      }
      case 'search_entities': {
        const query = typeof params.query === 'string' ? params.query.trim() : '';
        if (!query) return 'Invalid query';
        const needle = query.toLowerCase();
        const entities = await cachedEntities(client, params.refresh === true);
        const matches = entities.filter((entity) => [entity.entity_id, entity.friendly_name, ...entity.aliases]
          .some((value) => value.toLowerCase().includes(needle)));
        return matches.length ? formatEntities(matches) : 'No matching entities';
      }
      case 'get_state': {
        const entityId = typeof params.entity_id === 'string' ? params.entity_id.trim() : '';
        if (!ENTITY_ID.test(entityId)) return 'Invalid entity_id';
        const item = await client.state(entityId);
        return clip(JSON.stringify({
          entity_id: item?.entity_id,
          state: item?.state,
          attributes: item?.attributes,
          last_changed: item?.last_changed,
        }, null, 2), MAX_OUTPUT);
      }
      case 'call_service': {
        const domain = typeof params.domain === 'string' ? params.domain.trim() : '';
        const service = typeof params.service === 'string' ? params.service.trim() : '';
        if (!SERVICE_NAME.test(domain) || !SERVICE_NAME.test(service)) return 'Invalid service';
        const data = params.data && typeof params.data === 'object' && !Array.isArray(params.data)
          ? { ...params.data }
          : {};
        if (params.entity_id !== undefined) {
          const entityId = typeof params.entity_id === 'string' ? params.entity_id.trim() : '';
          if (!ENTITY_ID.test(entityId)) return 'Invalid entity_id';
          data.entity_id = entityId;
        }
        const result = await client.callService(domain, service, data);
        const changed = Array.isArray(result) ? result.slice(0, 20).map(formatState).join('\n') : '';
        return clip(changed || 'Service called', MAX_OUTPUT);
      }
      default:
        return 'Invalid action';
    }
  } catch (error) {
    return error?.message === 'authentication failed'
      ? 'Home Assistant authentication failed'
      : 'Home Assistant request failed';
  }
}
