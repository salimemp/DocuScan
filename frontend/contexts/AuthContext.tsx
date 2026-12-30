import AccountStorage from '../services/AccountStorage';
import { clearDocumentUnlocks } from '../utils/apiTransport';
import offlineSync from '../services/OfflineSyncService';
import React, { createContext, useContext, useState, useEffect, useCallback, ReactNode, useRef } from 'react';
import AsyncStorage from '../services/CredentialStorage';
import { Platform } from 'react-native';
import { getErrorMessage } from '../utils/errorHelpers';

const BACKEND_URL = process.env.EXPO_PUBLIC_BACKEND_URL ?? '';
const AUTH_TOKEN_KEY = '@DocScanPro:authToken';
const REFRESH_TOKEN_KEY = '@DocScanPro:refreshToken';
const USER_KEY = '@DocScanPro:user';

export interface User {
  user_id: string;
  email: string;
  name: string;
  picture?: string;
  email_verified: boolean;
  two_factor_enabled: boolean;
  passkey_enabled: boolean;
  subscription_tier?: string;
  created_at: string;
}

interface AuthContextType {
  user: User | null;
  isLoading: boolean;
  isAuthenticated: boolean;
  accessToken: string | null;
  login: (email: string, password: string) => Promise<{ success: boolean; requires_2fa?: boolean; error?: string }>;
  register: (email: string, password: string, name: string, turnstileToken?: string) => Promise<{ success: boolean; error?: string }>;
  logout: () => Promise<void>;
  acceptSession: (session: { access_token: string; refresh_token?: string; user: User }) => Promise<void>;
  refreshUser: () => Promise<void>;
  updateUser: (updates: Partial<User>) => void;
}

const AuthContext = createContext<AuthContextType | undefined>(undefined);

export const useAuth = () => {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
};

interface AuthProviderProps {
  children: ReactNode;
}

