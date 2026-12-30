import React, { useState } from 'react';
import { View, Text, TextInput, TouchableOpacity, StyleSheet } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { useRouter } from 'expo-router';
import { useAuth } from '../contexts/AuthContext';
import CredentialStorage from '../services/CredentialStorage';
import { useTheme } from '../hooks/useTheme';

export default function VerifyTwoFactor() {
  const [code, setCode] = useState('');
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const { acceptSession } = useAuth();
  const { colors } = useTheme();
  const router = useRouter();
  const verify = async () => {
    setBusy(true); setMessage('');
    try {
      const pending = await CredentialStorage.getItem('@DocScanPro:2faToken');
      if (!pending) throw new Error('Your sign-in challenge expired. Sign in again.');
      const response = await fetch(`${process.env.EXPO_PUBLIC_BACKEND_URL ?? ''}/api/auth/login/2fa`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ user_id: pending, code }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Verification failed');
      await acceptSession(data);
      await CredentialStorage.removeItem('@DocScanPro:2faToken');
      router.replace('/(tabs)/dashboard');
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Verification failed'); }
    finally { setBusy(false); }
  };
  return <SafeAreaView style={{ flex: 1, backgroundColor: colors.background }}><View style={styles.content}>
    <Text style={{ color: colors.textPrimary, fontSize: 26, fontWeight: '700' }}>Verify your sign-in</Text>
    <Text style={{ color: colors.textSecondary }}>Enter the six-digit code from your authenticator app. This challenge expires after ten minutes.</Text>
    <TextInput accessibilityLabel="Authenticator code" value={code} onChangeText={setCode} keyboardType="number-pad" maxLength={6} style={[styles.input, { color: colors.textPrimary }]} />
    <TouchableOpacity accessibilityRole="button" disabled={busy || !/^\d{6}$/.test(code)} onPress={verify} style={styles.button}><Text style={{ color: '#FFF' }}>{busy ? 'Verifying…' : 'Verify'}</Text></TouchableOpacity>
    <Text accessibilityLiveRegion="polite" style={{ color: colors.error }}>{message}</Text>
    <TouchableOpacity onPress={() => router.replace('/auth')}><Text style={{ color: colors.primary }}>Back to sign in</Text></TouchableOpacity>
  </View></SafeAreaView>;
}
const styles = StyleSheet.create({ content: { padding: 24, gap: 20, maxWidth: 480, width: '100%', alignSelf: 'center' }, input: { borderWidth: 1, borderColor: '#94A3B8', padding: 16, borderRadius: 10 }, button: { padding: 16, borderRadius: 10, backgroundColor: '#2563EB', alignItems: 'center' } });
