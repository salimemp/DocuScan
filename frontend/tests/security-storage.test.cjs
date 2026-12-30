const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { stripTypeScriptTypes } = require('node:module');

function load(file, deps) {
  const source = fs.readFileSync(path.join(__dirname, '..', file), 'utf8')
    .replace(/^import .*;\r?\n/gm, '');
  const javascript = stripTypeScriptTypes(source, { mode: 'transform' }).replace('export default', 'return');
  return new Function(...Object.keys(deps), javascript)(...Object.values(deps));
}
function plainStorage() {
  const values = new Map();
  return { values,
    async getItem(key) { return values.get(key) ?? null; },
    async setItem(key, value) { values.set(key, value); },
    async removeItem(key) { values.delete(key); },
    async multiRemove(keys) { keys.forEach(key => values.delete(key)); },
  };
}

test('native legacy token migrates to OS vault before plaintext is removed', async () => {
  const plain = plainStorage();
  plain.values.set('@DocScanPro:authToken', 'legacy-token');
  const vault = new Map();
  const secure = {
    WHEN_UNLOCKED_THIS_DEVICE_ONLY: 1,
    async getItemAsync(k) { return vault.get(k) ?? null; },
    async setItemAsync(k, v) { vault.set(k, v); },
    async deleteItemAsync(k) { vault.delete(k); },
  };
  const storage = load('services/CredentialStorage.native.ts', { SecureStore: secure, AsyncStorage: plain });
  assert.equal(await storage.getItem('@DocScanPro:authToken'), 'legacy-token');
  assert.equal(plain.values.has('@DocScanPro:authToken'), false);
  assert.equal(vault.get('_DocScanPro_authToken'), 'legacy-token');
  await storage.multiRemove(['@DocScanPro:authToken']);
  assert.equal(vault.size, 0);
});

test('OS vault failure never falls back to plaintext writes', async () => {
  const plain = plainStorage();
  const storage = load('services/CredentialStorage.native.ts', { AsyncStorage: plain, SecureStore: {
    WHEN_UNLOCKED_THIS_DEVICE_ONLY: 1,
    async setItemAsync() { throw Error('vault unavailable'); },
  } });
  await assert.rejects(storage.setItem('@DocScanPro:authToken', 'new-token'), /vault unavailable/);
  assert.equal(plain.values.has('@DocScanPro:authToken'), false);
});

test('failed native migration preserves the only existing token until secure write succeeds', async () => {
  const plain = plainStorage();
  plain.values.set('@DocScanPro:refreshToken', 'legacy-refresh');
  const storage = load('services/CredentialStorage.native.ts', { AsyncStorage: plain, SecureStore: {
    WHEN_UNLOCKED_THIS_DEVICE_ONLY: 1,
    async getItemAsync() { return null; },
    async setItemAsync() { throw Error('vault unavailable'); },
  } });
  await assert.rejects(storage.getItem('@DocScanPro:refreshToken'), /vault unavailable/);
  assert.equal(plain.values.get('@DocScanPro:refreshToken'), 'legacy-refresh');
});

test('web credentials never persist to browser storage and refresh is cookie-only', async () => {
  const plain = plainStorage();
  plain.values.set('@DocScanPro:authToken', 'old-plaintext');
  const storage = load('services/CredentialStorage.ts', { AsyncStorage: plain });
  assert.equal(await storage.getItem('@DocScanPro:authToken'), null);
  await storage.setItem('@DocScanPro:authToken', 'access');
  await storage.setItem('@DocScanPro:refreshToken', 'refresh');
  assert.equal(await storage.getItem('@DocScanPro:authToken'), 'access');
  assert.equal(await storage.getItem('@DocScanPro:refreshToken'), null);
  assert.equal(plain.values.size, 0);
});

test('offline caches are separated by validated account identity', async () => {
  const plain = plainStorage();
  const storage = load('services/AccountStorage.ts', { AsyncStorage: plain });
  await assert.rejects(storage.getItem('docs'), /Sign in/);
  storage.bindOwner('alice');
  await storage.setItem('docs', 'alice-data');
  storage.bindOwner('bob');
  assert.equal(await storage.getItem('docs'), null);
  await storage.setItem('docs', 'bob-data');
  assert.equal(plain.values.get('docs:alice'), 'alice-data');
  assert.equal(plain.values.get('docs:bob'), 'bob-data');
});

test('in-flight offline read is discarded when the account changes', async () => {
  const plain = plainStorage();
  let resolve;
  plain.getItem = () => new Promise(r => { resolve = r; });
  const storage = load('services/AccountStorage.ts', { AsyncStorage: plain });
  storage.bindOwner('alice');
  const read = storage.getItem('docs');
  storage.bindOwner('bob');
  resolve('alice-private-data');
  await assert.rejects(read, /Account changed/);
});

test('in-flight offline write cannot populate the next account cache', async () => {
  const plain = plainStorage();
  let resolve;
  plain.setItem = (key, value) => new Promise(r => { plain.values.set(key, value); resolve = r; });
  const storage = load('services/AccountStorage.ts', { AsyncStorage: plain });
  storage.bindOwner('alice');
  const write = storage.setItem('docs', 'alice-private-data');
  storage.bindOwner('bob');
  resolve();
  await assert.rejects(write, /Account changed/);
  assert.equal(plain.values.size, 0);
});
