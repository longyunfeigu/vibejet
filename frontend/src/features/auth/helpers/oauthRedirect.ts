import type { OAuthProviderConfig } from './oauthProviders';

const STATE_KEY = 'vibejet.oauth_state';

// state 是防 CSRF 的随机数，要用猜不到的随机源。
function randomNonce(): string {
  if (typeof crypto !== 'undefined') {
    if (typeof crypto.randomUUID === 'function') return crypto.randomUUID();
    // randomUUID 只在安全上下文（https / localhost）里有；http 部署时 getRandomValues 仍然可用。
    // 取 16 字节：和 UUID 一样长（UUID 里 122 位是随机的）。
    if (typeof crypto.getRandomValues === 'function') {
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
    }
  }
  // 连 crypto 都没有的环境：退到时间 + 随机串，至少每次不同。
  return `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

/** 发起授权：state = `{provider}:{nonce}` 存 sessionStorage，整页跳转到授权页。 */
export function startOAuthRedirect(config: OAuthProviderConfig): void {
  const state = `${config.provider}:${randomNonce()}`;
  sessionStorage.setItem(STATE_KEY, state);

  const url = new URL(config.authorizeUrl);
  url.searchParams.set('client_id', config.appId);
  url.searchParams.set('redirect_uri', config.redirectUri);
  url.searchParams.set('response_type', 'code');
  url.searchParams.set('state', state);
  window.location.assign(url.toString());
}

/** 取出并清空已存 state（单次使用，防重放）；回调页据此做 CSRF 校验。 */
export function takeStoredOAuthState(): string | null {
  const stored = sessionStorage.getItem(STATE_KEY);
  if (stored) sessionStorage.removeItem(STATE_KEY);
  return stored;
}
