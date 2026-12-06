import { queryClient } from '@/lib/queryClient';

const STORAGE_KEY = 'vibejet.session';

export interface Session {
  accessToken: string;
  refreshToken: string;
}

const listeners = new Set<() => void>();

function readFromStorage(): Session | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<Session>;
    if (typeof parsed.accessToken === 'string' && typeof parsed.refreshToken === 'string') {
      return { accessToken: parsed.accessToken, refreshToken: parsed.refreshToken };
    }
    return null;
  } catch {
    return null;
  }
}

// 模块级单一引用：仅在 set/renew/clear 时变更，保证 useSyncExternalStore 的快照引用稳定。
let currentSession: Session | null = readFromStorage();

// 登录序号：每登录一次加一；同一次登录里刷新 token 不变。apiClient 发请求时记下它，
// 回包时序号变了，就知道这个请求是上一次登录发的（见 apiClient 对旧 401 的处理）。
// 只放内存：页面一刷新，在途的请求也就没了。
let loginSerial = 0;

function emit() {
  for (const listener of listeners) listener();
}

export function getSession(): Session | null {
  return currentSession;
}

export function getLoginSerial(): number {
  return loginSerial;
}

function store(session: Session): void {
  currentSession = session;
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(session));
  } catch {
    // 持久化失败(如隐私模式禁用 storage)不应阻断登录，内存态已更新。
  }
  emit();
}

/** 登录：开始一次新的登录（哪怕还是同一个账号）。 */
export function setSession(session: Session): void {
  loginSerial += 1;
  store(session);
}

/** 同一次登录里换上刷新得到的新 token。只给 apiClient 的刷新用；登录一律走 setSession。 */
export function renewSession(session: Session): void {
  store(session);
}

export function clearSession(): void {
  currentSession = null;
  try {
    localStorage.removeItem(STORAGE_KEY);
  } catch {
    // ignore
  }
  // 清空 React Query 缓存：否则换用户重新登录后，上一用户的 profile 仍可能在 staleTime 内被命中。
  queryClient.clear();
  emit();
}

export function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
