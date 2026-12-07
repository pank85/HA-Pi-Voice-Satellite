import { join } from 'node:path';
import { ModelRuntime } from '@earendil-works/pi-coding-agent';

// The Pi CLI's agent directory holds settings.json and auth.json.
export function agentConfigDir(env) {
  return env.PI_CODING_AGENT_DIR || (env.HOME ? join(env.HOME, '.pi', 'agent') : '');
}

function registerOpenAICompatibleProvider(models, env) {
  const rawUrl = env.LLM_OPENAI_COMPATIBLE_URL;
  const modelId = env.LLM_MODEL;
  if (!rawUrl || !modelId) throw new Error('LLM_OPENAI_COMPATIBLE_URL and LLM_MODEL are required');
  let url;
  try { url = new URL(rawUrl); } catch { throw new Error('Invalid LLM_OPENAI_COMPATIBLE_URL'); }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error('Invalid LLM_OPENAI_COMPATIBLE_URL');
  }
  const baseUrl = url.href.replace(/\/$/, '');
  const apiKey = env.LLM_OPENAI_COMPATIBLE_API_KEY || '';
  models.registerProvider('openai-compatible', {
    name: 'OpenAI-compatible',
    baseUrl,
    api: 'openai-completions',
    apiKey: apiKey || 'unused',
    authHeader: Boolean(apiKey),
    models: [{
      id: modelId, name: modelId, api: 'openai-completions', baseUrl,
      reasoning: false, input: ['text'],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      contextWindow: 128000, maxTokens: 4096,
    }],
  });
}

// A single OpenAI-compatible provider configured explicitly through LLM_* variables.
export async function createConfiguredModels(env) {
  const models = await ModelRuntime.create({ allowModelNetwork: false });
  registerOpenAICompatibleProvider(models, env);
  return models;
}

export async function resolveModel(models, env) {
  if (!env.LLM_MODEL) throw new Error('LLM_MODEL is required');
  return { provider: 'openai-compatible', modelId: env.LLM_MODEL };
}