export const AuthProvider: React.FC<AuthProviderProps> = ({ children }) => {
  const [user, setUser] = useState<User | null>(null);
  const [accessToken, setAccessToken] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  
  // Track mounted state to prevent memory leaks
  const isMountedRef = useRef(true);

  useEffect(() => {
    isMountedRef.current = true;
    loadStoredAuth();
    
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  const loadStoredAuth = async () => {
    try {
      const [token, userStr] = await Promise.all([
        AsyncStorage.getItem(AUTH_TOKEN_KEY),
        AsyncStorage.getItem(USER_KEY),
      ]);

      if (token && userStr) {
        if (isMountedRef.current) {
          setAccessToken(token);
          // Restore UI identity only after the server validates this session.
        }
        
        // Verify token is still valid
        const res = await fetch(`${BACKEND_URL}/api/auth/me`, {
          headers: { Authorization: `Bearer ${token}` },
        });
        
        if (res.ok) {
          const userData = await res.json();
          if (isMountedRef.current) {
            setUser(userData);
          }
          AccountStorage.bindOwner(userData.user_id);
          await AsyncStorage.setItem(USER_KEY, JSON.stringify(userData));
        } else {
          // Token invalid, try refresh
          await tryRefreshToken();
        }
      } else {
        await tryRefreshToken();
      }
    } catch (e) {
      console.log('Error loading auth:', e);
    } finally {
      if (isMountedRef.current) {
        setIsLoading(false);
      }
    }
  };

  const tryRefreshToken = async () => {
    try {
      const refreshToken = await AsyncStorage.getItem(REFRESH_TOKEN_KEY);
      if (!refreshToken && Platform.OS !== 'web') {
        await clearAuth();
        return;
      }

      const res = await fetch(`${BACKEND_URL}/api/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: refreshToken }),
      });

      if (res.ok) {
        const data = await res.json();
        await saveAuth(data.access_token, data.refresh_token);
        const me = await fetch(BACKEND_URL + '/api/auth/me', { headers: { Authorization: 'Bearer ' + data.access_token } });
        if (!me.ok) throw new Error('Unable to restore session');
        const restored = await me.json();
        AccountStorage.bindOwner(restored.user_id);
        setUser(restored);
        await AsyncStorage.setItem(USER_KEY, JSON.stringify(restored));
      } else {
        await clearAuth();
      }
    } catch (e) {
      await clearAuth();
    }
  };

  const saveAuth = async (token: string, refresh: string) => {
    setAccessToken(token);
    await AsyncStorage.setItem(AUTH_TOKEN_KEY, token);
    await AsyncStorage.setItem(REFRESH_TOKEN_KEY, refresh);
  };

  const acceptSession = async (session: { access_token: string; refresh_token?: string; user: User }) => {
    if (!session.access_token || !session.user?.user_id) throw new Error('Invalid session');
    await saveAuth(session.access_token, session.refresh_token ?? '');
    AccountStorage.bindOwner(session.user.user_id);
    setUser(session.user);
    await AsyncStorage.setItem(USER_KEY, JSON.stringify(session.user));
  };

  const clearAuth = async () => {
    await offlineSync.clearOfflineData().catch(() => undefined);
    AccountStorage.bindOwner(null);
    clearDocumentUnlocks();
    setUser(null);
    setAccessToken(null);
    await AsyncStorage.multiRemove([AUTH_TOKEN_KEY, REFRESH_TOKEN_KEY, USER_KEY, '@DocScanPro:2faToken']);
  };

  const login = async (email: string, password: string): Promise<{ success: boolean; requires_2fa?: boolean; error?: string }> => {
    try {
      const res = await fetch(`${BACKEND_URL}/api/auth/login`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email, password }),
      });

      const data = await res.json();

      if (!res.ok) {
        return { success: false, error: data.detail || 'Login failed' };
      }

      if (data.requires_2fa) {
        // Store temp token for 2FA
        await AsyncStorage.setItem('@DocScanPro:2faToken', data.access_token);
        return { success: true, requires_2fa: true };
      }

      await saveAuth(data.access_token, data.refresh_token);
      AccountStorage.bindOwner(data.user.user_id);
      setUser(data.user);
      await AsyncStorage.setItem(USER_KEY, JSON.stringify(data.user));

      return { success: true };
    } catch (e: unknown) {
      return { success: false, error: getErrorMessage(e) || 'Network error' };
    }
  };

  const register = async (email: string, password: string, name: string, turnstileToken?: string): Promise<{ success: boolean; error?: string }> => {
    try {
      const body: Record<string, string> = { email, password, name };
      if (turnstileToken) {
        body.turnstile_token = turnstileToken;
      }
      
      const res = await fetch(`${BACKEND_URL}/api/auth/register`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });

      const data = await res.json();

      if (!res.ok) {
        return { success: false, error: data.detail || 'Registration failed' };
      }

      await saveAuth(data.access_token, data.refresh_token);
      AccountStorage.bindOwner(data.user.user_id);
      setUser(data.user);
      await AsyncStorage.setItem(USER_KEY, JSON.stringify(data.user));

      return { success: true };
    } catch (e: unknown) {
      return { success: false, error: getErrorMessage(e) || 'Network error' };
    }
  };

  const logout = async () => {
    try {
      if (accessToken) {
        await fetch(`${BACKEND_URL}/api/auth/logout`, {
          method: 'POST',
          headers: { Authorization: `Bearer ${accessToken}` },
        });
      }
    } catch (e) {
      // Ignore errors
    }
    await clearAuth();
  };

  const refreshUser = useCallback(async () => {
    if (!accessToken) return;
    
    try {
      const res = await fetch(`${BACKEND_URL}/api/auth/me`, {
        headers: { Authorization: `Bearer ${accessToken}` },
      });
      
      if (res.ok) {
        const userData = await res.json();
        setUser(userData);
        await AsyncStorage.setItem(USER_KEY, JSON.stringify(userData));
      }
    } catch (e) {
      console.log('Error refreshing user:', e);
    }
  }, [accessToken]);

  const updateUser = (updates: Partial<User>) => {
    if (user) {
      const updated = { ...user, ...updates };
      setUser(updated);
      AsyncStorage.setItem(USER_KEY, JSON.stringify(updated));
    }
  };

  return (
    <AuthContext.Provider
      value={{
        user,
        isLoading,
        isAuthenticated: !!user,
        accessToken,
        login,
        register,
        logout,
        refreshUser,
        acceptSession,
        updateUser,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
};

export default AuthContext;

