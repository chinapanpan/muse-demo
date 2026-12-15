'use strict';
// Pure helpers (no AWS / network) so they can be unit tested with node:test.
const crypto = require('node:crypto');

const COOKIE = {
  id: 'muse_id',
  access: 'muse_access',
  refresh: 'muse_refresh',
  pkce: 'muse_pkce',
};
const TOKEN_COOKIE_MAX_AGE = 86400; // keep expired tokens around so we know a refresh is possible
const PKCE_COOKIE_MAX_AGE = 600;

function b64url(buf) {
  return Buffer.from(buf).toString('base64url');
}

function randomToken(bytes = 32) {
  return b64url(crypto.randomBytes(bytes));
}

function pkceChallenge(verifier) {
  return b64url(crypto.createHash('sha256').update(verifier).digest());
}

function parseCookies(headers) {
  const out = {};
  for (const h of (headers && headers.cookie) || []) {
    for (const part of String(h.value).split(';')) {
      const idx = part.indexOf('=');
      if (idx < 0) continue;
      const k = part.slice(0, idx).trim();
      const v = part.slice(idx + 1).trim();
      if (k && !(k in out)) out[k] = v;
    }
  }
  return out;
}

function setCookie(name, value, maxAge) {
  return `${name}=${value}; Max-Age=${maxAge}; Path=/; HttpOnly; Secure; SameSite=Lax`;
}

function clearCookie(name) {
  return `${name}=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax`;
}

function header(headers, name) {
  const h = headers && headers[name.toLowerCase()];
  return h && h.length ? h[0].value : undefined;
}

// A return path must be a local absolute path (no scheme, no protocol-relative "//", no backslash tricks).
function safeReturnPath(p) {
  if (typeof p !== 'string' || !p.startsWith('/') || p.startsWith('//') || p.includes('\\')) return '/';
  if (p.startsWith('/oauth2/') || p === '/logout') return '/';
  return p.length > 1024 ? '/' : p;
}

// Host header validation. allowedHosts from config.json; when empty we accept CloudFront default domains only.
function isAllowedHost(host, allowedHosts) {
  if (!host) return false;
  const h = host.toLowerCase();
  if (Array.isArray(allowedHosts) && allowedHosts.length > 0) {
    return allowedHosts.map((x) => x.toLowerCase()).includes(h);
  }
  return /^[a-z0-9]+\.cloudfront\.net$/.test(h);
}

// Runtime session id: 33..256 chars (AgentCore requirement); restrict charset to avoid header injection.
function isValidSessionId(s) {
  return typeof s === 'string' && s.length >= 33 && s.length <= 256 && /^[A-Za-z0-9._:-]+$/.test(s);
}

function encodePkceState(obj) {
  return b64url(JSON.stringify(obj));
}

function decodePkceState(s) {
  try {
    const o = JSON.parse(Buffer.from(s, 'base64url').toString('utf8'));
    if (o && typeof o.s === 'string' && typeof o.v === 'string') return o;
  } catch (_) { /* ignore */ }
  return null;
}

function timingSafeEqualStr(a, b) {
  const ba = Buffer.from(String(a));
  const bb = Buffer.from(String(b));
  return ba.length === bb.length && crypto.timingSafeEqual(ba, bb);
}

function invocationPath(runtimeArn) {
  return `/runtimes/${encodeURIComponent(runtimeArn)}/invocations`;
}

module.exports = {
  COOKIE, TOKEN_COOKIE_MAX_AGE, PKCE_COOKIE_MAX_AGE,
  b64url, randomToken, pkceChallenge, parseCookies, setCookie, clearCookie, header,
  safeReturnPath, isAllowedHost, isValidSessionId, encodePkceState, decodePkceState,
  timingSafeEqualStr, invocationPath,
};
