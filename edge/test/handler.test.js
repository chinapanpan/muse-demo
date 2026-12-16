'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createHandler } = require('../src/handler');
const L = require('../src/lib');

const HOST = 'd1234abcd.cloudfront.net';
const RUNTIME_ARN = 'arn:aws:bedrock-agentcore:ap-northeast-1:111122223333:runtime/muse_agent-AbCdEf1234';
const config = {
  configured: true,
  region: 'ap-northeast-1',
  userPoolId: 'ap-northeast-1_EXAMPLE',
  clientId: 'exampleclientid',
  cognitoDomain: 'muse-demo-abc123.auth.ap-northeast-1.amazoncognito.com',
  runtimeArn: RUNTIME_ARN,
  allowedHosts: [],
};
const SID = 'chat-0f8fad5b-d9cb-469f-a165-70867728950e0f8fad5b';

const okVerify = async (t) => { if (t.startsWith('good')) return { sub: 's' }; throw new Error('bad'); };

function ev({ uri = '/', method = 'GET', qs = '', headers = {}, cookies } = {}) {
  const h = { host: [{ key: 'Host', value: HOST }] };
  for (const [k, v] of Object.entries(headers)) h[k.toLowerCase()] = [{ key: k, value: v }];
  if (cookies) h.cookie = [{ key: 'Cookie', value: Object.entries(cookies).map(([k, v]) => `${k}=${v}`).join('; ') }];
  return { Records: [{ cf: { request: { uri, method, querystring: qs, headers: h } } }] };
}

function mkFetch(responder) {
  const calls = [];
  const fn = async (url, opts) => {
    calls.push({ url, opts, params: new URLSearchParams(opts.body) });
    const r = responder(url, opts);
    return { ok: r.status === 200, status: r.status, json: async () => r.body };
  };
  fn.calls = calls;
  return fn;
}

const handlerWith = (fetchImpl = mkFetch(() => ({ status: 500 })), cfg = config) =>
  createHandler({ config: cfg, verifyId: okVerify, verifyAccess: okVerify, fetchImpl });

const cookieVals = (res) => (res.headers['set-cookie'] || []).map((c) => c.value);

test('unconfigured edge returns 503', async () => {
  const res = await handlerWith(undefined, { configured: false })(ev());
  assert.equal(res.status, '503');
});

test('unknown host rejected', async () => {
  const e = ev();
  e.Records[0].cf.request.headers.host[0].value = 'evil.example.com';
  assert.equal((await handlerWith()(e)).status, '400');
});

test('static page without cookie -> PKCE redirect to Cognito managed login', async () => {
  const res = await handlerWith()(ev({ uri: '/index.html', qs: 'x=1' }));
  assert.equal(res.status, '302');
  const loc = new URL(res.headers.location[0].value);
  assert.equal(loc.host, config.cognitoDomain);
  assert.equal(loc.pathname, '/oauth2/authorize');
  assert.equal(loc.searchParams.get('client_id'), config.clientId);
  assert.equal(loc.searchParams.get('redirect_uri'), `https://${HOST}/oauth2/callback`);
  assert.equal(loc.searchParams.get('code_challenge_method'), 'S256');
  const pkceCookie = cookieVals(res).find((c) => c.startsWith(`${L.COOKIE.pkce}=`));
  assert.match(pkceCookie, /HttpOnly; Secure; SameSite=Lax/);
  const st = L.decodePkceState(pkceCookie.split(';')[0].split('=')[1]);
  assert.equal(st.s, loc.searchParams.get('state'));
  assert.equal(L.pkceChallenge(st.v), loc.searchParams.get('code_challenge'));
  assert.equal(st.r, '/index.html?x=1');
});

test('static page with valid id token passes through', async () => {
  const e = ev({ uri: '/app.js', cookies: { [L.COOKIE.id]: 'good-id' } });
  const res = await handlerWith()(e);
  assert.equal(res, e.Records[0].cf.request);
});

