import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';
import { agentConfigDir, createConfiguredModels, resolveModel } from './models.mjs';
import { openConversation } from './runtime.mjs';
import { mergeSearchEnv } from './web-search.mjs';

const MAX_BODY_BYTES = 65536;

export function createAgentServer(conversation) {
  return createServer(async (req, res) => {
    const send = (status, body) => {
      res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store' });
      res.end(JSON.stringify(body));
    };
    if (req.method === 'GET' && req.url === '/health') return send(200, { ok: true });
    if (req.method === 'POST' && req.url === '/reset') {
      try {
        return send(200, { id: await conversation.reset() });
      } catch (error) {
        console.error('Pi reset failed');
        return send(502, { error: 'agent request failed' });
      }
    }
    if (req.method !== 'POST' || req.url !== '/turn') return send(404, { error: 'not found' });
    const chunks = [];
    let size = 0;
    try {
      for await (const chunk of req) {
        size += chunk.length;
        if (size > MAX_BODY_BYTES) return send(413, { error: 'request too large' });
        chunks.push(chunk);
      }
      const input = JSON.parse(Buffer.concat(chunks).toString('utf8'));
      if (!input || typeof input.text !== 'string' || !input.text.trim() ||
          (input.requestId !== undefined && (typeof input.requestId !== 'string' || !input.requestId.trim())) ||
          (input.system !== undefined && typeof input.system !== 'string')) {
        return send(400, { error: 'invalid input' });
      }
      const text = await conversation.complete(input.text, input.requestId, input.system);
      return send(200, { text });
    } catch (error) {
      if (error instanceof SyntaxError) return send(400, { error: 'invalid JSON' });
      console.error('Pi turn failed');
      return send(502, { error: 'agent request failed' });
    }
  });
}

export function mergeRuntimeEnv(env, text) {
  const merged = { ...env };
  for (const line of text.split(/\r?\n/)) {
    const match = /^\s*(?:export\s+)?((?:PI|LLM)_[A-Z0-9_]+|HASS_URL|HASS_TOKEN)\s*=(.*)$/.exec(line);
    if (!match) continue;
    let value = match[2].trim();
    if (value.startsWith('"') && value.endsWith('"')) {
      value = value.slice(1, -1).replace(/\\(["\\$`])/g, '$1');
    } else if (value.startsWith("'") && value.endsWith("'")) {
      value = value.slice(1, -1);
    }
    if (value) merged[match[1]] = value;
  }
  return merged;
}

async function loadEnv(env) {
  if (!env.ENV_FILE) return env;
  try {
    const text = await readFile(env.ENV_FILE, 'utf8');
    return mergeSearchEnv(mergeRuntimeEnv(env, text), text);
  } catch {
    return env;
  }
}

async function main() {
  const { PI_SESSION_DIR = './sessions', PI_WORKSPACE, PI_HOST = '127.0.0.1', PI_PORT = '8091' } = process.env;
  const port = Number(PI_PORT);
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('invalid PI_PORT');
  const instructions = await readFile(new URL('./prompts/home-assistant.md', import.meta.url), 'utf8');
  const env = await loadEnv(process.env);
  const models = await createConfiguredModels(env);
  const { provider, modelId } = await resolveModel(models, env);
  const model = models.getModel(provider, modelId);
  if (!model) throw new Error(`Model not found: ${provider}/${modelId}`);
  const conversation = await openConversation({
    sessionDir: PI_SESSION_DIR,
    cwd: PI_WORKSPACE || process.cwd(),
    agentDir: agentConfigDir(env) || undefined,
    models, model, instructions, env,
  });
  const server = createAgentServer(conversation);
  server.on('error', (error) => { console.error(error); process.exitCode = 1; void conversation.close(); });
  server.listen(port, PI_HOST, () => console.log(`Pi agent listening on ${PI_HOST}:${port}`));
  const shutdown = () => server.close(() => void conversation.close());
  process.once('SIGINT', shutdown);
  process.once('SIGTERM', shutdown);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((error) => { console.error(error); process.exitCode = 1; });
}
