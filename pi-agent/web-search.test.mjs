import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { createWebSearch, runWebSearch } from './web-search.mjs';

async function withServer(handler, run) {
  const server = createServer(handler);
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  try {
    await run(`http://127.0.0.1:${port}`);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

test('no provider configured means no tool', () => {
  assert.equal(createWebSearch({}), null);
});

test('brave search sends the key and formats results', async () => {
  const seen = {};
  await withServer((req, res) => {
    seen.url = new URL(req.url, 'http://localhost');
    seen.token = req.headers['x-subscription-token'];
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ web: { results: [{ title: 'Alpha', url: 'https://a.example', description: 'About alpha' }] } }));
  }, async (url) => {
    const search = createWebSearch({ BRAVE_SEARCH_API_KEY: 'brave-key', BRAVE_SEARCH_URL: `${url}/res/v1/web/search` });
    const output = await search(' alpha ');
    assert.equal(seen.url.searchParams.get('q'), ' alpha ');
    assert.equal(seen.url.searchParams.get('count'), '5');
    assert.equal(seen.token, 'brave-key');
    assert.match(output, /- Alpha\n {2}https:\/\/a\.example\n {2}About alpha/);
  });
});

test('tavily search posts the query and takes precedence', async () => {
  let body;
  await withServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ results: [{ title: 'T', url: 'https://t.example', content: 'content t' }] }));
  }, async (url) => {
    const search = createWebSearch({
      TAVILY_API_KEY: 'tavily-key', TAVILY_SEARCH_URL: url,
      BRAVE_SEARCH_API_KEY: 'brave-key', BRAVE_SEARCH_URL: 'http://127.0.0.1:1/never',
    });
    const output = await search('question');
    assert.equal(body.api_key, 'tavily-key');
    assert.equal(body.query, 'question');
    assert.match(output, /- T\n {2}https:\/\/t\.example\n {2}content t/);
  });
});

test('search failures reach the model as a generic message', async () => {
  await withServer((req, res) => {
    res.writeHead(500, { 'content-type': 'text/plain' });
    res.end('provider secret');
  }, async (url) => {
    const search = createWebSearch({ BRAVE_SEARCH_API_KEY: 'brave-key', BRAVE_SEARCH_URL: url });
    const text = await runWebSearch(search, 'hello');
    assert.equal(text, 'Web search failed');
    assert.doesNotMatch(text, /secret/);
  });
});

test('env file search keys override the process environment', async () => {
  const { mergeSearchEnv } = await import('./web-search.mjs');
  const merged = mergeSearchEnv(
    { BRAVE_SEARCH_API_KEY: 'old', OTHER: 'kept' },
    'BRAVE_SEARCH_API_KEY="new"\nTAVILY_API_KEY=tv\nOTHER=ignored\n',
  );
  assert.equal(merged.BRAVE_SEARCH_API_KEY, 'new');
  assert.equal(merged.TAVILY_API_KEY, 'tv');
  assert.equal(merged.OTHER, 'kept');
});

test('searxng provides keyless search', async () => {
  const seen = {};
  await withServer((req, res) => {
    seen.url = new URL(req.url, 'http://localhost');
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ results: [{ title: 'Sx', url: 'https://sx.example', content: 'About sx' }] }));
  }, async (url) => {
    const search = createWebSearch({ SEARXNG_URL: `${url}/` });
    assert.equal(await search('hello world'), '- Sx\n  https://sx.example\n  About sx');
    assert.equal(seen.url.pathname, '/search');
    assert.equal(seen.url.searchParams.get('q'), 'hello world');
    assert.equal(seen.url.searchParams.get('format'), 'json');
  });
});
