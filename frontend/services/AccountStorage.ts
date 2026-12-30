import AsyncStorage from '@react-native-async-storage/async-storage';

let owner: string | null = null;
let epoch = 0;
function snapshot() {
  if (!owner) throw new Error('Sign in before accessing offline documents');
  return { owner, epoch };
}
function check(session: { owner: string; epoch: number }) {
  if (session.owner !== owner || session.epoch !== epoch) throw new Error('Account changed; offline operation cancelled');
}
export default {
  bindOwner(value: string | null) { owner = value; epoch++; },
  get owner() { return owner; },
  get epoch() { return epoch; },
  async getItem(key: string) {
    const session = snapshot();
    const result = await AsyncStorage.getItem(`${key}:${session.owner}`);
    check(session);
    return result;
  },
  async setItem(key: string, value: string) {
    const session = snapshot();
    const storageKey = `${key}:${session.owner}`;
    await AsyncStorage.setItem(storageKey, value);
    if (session.owner !== owner || session.epoch !== epoch) {
      await AsyncStorage.removeItem(storageKey);
      throw new Error('Account changed; offline write discarded');
    }
  },
  async multiRemove(keys: string[]) {
    const session = snapshot();
    await AsyncStorage.multiRemove(keys.map(key => `${key}:${session.owner}`));
  },
};
