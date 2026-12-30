import * as SecureStore from 'expo-secure-store';
import AsyncStorage from '@react-native-async-storage/async-storage';

const credentials = new Set(['@DocScanPro:authToken', '@DocScanPro:refreshToken', '@DocScanPro:2faToken']);
const secureKey = (key: string) => key.replace(/[^a-zA-Z0-9._-]/g, '_');
const options = { keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY };

export default {
  async getItem(key: string): Promise<string | null> {
    if (!credentials.has(key)) return AsyncStorage.getItem(key);
    const stored = await SecureStore.getItemAsync(secureKey(key), options);
    if (stored !== null) {
      await AsyncStorage.removeItem(key);
      return stored;
    }
    // Migrate only after the secure write succeeds. Never fall back to
    // plaintext persistence when the OS vault is unavailable.
    const legacy = await AsyncStorage.getItem(key);
    if (legacy !== null) {
      await SecureStore.setItemAsync(secureKey(key), legacy, options);
      await AsyncStorage.removeItem(key);
    }
    return legacy;
  },
  async setItem(key: string, value: string) {
    if (!credentials.has(key)) return AsyncStorage.setItem(key, value);
    await SecureStore.setItemAsync(secureKey(key), value, options);
    await AsyncStorage.removeItem(key);
  },
  async removeItem(key: string) {
    if (credentials.has(key)) await SecureStore.deleteItemAsync(secureKey(key), options);
    await AsyncStorage.removeItem(key);
  },
  async multiRemove(keys: string[]) {
    for (const key of keys) await this.removeItem(key);
  },
};
