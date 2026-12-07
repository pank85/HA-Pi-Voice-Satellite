const SEARCH_KEYS = ['TAVILY_API_KEY', 'BRAVE_SEARCH_API_KEY'];
const MAX_RESULTS = 5;
const MAX_QUERY = 400;
const MAX_OUTPUT = 8000;
const TIMEOUT_MS = 10000;

// Merge search credentials from an env file over the process environment.
export function mergeSearchEnv(env, text) {
  const merged = { ...env };
  for (const line of text.split(/\r?\n/)) {
    const match = /^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$/.exec(line);
    if (!match || !SEARCH_KEYS.includes(match[1])) continue;
    let value = match[2].trim();
    if (value.length >= 2 && value[0] === value.at(-1) && (value[0] === '"' || value[0] === "'")) {
      value = value.slice(1, -1);
    }
    if (value) merged[match[1]] = value;
  }
  return merged;
}

function clip(value, max) {
  return typeof value === 'string' ? value.slice(0, max) : '';
}

async function fetchJson(url, options) {
  const response = await fetch(url, { ...options, signal: AbortSignal.timeout(TIMEOUT_MS) });
  if (!response.ok) throw new Error(`status ${response.status}`);
  return response.json();
}

function format(results) {
  return results
    .slice(0, MAX_RESULTS)
    .map((item) => `- ${clip(item.title, 200)}\n  ${clip(item.url, 500)}\n  ${clip(item.description ?? item.content, 800)}`)
    .join('\n');
}

// Returns a search function, or null when no provider is configured.
export function createWebSearch(env = process.env) {
  if (env.TAVILY_API_KEY) {
    return async (query) => {
      const data = await fetchJson(env.TAVILY_SEARCH_URL || 'https://api.tavily.com/search', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          api_key: env.TAVILY_API_KEY, query, max_results: MAX_RESULTS, search_depth: 'basic',
        }),
      });
      return format(Array.isArray(data.results) ? data.results : []);
    };
  }
  if (env.BRAVE_SEARCH_API_KEY) {
    return async (query) => {
      const url = new URL(env.BRAVE_SEARCH_URL || 'https://api.search.brave.com/res/v1/web/search');
      url.searchParams.set('q', query);
      url.searchParams.set('count', String(MAX_RESULTS));
      const data = await fetchJson(url, {
        headers: { accept: 'application/json', 'x-subscription-token': env.BRAVE_SEARCH_API_KEY },
      });
      const results = data.web && Array.isArray(data.web.results) ? data.web.results : [];
      return format(results);
    };
  }
  if (env.SEARXNG_URL) {
    return async (query) => {
      const base = env.SEARXNG_URL.endsWith('/') ? env.SEARXNG_URL : `${env.SEARXNG_URL}/`;
      const url = new URL('search', base);
      url.searchParams.set('q', query);
      url.searchParams.set('format', 'json');
      const data = await fetchJson(url, { headers: { accept: 'application/json' } });
      return format(Array.isArray(data.results) ? data.results : []);
    };
  }
  return null;
}

// Validates a model-supplied query and runs it, returning text safe to show the model.
export async function runWebSearch(search, rawQuery) {
  const query = typeof rawQuery === 'string' ? rawQuery.trim() : '';
  if (!query || query.length > MAX_QUERY) return 'Invalid search query';
  try {
    const results = await search(query);
    return (results || 'No results found').slice(0, MAX_OUTPUT);
  } catch {
    return 'Web search failed';
  }
}
