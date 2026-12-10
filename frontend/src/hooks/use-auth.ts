/**
 * Auth Hook - Authentication utilities
 */

'use client';

import { useCallback, useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { useAuthStore } from '@/stores/auth-store';
import { refreshSession, SessionRefreshError } from '@/lib/session-refresh';
import { api, ApiError, OWNER_USER_ID, recordLogoutReason, setImmediateToken, setStoredToken, type LoginRequest, type RegisterRequest } from '@/lib/api-client';

function defaultHome(userId: string) {
  if (process.env.NEXT_PUBLIC_DEDICATED_SITE) return '/';
  return userId === OWNER_USER_ID ? '/chat' : '/collab';
}

/** Collect all collab guest tokens from localStorage */
function collectGuestTokens(): string[] {
  if (typeof window === 'undefined') return [];
  const tokens: string[] = [];
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i);
    if (key?.startsWith('collab-guest-token-')) {
      const val = localStorage.getItem(key);
      if (val) tokens.push(val);
    }
  }
  return tokens;
}

/** ログイン後に戻る先。同じサイトの中のパスだけ受ける（//evil.example や https://… へは飛ばさない） */
export function safeRedirect(value: string | null | undefined): string | null {
  if (!value || !value.startsWith('/') || value.startsWith('//') || value.startsWith('/\\') || value.startsWith('/login')) return null;
  return value;
}

export function useAuth() {
  const router = useRouter();
  const { user, token, isAuthenticated, isLoading, setUser, setToken, setLoading, logout: clearAuth } = useAuthStore();
  const [isLoggingOut, setIsLoggingOut] = useState(false);

  // Check authentication on mount
  useEffect(() => {
    const checkAuth = async () => {
      // If we have a stored token, try to use it
      if (token) {
        try {
          const userData = await api.auth.me();
          setUser(userData);
          return;
        } catch (error) {
          if (error instanceof ApiError && error.status === 401) {
            // The API client already attempted a shared cookie refresh.
            setUser(null);
            setToken(null);
          } else {
            // 401以外の失敗（サーバー再起動中・ネットワーク断・一時的な5xx）では
            // ログアウトしない。トークンが無効な時だけ上の401分岐でクリアされる。
            // ここでセッションを破棄すると、バックエンド再起動のたびに
            // ログイン画面へ蹴り出される（2026-09-02 実発生）。
            setLoading(false);
          }
        }
      } else {
        // 補強: zustand persist の復元前に走った可能性があるので、
        // localStorage の生トークンも確認してから未ログイン扱いにする。
        // （復元競合で保存済みセッションを破棄していた疑いへの対策）
        const raw = typeof window !== 'undefined' ? localStorage.getItem('done-token') : null;
        if (raw) {
          setToken(raw);
          return; // token が入ったので次のeffectで通常の検証が走る
        }
        // Cookies are shared across localhost ports; localStorage is not.
        try {
          await refreshSession(value => {
            setStoredToken(value);
            setImmediateToken(value);
            setToken(value);
          });
          setUser(await api.auth.me());
        } catch (error) {
          if (error instanceof SessionRefreshError && error.status === 401) setUser(null);
          setLoading(false);
        }
      }
    };

    // persist の復元（localStorage読み込み）が終わる前に判定しない
    const persistApi = (useAuthStore as unknown as {
      persist?: { hasHydrated?: () => boolean; onFinishHydration?: (fn: () => void) => () => void };
    }).persist;
    if (persistApi?.hasHydrated && !persistApi.hasHydrated()) {
      const unsub = persistApi.onFinishHydration?.(() => {
        if (useAuthStore.getState().isLoading) checkAuth();
      });
      return unsub;
    }

    if (isLoading) {
      checkAuth();
    }
  }, [isLoading, setUser, setToken, setLoading, token]);

  const login = useCallback(
    async (data: LoginRequest, redirect?: string | null) => {
      setLoading(true);
      try {
        const guestTokens = collectGuestTokens();
        const tokenResponse = await api.auth.login({ ...data, guest_tokens: guestTokens.length > 0 ? guestTokens : undefined });
        const newToken = tokenResponse.access_token;
        // Save token to localStorage and memory
        setStoredToken(newToken);
        setImmediateToken(newToken);
        setToken(newToken);
        const userData = await api.auth.me();
        setUser(userData);
        // ログインを求めた画面（開発室など）から来たらそこへ戻す。無ければ持ち主は /chat、ほかは /collab
        window.location.href = (userData.id === OWNER_USER_ID && safeRedirect(redirect)) || defaultHome(userData.id);
        return { success: true };
      } catch (error) {
        setLoading(false);
        setImmediateToken(null);
        setStoredToken(null);
        if (error instanceof ApiError) {
          // status を返して呼び出し側が「認証情報が違う(401)」と「サーバーに
          // 届かない(502/503等)」を表示し分けられるようにする。従来は全部
          // まとめて「認証情報が正しくない」と誤表示していた。
          return { success: false, error: error.data, status: error.status };
        }
        throw error;
      }
    },
    [setUser, setToken, setLoading]
  );

  const register = useCallback(
    async (data: RegisterRequest) => {
      setLoading(true);
      try {
        const guestTokens = collectGuestTokens();
        await api.auth.register({ ...data, guest_tokens: guestTokens.length > 0 ? guestTokens : undefined });
        // Auto-login after registration
        const tokenResponse = await api.auth.login({ email: data.email, password: data.password, guest_tokens: guestTokens.length > 0 ? guestTokens : undefined });
        const newToken = tokenResponse.access_token;
        // Save token to localStorage and memory
        setStoredToken(newToken);
        setImmediateToken(newToken);
        setToken(newToken);
        const userData = await api.auth.me();
        setUser(userData);
        window.location.href = defaultHome(userData.id);
        return { success: true };
      } catch (error) {
        setLoading(false);
        setImmediateToken(null);
        setStoredToken(null);
        if (error instanceof ApiError) {
          return { success: false, error: error.data };
        }
        throw error;
      }
    },
    [setUser, setToken, setLoading]
  );

  const logout = useCallback(async () => {
    setIsLoggingOut(true);
    // Clear auth state locally
    setStoredToken(null);
    setImmediateToken(null);
    clearAuth();
    setIsLoggingOut(false);
    router.push('/login');
  }, [clearAuth, router]);

  return {
    user,
    token,
    isAuthenticated,
    isLoading,
    isLoggingOut,
    login,
    register,
    logout,
  };
}
