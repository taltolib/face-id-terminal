import React, { createContext, useContext, useState, useEffect } from 'react';
import { api } from '../api/client';

export interface User {
  id: string;
  username: string;
  name: string;
  role: 'superadmin' | 'admin' | 'viewer';
  /** null — barcha filiallar (superadmin) */
  branches?: string[] | null;
}

interface AuthContextType {
  user: User | null;
  loading: boolean;
  login: (token: string, userData: User) => void;
  logout: () => Promise<void>;
  isAdmin: boolean;
  isSuper: boolean;
  /** Botdan kirishda Telegram ID tizimda topilmasa — sabab */
  botError: string | null;
  /** Kompyuterdagi Telegram'dan ochilganda — brauzerda ochilgan havola */
  browserUrl: string | null;
}

const AuthContext = createContext<AuthContextType | undefined>(undefined);

/** Telegram Mini App'ga tayyorligini bildirish (telegram-web-app.js ni yuklamasdan) */
const tgPostEvent = (eventType: string, eventData: Record<string, unknown> = {}) => {
  const w = window as any;
  try {
    if (w.TelegramWebviewProxy?.postEvent) w.TelegramWebviewProxy.postEvent(eventType, JSON.stringify(eventData));
    else if (window.parent !== window) window.parent.postMessage(JSON.stringify({ eventType, eventData }), '*');
  } catch {
    /* Telegram tashqarisida */
  }
};

/**
 * Botdan kirish: Telegram ichida "#tgWebAppData=..." (imzolangan initData),
 * brauzerda esa bot bergan bir martalik "#login=<kalit>" havolasi. Parol kerak emas.
 */
const DESKTOP_PLATFORMS = ['tdesktop', 'macos', 'weba', 'webk', 'web', 'unigram'];

type BotLogin = { error?: string; browserUrl?: string };

const loginFromBot = async (): Promise<BotLogin> => {
  const hash = new URLSearchParams(window.location.hash.slice(1));
  const initData = hash.get('tgWebAppData');
  const linkToken = hash.get('login');
  if (initData) {
    tgPostEvent('web_app_ready');
    tgPostEvent('web_app_expand');
  }
  if (!initData && !linkToken) return {};
  // Kompyuterdagi Telegram (Desktop/macOS/Web): panel tashqi brauzerda ochiladi
  const platform = hash.get('tgWebAppPlatform') || '';
  if (initData && DESKTOP_PLATFORMS.includes(platform)) {
    try {
      const { data } = await api.post('/auth/browser-link', { init_data: initData });
      const url = `${window.location.origin}${window.location.pathname}#login=${data.token}`;
      history.replaceState(null, '', window.location.pathname);
      tgPostEvent('web_app_open_link', { url });
      return { browserUrl: url };
    } catch {
      /* ochib bo'lmasa — Telegram ichida davom etamiz */
    }
  }
  // Kalit tarixda/manzilda qolmasin
  history.replaceState(null, '', window.location.pathname);
  try {
    if (initData) await api.post('/auth/webapp', { init_data: initData });
    else await api.post('/auth/link', { token: linkToken });
    // Har kim o'z roli sahifasidan boshlaydi (avvalgi foydalanuvchi tanlagan filial qolmasin)
    try {
      localStorage.removeItem('davomat_branch');
    } catch {
      /* private rejim */
    }
    return {};
  } catch (e: any) {
    // Eski sessiya (boshqa foydalanuvchiniki bo'lishi mumkin) bilan davom etmaymiz
    await api.post('/auth/logout').catch(() => undefined);
    return { error: e.response?.data?.detail || 'Kirib bo\'lmadi' };
  }
};

export const AuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [botError, setBotError] = useState<string | null>(null);
  const [browserUrl, setBrowserUrl] = useState<string | null>(null);

  const fetchCurrentUser = async () => {
    try {
      const r = await loginFromBot();
      if (r.error || r.browserUrl) {
        setBotError(r.error ?? null);
        setBrowserUrl(r.browserUrl ?? null);
        setUser(null);
        return;
      }
      const res = await api.get('/auth/me');
      setUser(res.data);
    } catch {
      setUser(null);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchCurrentUser();

    const handleUnauthorized = () => {
      setUser(null);
    };
    window.addEventListener('auth:unauthorized', handleUnauthorized);
    return () => window.removeEventListener('auth:unauthorized', handleUnauthorized);
  }, []);

  const login = (token: string, userData: User) => {
    setUser(userData);
  };

  const logout = async () => {
    try {
      await api.post('/auth/logout');
    } catch (e) {
      console.error(e);
    }
    setUser(null);
  };

  return (
    <AuthContext.Provider
      value={{
        user,
        loading,
        login,
        logout,
        // Tahrirlash huquqi: superadmin va admin
        isAdmin: user?.role === 'admin' || user?.role === 'superadmin',
        // Adminlar, guruhlar, taqvim va sozlamalar — faqat superadmin
        isSuper: user?.role === 'superadmin',
        botError,
        browserUrl,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
};

export const useAuth = () => {
  const context = useContext(AuthContext);
  if (!context) throw new Error('useAuth must be used within AuthProvider');
  return context;
};
