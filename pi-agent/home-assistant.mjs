const TIMEOUT_MS = 10000;
const MAX_OUTPUT = 12000;
const MAX_ENTITIES = 200;
const ENTITY_ID = /^[a-z0-9_]+\.[a-z0-9_]+$/;
const SERVICE_NAME = /^[a-z0-9_]+$/;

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

// Returns a small Home Assistant REST client, or null when HA is not configured.
export function createHomeAssistant(env = process.env) {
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
        const states = await client.states();
        const filtered = (Array.isArray(states) ? states : [])
          .filter((item) => !domain || String(item?.entity_id).startsWith(`${domain}.`));
        const lines = filtered.slice(0, MAX_ENTITIES).map(formatState);
        if (filtered.length > MAX_ENTITIES) lines.push(`... ${filtered.length - MAX_ENTITIES} more`);
        return clip(lines.join('\n') || 'No entities found', MAX_OUTPUT);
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
