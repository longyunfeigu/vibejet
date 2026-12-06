import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios';
import fc from 'fast-check';
import { createElement, StrictMode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { apiClient } from '@/lib/apiClient';
import { clearSession, getSession, setSession, type Session } from '@/lib/authStore';
import { queryClient } from '@/lib/queryClient';
import { routeTree } from '@/routeTree.gen';

// 属性测试与不变量证明：首页（features/home + components/layout）上用户实际看到的东西。
//
// 整个应用按 main.tsx 的方式挂起来——真实路由树、真实 apiClient、真实 authStore、真实的 queryClient 单例
// （登出时 authStore 清的就是它）——只有网络是假的：一个按账号表应答的假后端。种子固定，结果可复现。

const SEED = 20261205;
// 平时每个测试都在 1 秒内跑完；机器很忙（别的套件并行）时也不该因为默认的 5 秒超时误报
vi.setConfig({ testTimeout: 30_000 });

interface Account {
  username: string;
  password: string;
  fullName: string | null;
}

const emailOf = (account: Account) => `${account.username}@example.com`;

type Fault = number | 'network';

/** 假后端：/auth/login 按账号表发 token，/auth/me 按 Bearer 找人；两个接口和刷新接口都可以注入故障。 */
class Backend {
  readonly accounts: Account[];
  /** /auth/me 的故障。null = 正常；401 = access token 过期 */
  meFault: Fault | null = null;
  meFaultMessage = '服务暂时不可用';
  /** 故障信封里的 error.type（后端的业务异常都带，如账号停用是 UserInactive）。null = 不带 error */
  meFaultType: string | null = null;
  /** /auth/refresh 的回应（这里只用得到各种失败） */
  refreshFault: Fault | 'not-json' = 503;
  /** 每个 /auth/me 请求带的 Authorization 头 */
  readonly meRequests: unknown[] = [];

  constructor(accounts: Account[]) {
    this.accounts = accounts;
    apiClient.defaults.adapter = (config) => this.answer(config);
    vi.stubGlobal('fetch', () => this.answerRefresh());
  }

  sessionOf(account: Account): Session {
    return {
      accessToken: `access.${account.username}`,
      refreshToken: `refresh.${account.username}`,
    };
  }

  private async answer(config: InternalAxiosRequestConfig) {
    const ok = (data: unknown) => ({
      data: { code: 0, message: 'ok', data },
      status: 200,
      statusText: 'OK',
      headers: new AxiosHeaders(),
      config,
    });
    const refuse = (status: number, message: string, errorType: string | null = null) => {
      const response = {
        data: {
          code: status,
          message,
          data: null,
          ...(errorType !== null && { error: { type: errorType } }),
        },
        status,
        statusText: '',
        headers: new AxiosHeaders(),
        config,
      };
      return new AxiosError(message, AxiosError.ERR_BAD_RESPONSE, config, null, response);
    };

    if (config.url === '/auth/login') {
      const typed = JSON.parse(String(config.data)) as { username: string; password: string };
      const account = this.accounts.find(
        (candidate) =>
          candidate.username === typed.username && candidate.password === typed.password,
      );
      if (!account) throw refuse(401, '用户名或密码错误');
      const session = this.sessionOf(account);
      return ok({
        access_token: session.accessToken,
        refresh_token: session.refreshToken,
        token_type: 'bearer',
        expires_in: 1800,
      });
    }

    const bearer: unknown = config.headers.get('Authorization');
    this.meRequests.push(bearer);
    if (this.meFault === 'network')
      throw new AxiosError('Network Error', AxiosError.ERR_NETWORK, config);
    if (this.meFault !== null) throw refuse(this.meFault, this.meFaultMessage, this.meFaultType);
    const account = this.accounts.find(
      (candidate) => bearer === `Bearer ${this.sessionOf(candidate).accessToken}`,
    );
    if (!account) throw refuse(401, 'Not authenticated');
    return ok({
      id: this.accounts.indexOf(account) + 1,
      username: account.username,
      email: emailOf(account),
      full_name: account.fullName,
      is_active: true,
      is_superuser: false,
    });
  }

  private async answerRefresh(): Promise<Response> {
    if (this.refreshFault === 'network') throw new TypeError('Failed to fetch');
    if (this.refreshFault === 'not-json') return new Response('<html>bad gateway</html>');
    return new Response(null, { status: this.refreshFault });
  }
}

function openApp(url: string) {
  const router = createRouter({
    routeTree,
    history: createMemoryHistory({ initialEntries: [url] }),
  });
  const view = render(
    createElement(
      StrictMode,
      null,
      createElement(
        QueryClientProvider,
        { client: queryClient },
        createElement(RouterProvider, { router }),
      ),
    ),
  );
  return { view, path: () => router.state.location.pathname };
}

const h1 = () => document.querySelector('h1')?.textContent ?? null;
const buttons = () => [...document.querySelectorAll('button')].map((button) => button.textContent);
/** 页头里的名字：紧挨在邮箱上面的那一行 */
const headerName = (account: Account) =>
  screen.getByText(emailOf(account)).previousElementSibling?.textContent;

function click(label: string): void {
  const button = [...document.querySelectorAll('button')].find(
    (candidate) => candidate.textContent === label,
  );
  if (!button) throw new Error(`页面上没有"${label}"按钮，只有：${buttons().join(' / ')}`);
  fireEvent.click(button);
}

/**
 * 一拍一拍地等页面到达某个状态。每一拍都包在 act 里：React 在 act 之外会把 Suspense 的切换节流 300ms，
 * 属性测试跑几十上百遍等不起（RTL 的 findBy* / waitFor 正是在 act 之外轮询）。
 */
async function until(reached: () => boolean, what: string): Promise<void> {
  for (let beat = 0; beat < 60; beat += 1) {
    if (reached()) return;
    await act(() => new Promise<void>((resolve) => setTimeout(resolve, 1)));
  }
  throw new Error(`等不到：${what}（此刻 h1=${String(h1())}，按钮=${buttons().join(' / ')}）`);
}

const productionDefaults = queryClient.getDefaultOptions();

beforeEach(() => {
  clearSession();
  // 用的是生产的 queryClient 单例，只把"失败后隔 1 秒再试"的间隔调成 0；重试次数、staleTime 等保持生产值
  queryClient.setDefaultOptions({ queries: { ...productionDefaults.queries, retryDelay: 0 } });
  // jsdom 没实现 scrollTo，路由每次导航都会调它
  vi.spyOn(window, 'scrollTo').mockImplementation(() => undefined);
});

afterEach(() => {
  clearSession();
  queryClient.clear();
  queryClient.setDefaultOptions(productionDefaults);
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  apiClient.defaults.adapter = undefined;
});

/** 首页加载失败时，React 和路由会把错误边界接住的错误打到控制台。那是预期内的输出，别让它刷屏。 */
function muteBoundaryLogs(): void {
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
  vi.spyOn(console, 'warn').mockImplementation(() => undefined);
}

/** 打开应用、跑一段剧情、无论成败都卸载、登出并清空缓存（免得一次失败把下一次运行也带歪） */
async function withApp(
  url: string,
  story: (app: ReturnType<typeof openApp>) => Promise<void>,
): Promise<void> {
  const app = openApp(url);
  try {
    await story(app);
  } finally {
    app.view.unmount();
    clearSession();
    queryClient.clear();
  }
}

// 与后端 RegisterRequestDTO 的 username 规则一致：^[a-zA-Z0-9_.-]+$，3–50 个字符
const usernameArb = fc.stringMatching(/^[a-zA-Z0-9_.-]{3,16}$/);
const personNameArb = fc.stringMatching(/^[A-Z][a-z]{1,8} [A-Z][a-z]{1,8}$/);
const accountArb: fc.Arbitrary<Account> = fc.record({
  username: usernameArb,
  // 密码是任意非空字符串（一半带首尾空格）：表单必须原样提交，假后端按逐字相等校验
  password: fc
    .tuple(fc.string({ unit: 'grapheme', minLength: 1, maxLength: 16 }), fc.constantFrom('', ' '))
    .map(([password, edge]) => edge + password + edge),
  fullName: fc.option(personNameArb, { nil: null }),
});

describe('已修复的 bug → 属性', () => {
  // bug 4063c0e: 登出不清 React Query 缓存（且 main.tsx 自建了另一个 QueryClient），换账号后 staleTime 内首页仍显示上一个人的资料
  it('任意几个账号按任意顺序先后在同一个浏览器登录：首页只显示当前登录者，他的资料是用他自己的 token 现取的', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.uniqueArray(accountArb, {
          minLength: 2,
          maxLength: 3,
          selector: (account) => account.username,
        }),
        fc.array(fc.nat(), { minLength: 2, maxLength: 4 }),
        async (accounts, order) => {
          const backend = new Backend(accounts);
          // 未登录打开首页 → 守卫送到登录页
          await withApp('/', async () => {
            for (const pick of order) {
              const account = accounts[pick % accounts.length];
              const displayName = account.fullName ?? account.username;
              await until(() => screen.queryByLabelText('密码') !== null, '登录表单');
              fireEvent.change(screen.getByLabelText('用户名或邮箱'), {
                target: { value: account.username },
              });
              fireEvent.change(screen.getByLabelText('密码'), {
                target: { value: account.password },
              });
              const before = backend.meRequests.length;
              click('登录');
              await until(() => h1()?.startsWith('你好') === true, `${account.username} 的首页`);

              expect(h1()).toBe(`你好，${displayName}`);
              expect(headerName(account)).toBe(displayName);
              const fetched = backend.meRequests.slice(before);
              expect(fetched.length).toBeGreaterThan(0);
              expect(new Set(fetched)).toEqual(
                new Set([`Bearer ${backend.sessionOf(account).accessToken}`]),
              );

              click('退出');
            }
          });
        },
      ),
      { seed: SEED, numRuns: 12 },
    );
  });

  // bug 30ae66f: 首页加载失败一律显示"会话已失效"并只给重新登录——哪怕只是网络抖动 / 5xx / 限流、会话其实还在
  // invariant [TESTED]: 错误页给"重新登录"当且仅当会话真的被结束了（refresh token 被后端以 401/403 拒绝）；
  //   其余失败给"重试"，会话原封不动；之后用户走哪条路都走得通：
  //   后端恢复后点重试 → 进首页（不是重放上一次的错误）；没恢复就点重试 → 回到同一个错误页，仍不登出；点退出 → 登出并回登录页
  it('首页加载失败的任意原因 × 用户接下来的每种动作：只有会话真被后端拒绝才要求重新登录，其余给重试且不登出', async () => {
    const alice: Account = {
      username: 'alice',
      password: 'irrelevant',
      fullName: 'Alice Liddell',
    };
    const httpFaultArb = fc.integer({ min: 400, max: 599 });
    const failureArb = fc.oneof(
      // /auth/me 自己失败（401 以外的任何 4xx/5xx、断网）
      fc.record({
        me: fc.oneof(
          httpFaultArb.filter((status) => status !== 401),
          fc.constant<Fault>('network'),
        ),
        refresh: fc.constant<Backend['refreshFault']>(503),
      }),
      // access token 过期（401），随后的刷新以各种方式失败
      fc.record({
        me: fc.constant<Fault>(401),
        refresh: fc.oneof(
          httpFaultArb,
          fc.constantFrom<Backend['refreshFault']>(401, 403, 'network', 'not-json'),
        ),
      }),
    );
    const NEXT_MOVES = ['后端恢复后点重试', '后端没恢复就点重试', '点退出登录'] as const;
    muteBoundaryLogs();

    await fc.assert(
      fc.asyncProperty(failureArb, fc.constantFrom(...NEXT_MOVES), async (failure, nextMove) => {
        const backend = new Backend([alice]);
        const session = backend.sessionOf(alice);
        setSession(session);
        backend.meFault = failure.me;
        backend.refreshFault = failure.refresh;

        await withApp('/', async (app) => {
          await until(() => h1() !== null, '错误页');

          const sessionEnded =
            failure.me === 401 && (failure.refresh === 401 || failure.refresh === 403);
          if (sessionEnded) {
            expect(h1()).toBe('会话已失效');
            expect(buttons()).toEqual(['重新登录']);
            expect(getSession()).toBeNull();
            click('重新登录');
            await until(() => app.path() === '/login', '登录页');
            expect(getSession()).toBeNull();
            return;
          }
          expect(h1()).toBe('暂时无法加载');
          expect(buttons()).toEqual(['重试', '退出登录']);
          expect(getSession()).toBe(session);

          if (nextMove === '点退出登录') {
            click('退出登录');
            await until(() => app.path() === '/login', '登录页');
            expect(getSession()).toBeNull();
            return;
          }
          if (nextMove === '后端恢复后点重试') backend.meFault = null;
          const before = backend.meRequests.length;
          click('重试');
          await until(
            () =>
              backend.meRequests.length > before && queryClient.isFetching() === 0 && h1() !== null,
            '重试之后的页面',
          );
          expect(h1()).toBe(
            nextMove === '后端恢复后点重试' ? `你好，${alice.fullName}` : '暂时无法加载',
          );
          expect(getSession()).toBe(session);
        });
      }),
      { seed: SEED, numRuns: 40 },
    );
  });

  // bug 30ae66f: 显示名用 `??` 回落，full_name 是空串时名字是空的（页头名字、头像首字、问候语全空）
  // invariant [TESTED]: 页头与问候语是同一个名字（两处各算了一遍）：有 full_name 用它，没有（null 或空串）用用户名
  it('任意用户资料：页头和问候语显示同一个名字——有 full_name 用它，null 或空串时用用户名', async () => {
    const fullNameArb = fc.oneof(
      fc.constantFrom(null, ''),
      fc
        .string({ unit: 'grapheme', minLength: 1, maxLength: 24 })
        .filter((name) => name.trim() !== ''),
    );
    await fc.assert(
      fc.asyncProperty(usernameArb, fullNameArb, async (username, fullName) => {
        const account: Account = { username, password: 'irrelevant', fullName };
        const backend = new Backend([account]);
        setSession(backend.sessionOf(account));

        await withApp('/', async () => {
          await until(() => h1() !== null, '首页');

          const expected = fullName === null || fullName === '' ? username : fullName;
          expect(h1()).toBe(`你好，${expected}`);
          expect(headerName(account)).toBe(expected);
        });
      }),
      { seed: SEED, numRuns: 40 },
    );
  });
});