test('expired id token + refresh token -> refresh and 302 back with new cookies', async () => {
  const f = mkFetch(() => ({ status: 200, body: { id_token: 'good-id2', access_token: 'good-ac2' } }));
  const res = await handlerWith(f)(ev({ uri: '/', cookies: { [L.COOKIE.id]: 'expired', [L.COOKIE.refresh]: 'rt' } }));
  assert.equal(res.status, '302');
  assert.equal(res.headers.location[0].value, '/');
  assert.equal(f.calls[0].params.get('grant_type'), 'refresh_token');
  assert.equal(f.calls[0].params.get('refresh_token'), 'rt');
  assert.ok(cookieVals(res).some((c) => c.startsWith(`${L.COOKIE.id}=good-id2;`)));
});

test('callback: state mismatch rejected', async () => {
  const pkce = L.encodePkceState({ s: 'S1', v: 'V1', r: '/' });
  const res = await handlerWith()(ev({ uri: '/oauth2/callback', qs: 'code=c&state=OTHER', cookies: { [L.COOKIE.pkce]: pkce } }));
  assert.equal(res.status, '400');
});

test('callback: code exchange with verifier, sets cookies, redirects to safe return path', async () => {
  const f = mkFetch(() => ({ status: 200, body: { id_token: 'good-id', access_token: 'good-ac', refresh_token: 'rt' } }));
  const pkce = L.encodePkceState({ s: 'S1', v: 'V1', r: '//evil.example.com' });
  const res = await handlerWith(f)(ev({ uri: '/oauth2/callback', qs: 'code=c1&state=S1', cookies: { [L.COOKIE.pkce]: pkce } }));
  assert.equal(res.status, '302');
  assert.equal(res.headers.location[0].value, '/');
  const p = f.calls[0].params;
  assert.equal(f.calls[0].url, `https://${config.cognitoDomain}/oauth2/token`);
  assert.equal(p.get('grant_type'), 'authorization_code');
  assert.equal(p.get('code_verifier'), 'V1');
  assert.equal(p.get('redirect_uri'), `https://${HOST}/oauth2/callback`);
  const cv = cookieVals(res);
  assert.ok(cv.some((c) => c.startsWith(`${L.COOKIE.refresh}=rt;`)));
  assert.ok(cv.some((c) => c.startsWith(`${L.COOKIE.pkce}=;`)));
});

test('logout clears cookies and redirects to Cognito logout', async () => {
  const res = await handlerWith()(ev({ uri: '/logout' }));
  assert.equal(res.status, '302');
  const loc = new URL(res.headers.location[0].value);
  assert.equal(loc.pathname, '/logout');
  assert.equal(loc.searchParams.get('logout_uri'), `https://${HOST}/`);
  assert.equal(cookieVals(res).filter((c) => c.includes('Max-Age=0')).length, 4);
});

const apiCookies = { [L.COOKIE.id]: 'good-id', [L.COOKIE.access]: 'good-ac' };

test('api: GET -> 405', async () => {
  const res = await handlerWith()(ev({ uri: '/api/invoke', cookies: apiCookies }));
  assert.equal(res.status, '405');
});

test('api: bad Origin -> 403 (CSRF)', async () => {
  const res = await handlerWith()(ev({ uri: '/api/invoke', method: 'POST', cookies: apiCookies, headers: { Origin: 'https://evil.example.com' } }));
  assert.equal(res.status, '403');
});

test('api: no tokens -> 401', async () => {
  const res = await handlerWith()(ev({ uri: '/api/invoke', method: 'POST', headers: { Origin: `https://${HOST}` } }));
  assert.equal(res.status, '401');
});

test('api: expired tokens + refresh -> 307 same uri', async () => {
  const f = mkFetch(() => ({ status: 200, body: { id_token: 'good-id2', access_token: 'good-ac2' } }));
  const res = await handlerWith(f)(ev({ uri: '/api/invoke', method: 'POST', headers: { Origin: `https://${HOST}` },
    cookies: { [L.COOKIE.id]: 'old', [L.COOKIE.access]: 'old', [L.COOKIE.refresh]: 'rt' } }));
  assert.equal(res.status, '307');
  assert.equal(res.headers.location[0].value, '/api/invoke');
});

