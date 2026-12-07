import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { ModelRuntime } from '@earendil-works/pi-coding-agent';

// The Pi CLI's agent directory holds settings.json, models.json and auth.json.
export function agentConfigDir(env) {
  return env.PI_CODING_AGENT_DIR || (env.HOME ? join(env.HOME, '.pi', 'agent') : '');
}

function hasCliConfig(dir) {
  return Boolean(dir) && ['settings.json', 'models.json', 'auth.json'].some((name) => existsSync(join(dir, name)));
}

function registerCustomProvider(models, env) {
  if (!env.PI_BASE_URL || !env.PI_MODEL) throw new Error('PI_BASE_URL and PI_MODEL are required for openai-compatible');
  let url;
  try { url = new URL(env.PI_BASE_URL); } catch { throw new Error('Invalid PI_BASE_URL'); }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error('Invalid PI_BASE_URL');
  }
  const baseUrl = url.href.replace(/\/$/, '');
  models.registerProvider('openai-compatible', {
    name: 'OpenAI-compatible',
    baseUrl,
    api: 'openai-completions',
    apiKey: env.PI_API_KEY || 'unused',
    authHeader: Boolean(env.PI_API_KEY),
    models: [{
      id: env.PI_MODEL, name: env.PI_MODEL, api: 'openai-completions', baseUrl,
      reasoning: false, input: ['text'],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      contextWindow: 128000, maxTokens: 4096,
    }],
  });
}

// The Pi runtime backed by the Pi CLI configuration when present, plus an optional custom provider.
export async function createConfiguredModels(env) {
  const dir = agentConfigDir(env);
  const models = await ModelRuntime.create({
    ...(dir ? { authPath: join(dir, 'auth.json'), modelsPath: join(dir, 'models.json') } : {}),
    allowModelNetwork: false,
  });
  if (env.PI_PROVIDER === 'openai-compatible') {
    registerCustomProvider(models, env);
  } else if (env.PI_API_KEY && env.PI_PROVIDER) {
    // One key field in the UI works for every built-in provider, not just
    // the provider-specific environment variables Pi reads by default.
    await models.setRuntimeApiKey(env.PI_PROVIDER, env.PI_API_KEY);
  }
  return models;
}

function settingsDefault(env) {
  const dir = agentConfigDir(env);
  if (!dir) return undefined;
  try {
    const settings = JSON.parse(readFileSync(join(dir, 'settings.json'), 'utf8'));
    if (settings.defaultProvider && settings.defaultModel) {
      return { provider: settings.defaultProvider, modelId: settings.defaultModel };
    }
  } catch {}
  return undefined;
}

// Explicit env wins, then the CLI's saved default, then the first available model.
export async function resolveModel(models, env) {
  if (env.PI_PROVIDER && env.PI_MODEL) return { provider: env.PI_PROVIDER, modelId: env.PI_MODEL };
  const saved = settingsDefault(env);
  if (saved) return saved;
  if (hasCliConfig(agentConfigDir(env))) {
    const available = await models.getAvailable();
    if (available[0]) return { provider: available[0].provider, modelId: available[0].id };
  }
  throw new Error('PI_PROVIDER and PI_MODEL are required');
}
