import AsyncStorage from '@react-native-async-storage/async-storage';

// Web access/pending tokens live only in memory. Refresh uses an HttpOnly
// cookie. The browser never persists a bearer credential in localStorage.
const credentials = new Set(['@DocScanPro:authToken', '@DocScanPro:refreshToken', '@DocScanPro:2faToken']);
const memory = new Map<string, string>();

export default {
  async getItem(key: string): Promise<string | null> {
    if (!credentials.has(key)) return AsyncStorage.getItem(key);
    await AsyncStorage.removeItem(key);
    return memory.get(key) ?? null;
  },
  async setItem(key: string, value: string) {
    if (!credentials.has(key)) return AsyncStorage.setItem(key, value);
    if (key !== '@DocScanPro:refreshToken') memory.set(key, value);
    await AsyncStorage.removeItem(key);
  },
  async removeItem(key: string) { memory.delete(key); await AsyncStorage.removeItem(key); },
  async multiRemove(keys: string[]) { for (const key of keys) await this.removeItem(key); },
};