test('api: short session id -> 400', async () => {
  const res = await handlerWith()(ev({ uri: '/api/invoke', method: 'POST', cookies: apiCookies,
    headers: { Origin: `https://${HOST}`, 'X-Amzn-Bedrock-AgentCore-Runtime-Session-Id': 'short' } }));
  assert.equal(res.status, '400');
});

test('api: valid request rewritten to runtime invocation with injected headers', async () => {
  const res = await handlerWith()(ev({ uri: '/api/invoke', method: 'POST', cookies: apiCookies,
    headers: { Origin: `https://${HOST}`, 'X-Amzn-Bedrock-AgentCore-Runtime-Session-Id': SID,
      Authorization: 'Bearer attacker', 'X-Amzn-Bedrock-AgentCore-Runtime-Custom-Id-Token': 'attacker' } }));
  assert.equal(res.uri, `/runtimes/${encodeURIComponent(RUNTIME_ARN)}/invocations`);
  assert.ok(res.uri.includes('arn%3Aaws%3Abedrock-agentcore'));
  assert.equal(res.querystring, 'qualifier=DEFAULT');
  assert.equal(res.headers.authorization[0].value, 'Bearer good-ac');
  assert.equal(res.headers['x-amzn-bedrock-agentcore-runtime-custom-id-token'][0].value, 'good-id');
  assert.equal(res.headers.cookie, undefined);
  assert.equal(res.headers['x-amzn-bedrock-agentcore-runtime-session-id'][0].value, SID);
});

test('lib: safeReturnPath / isAllowedHost / isValidSessionId', () => {
  assert.equal(L.safeReturnPath('/a?b=1'), '/a?b=1');
  for (const bad of ['//x.com', 'https://x.com', '/\\x.com', '/oauth2/callback', undefined]) assert.equal(L.safeReturnPath(bad), '/');
  assert.ok(L.isAllowedHost('d1abc.cloudfront.net', []));
  assert.ok(!L.isAllowedHost('d1abc.cloudfront.net.evil.com', []));
  assert.ok(L.isAllowedHost('d1abc.cloudfront.net', ['d1abc.cloudfront.net']));
  assert.ok(!L.isAllowedHost('d2xyz.cloudfront.net', ['d1abc.cloudfront.net']));
  assert.ok(L.isValidSessionId(SID));
  assert.ok(!L.isValidSessionId('a'.repeat(32)));
  assert.ok(!L.isValidSessionId(`${'a'.repeat(40)}\r\nX: y`));
});

// Google 3LO return page: AgentCore Identity redirects to /oauth-callback.html?session_id=<sessionUri>.
const OAUTH_QS = 'session_id=' + encodeURIComponent('urn:ietf:params:oauth:request_uri:6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b');

test('oauth-callback page: logged-in request passes through with query intact', async () => {
  const e = ev({ uri: '/oauth-callback.html', qs: OAUTH_QS, cookies: { [L.COOKIE.id]: 'good-id' } });
  const res = await handlerWith()(e);
  assert.equal(res, e.Records[0].cf.request);
  assert.equal(res.uri, '/oauth-callback.html');
  assert.equal(res.querystring, OAUTH_QS);
});

test('oauth-callback page: not logged in -> login, then returns to the same URL incl. session_id', async () => {
  const res = await handlerWith()(ev({ uri: '/oauth-callback.html', qs: OAUTH_QS }));
  assert.equal(res.status, '302');
  const pkceCookie = cookieVals(res).find((c) => c.startsWith(`${L.COOKIE.pkce}=`));
  const st = L.decodePkceState(pkceCookie.split(';')[0].split('=')[1]);
  assert.equal(st.r, `/oauth-callback.html?${OAUTH_QS}`);
  assert.equal(L.safeReturnPath(st.r), st.r);
});