describe('不变量', () => {
  /** 以某个账号的身份打开首页，等它出结果 */
  async function homeOf(
    account: Account,
    check: (app: ReturnType<typeof openApp>) => void | Promise<void>,
    prepare?: (backend: Backend) => void,
  ): Promise<void> {
    const backend = new Backend([account]);
    prepare?.(backend);
    setSession(backend.sessionOf(account));
    await withApp('/', async (app) => {
      await until(() => h1() !== null, '首页');
      await check(app);
    });
  }

  /** 页头头像里的那个字：名字和邮箱那一栏左边的圆 */
  const avatarInitial = (account: Account) =>
    screen.getByText(emailOf(account)).parentElement?.previousElementSibling?.textContent;

  // invariant [TESTED]: 显示名永不为空白
  // full_name 只有空白时和没填一样，回落到用户名。后端注册接口对 full_name 不裁剪、不校验内容，这样的值存得进去
  it.each([' ', '   ', '\t', '　', '  \n'])(
    'full_name 只有空白（%j）：页头名字、问候语、头像首字都回落到用户名',
    async (fullName) => {
      const account: Account = { username: 'alice', password: 'irrelevant', fullName };

      await homeOf(account, () => {
        expect(headerName(account)?.trim()).not.toBe('');
        expect(headerName(account)).toBe('alice');
        expect(h1()).toBe('你好，alice');
        expect(avatarInitial(account)).toBe('A');
      });
    },
  );

  // invariant [TESTED]: 页面上不出现"半个字符"
  // 头像首字按整个字符（码点）取，不按 UTF-16 码元切；名字前面有空格时取第一个看得见的字
  it.each([
    { fullName: '𠮷田太郎', initial: '𠮷' },
    { fullName: '😀 Bob', initial: '😀' },
    { fullName: ' bob', initial: 'B' },
  ])(
    '名字是"$fullName"（以 BMP 之外的字符或空格开头）：头像首字是完整的 $initial，页面上没有半个代理对',
    async ({ fullName, initial }) => {
      const account: Account = { username: 'yoshida', password: 'irrelevant', fullName };

      await homeOf(account, () => {
        expect(document.body.textContent).not.toMatch(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/);
        expect(document.body.textContent).not.toMatch(/(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/);
        expect(avatarInitial(account)).toBe(initial);
      });
    },
  );

  // invariant [TESTED]: "暂时不可用，请稍后重试"只用于重试有可能好的失败
  // 账号被停用时后端对 /auth/me 回 403、信封里 error.type 是 UserInactive：重试不会好。错误页单独说明，只给退出，不自动登出
  it('账号被停用（/auth/me 回 403 UserInactive）：错误页说账号已停用，不说"稍后重试"、不给重试；点退出才登出', async () => {
    const account: Account = { username: 'alice', password: 'irrelevant', fullName: null };
    muteBoundaryLogs();

    await homeOf(
      account,
      async (app) => {
        expect(document.body.textContent).not.toContain('网络或服务暂时不可用');
        expect(h1()).toBe('账号已停用');
        expect(buttons()).toEqual(['退出登录']);
        expect(getSession()).not.toBeNull();

        click('退出登录');
        await until(() => app.path() === '/login', '登录页');
        expect(getSession()).toBeNull();
      },
      (backend) => {
        backend.meFault = 403;
        backend.meFaultMessage = 'User account is inactive';
        backend.meFaultType = 'UserInactive';
      },
    );
  });

  // 只有后端说了"账号停用"才算：别的 403（网关拦截、别的业务错误）仍然按暂时性失败处理，给重试
  it.each([null, 'HTTPError', 'PermissionDenied'])(
    '/auth/me 回 403 但 error.type 是 %j：仍然显示"暂时无法加载"并给重试',
    async (errorType) => {
      const account: Account = { username: 'alice', password: 'irrelevant', fullName: null };
      muteBoundaryLogs();

      await homeOf(
        account,
        () => {
          expect(h1()).toBe('暂时无法加载');
          expect(buttons()).toEqual(['重试', '退出登录']);
        },
        (backend) => {
          backend.meFault = 403;
          backend.meFaultType = errorType;
        },
      );
    },
  );
});
