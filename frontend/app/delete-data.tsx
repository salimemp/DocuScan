import React, { useEffect, useState } from 'react';
import { ActivityIndicator, ScrollView, StyleSheet, Text, TextInput, TouchableOpacity, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { useLocalSearchParams, useRouter, usePathname } from 'expo-router';
import { useAuth } from '../contexts/AuthContext';
import { useTheme } from '../hooks/useTheme';
import offlineSync from '../services/OfflineSyncService';

const backend = process.env.EXPO_PUBLIC_BACKEND_URL ?? '';
type Scope = 'document' | 'documents' | 'account';

export default function DeleteDataPage() {
  const { document_id, account } = useLocalSearchParams<{ document_id?: string; account?: string }>();
  const pathname = usePathname();
  const { user, accessToken, logout } = useAuth();
  const { colors } = useTheme();
  const router = useRouter();
  const [scope, setScope] = useState<Scope>(document_id ? 'document' : account || pathname === '/delete-account' ? 'account' : 'documents');
  const [code, setCode] = useState('');
  const [confirmation, setConfirmation] = useState('');
  const [sent, setSent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [job, setJob] = useState<{ job_id: string; receipt: string } | null>(null);
  const [finished, setFinished] = useState(false);

  const payload = { scope, document_id: scope === 'document' ? document_id : null };
  const api = async (path: string, body?: object, method = 'POST') => {
    const response = await fetch(`${backend}/api${path}`, {
      method, headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${accessToken}` },
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Request could not be completed');
    return data;
  };

  useEffect(() => {
    if (!job || finished) return;
    let active = true;
    const timer = setInterval(async () => {
      try {
        const response = await fetch(`${backend}/api/privacy/deletions/${job.job_id}`, { headers: { 'X-Deletion-Receipt': job.receipt } });
        if (!response.ok) throw new Error('Unable to check deletion status');
        const status = await response.json();
        if (!active) return;
        if (status.status === 'completed') {
          setFinished(true);
          setMessage(scope === 'account' ? 'Your account and active application data have been deleted.' : 'The selected documents have been deleted.');
          if (scope === 'account') await logout();
          else if (scope === 'documents') await offlineSync.clearOfflineData();
          else if (document_id) await offlineSync.removeConfirmedDeletedDocument(document_id);
        } else if (status.status === 'retry') {
          setMessage('Deletion is still pending. A storage or billing service could not be reached; the request will retry.');
        }
      } catch (error) { if (active) setMessage(error instanceof Error ? error.message : 'Unable to check status'); }
    }, 2500);
    return () => { active = false; clearInterval(timer); };
  }, [job, finished, scope, logout]);

  const sendCode = async () => {
    setBusy(true); setMessage('');
    try { await api('/privacy/deletion-challenge', payload); setSent(true); setMessage('An eight-digit confirmation code was sent to your account email. It expires in ten minutes.'); }
    catch (error) { setMessage(error instanceof Error ? error.message : 'Could not send code'); }
    finally { setBusy(false); }
  };

  const submit = async () => {
    setBusy(true); setMessage('');
    try {
      const body = { ...payload, code, confirmation };
      const result = scope === 'document'
        ? await api(`/documents/${encodeURIComponent(document_id!)}`, body, 'DELETE')
        : await api('/privacy/delete-data', body);
      setJob(result); setMessage('Deletion requested. Keep this page open to see completion.');
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Deletion could not be requested'); }
    finally { setBusy(false); }
  };

  const button = (title: string, action: () => void, disabled = false) => (
    <TouchableOpacity accessibilityRole="button" disabled={disabled} onPress={action} style={[styles.button, { opacity: disabled ? 0.45 : 1 }]}>
      <Text style={styles.buttonText}>{title}</Text>
    </TouchableOpacity>
  );

  return <SafeAreaView style={{ flex: 1, backgroundColor: colors.background }}>
    <ScrollView contentContainerStyle={styles.container}>
      <Text style={[styles.title, { color: colors.textPrimary }]}>Your data, your control</Text>
      <Text style={{ color: colors.textPrimary }}>Delete a selected document, all your documents, or your entire account. Ownership is checked on the server. An email confirmation is required before deletion.</Text>
      {!user && !job ? <View>{button('Sign in to manage your data', () => router.push('/auth'))}</View> : <>
        {!document_id && !job && <View>
          {(['documents', 'account'] as Scope[]).map(value => <TouchableOpacity key={value} accessibilityRole="radio" accessibilityState={{ checked: scope === value }} onPress={() => { setScope(value); setSent(false); setCode(''); setConfirmation(''); }} style={styles.option}>
            <Text style={{ color: colors.textPrimary }}>{scope === value ? '● ' : '○ '}{value === 'documents' ? 'Delete all documents; keep my account' : 'Delete my account and application data'}</Text>
          </TouchableOpacity>)}
        </View>}
        <View style={styles.notice}>
          <Text style={{ color: '#7F1D1D' }}>This action cannot be undone. Account deletion removes your documents, saved contacts, signatures, sign-in credentials and active application records, and cancels billing at the provider before completion. Copies already exported or sent to others cannot be recalled. Provider records and backups may remain under the retention policy.</Text>
        </View>
        {!job && <>
          <Text style={{ color: colors.textPrimary }}>Verification is sent to {user?.email}.</Text>
          {button(sent ? 'Send a new confirmation code' : 'Confirm ownership by email', sendCode, busy)}
          {sent && <>
            <Text style={{ color: colors.textPrimary }}>Email confirmation code</Text>
            <TextInput accessibilityLabel="Email confirmation code" value={code} onChangeText={setCode} keyboardType="number-pad" maxLength={8} style={[styles.input, { color: colors.textPrimary }]} />
            <Text style={{ color: colors.textPrimary }}>Type DELETE to confirm permanent deletion</Text>
            <TextInput accessibilityLabel="Type DELETE to confirm" autoCapitalize="characters" value={confirmation} onChangeText={setConfirmation} style={[styles.input, { color: colors.textPrimary }]} />
            {button('Permanently delete', submit, busy || code.length !== 8 || confirmation !== 'DELETE')}
          </>}
        </>}
      </>}
      {busy && <ActivityIndicator />}
      {!!message && <Text accessibilityLiveRegion="polite" style={{ color: colors.textPrimary, marginVertical: 16 }}>{message}</Text>}
      {button(finished ? 'Done' : 'Back', () => router.replace(finished && scope === 'account' ? '/auth' : '/(tabs)/history'))}
    </ScrollView>
  </SafeAreaView>;
}

const styles = StyleSheet.create({
  container: { padding: 24, gap: 16, maxWidth: 640, width: '100%', alignSelf: 'center' },
  title: { fontSize: 28, fontWeight: '700' },
  button: { backgroundColor: '#B91C1C', borderRadius: 10, padding: 16, marginVertical: 8 },
  buttonText: { color: '#FFF', fontWeight: '600', textAlign: 'center' },
  input: { borderColor: '#94A3B8', borderWidth: 1, padding: 14, borderRadius: 8, marginVertical: 8 },
  option: { borderColor: '#94A3B8', borderWidth: 1, padding: 16, borderRadius: 10, marginVertical: 6 },
  notice: { padding: 16, backgroundColor: '#FEE2E2', borderRadius: 10 },
});
