import axios from 'axios';

export function extractAuthErrorMessage(err: unknown, fallback = '操作失败，请稍后重试'): string {
  if (axios.isAxiosError<{ message?: string }>(err)) {
    return err.response?.data?.message ?? fallback;
  }
  return fallback;
}

/**
 * 账号被停用：后端回 403，信封里 error.type 是 UserInactive
 * （backend/domain/common/exceptions.py 的 UserInactiveException）。
 * 只看 403 不够——网关、WAF 也会回 403，那些和账号无关。
 */
export function isAccountDeactivated(err: unknown): boolean {
  return (
    axios.isAxiosError<{ error?: { type?: unknown } | null } | null>(err) &&
    err.response?.status === 403 &&
    err.response.data?.error?.type === 'UserInactive'
  );
}
