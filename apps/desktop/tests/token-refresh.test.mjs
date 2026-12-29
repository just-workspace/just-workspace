// 토큰 브로커 — 갱신이 로그아웃·다른 계정의 로그인과 겹치는 경우
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
require.cache[require.resolve('electron')] = { exports: { app: { getPath: () => '' } } };
const { broker } = require('../dist/main/auth/broker.js');
const keychain = require('../dist/main/auth/keychain.js');

function store(t, value) {
  const s = { value };
  t.mock.method(keychain, 'loadRefreshToken', async () => s.value);
  t.mock.method(keychain, 'saveRefreshToken', async (v) => { s.value = v; });
  t.mock.method(keychain, 'clearRefreshToken', async () => { s.value = null; });
  return s;
}

for (const [name, late] of [
  ['성공', () => Response.json({ access_token: 'old', expires_in: 3600, refresh_token: 'old-next' })],
  ['거부', () => Response.json({ error: 'invalid_grant' }, { status: 400 })],
]) {
  test(`갱신 응답(${name})이 로그아웃·다른 계정의 로그인 후에 도착해도 새 상태를 변경하지 않는다`, async (t) => {
    const s = store(t, 'old');
    const reply = Promise.withResolvers();
    const sent = Promise.withResolvers();
    t.mock.method(globalThis, 'fetch', () => { sent.resolve(); return reply.promise; });
    await broker.signOut();
    s.value = 'old';
    const refresh = broker.getAccessToken();
    await sent.promise;
    await broker.signOut();
    assert.equal(broker.state, 'signed-out');
    await broker.adopt('new-access', 3600, 'new', '');
    reply.resolve(late());
    await assert.rejects(refresh);
    assert.equal(s.value, 'new');
    assert.equal(await broker.getAccessToken(), 'new-access');
  });
}
