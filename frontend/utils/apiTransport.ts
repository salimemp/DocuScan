import AsyncStorage from '../services/CredentialStorage';

const backend = (process.env.EXPO_PUBLIC_BACKEND_URL ?? '').replace(/\/$/, '');
const passwords = new Map<string, string>();
let installed = false;

export function clearDocumentUnlocks() { passwords.clear(); }

// Existing screens share one authenticated transport while they migrate to
// typed API clients. Never attach credentials to other origins/providers.
export function installApiTransport() {
  if (installed) return;
  installed = true;
  const original = globalThis.fetch.bind(globalThis);
  globalThis.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
    if (!url.startsWith(`${backend}/api/`)) return original(input, init);
    const headers = new Headers(typeof input === 'object' && 'headers' in input ? input.headers : undefined);
    new Headers(init?.headers).forEach((v, k) => headers.set(k, v));
    const token = await AsyncStorage.getItem('@DocScanPro:authToken');
    if (token && !headers.has('Authorization')) headers.set('Authorization', `Bearer ${token}`);
    let docId = url.match(/\/documents\/([^/?]+)/)?.[1];
    if (!docId && typeof init?.body === 'string') {
      try { docId = JSON.parse(init.body).document_id; } catch { /* non-JSON body */ }
    }
    const password = docId ? passwords.get(docId) : undefined;
    if (password) headers.set('X-Document-Password', password);
    const response = await original(input, { ...init, headers, credentials: 'include' });
    if (response.ok && docId && url.endsWith('/verify-password') && typeof init?.body === 'string') {
      try { passwords.set(docId, JSON.parse(init.body).password); } catch { /* invalid request is not cached */ }
    }
    return response;
  };
}

installApiTransport();
