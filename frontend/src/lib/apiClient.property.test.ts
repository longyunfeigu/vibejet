import axios, {
  AxiosError,
  AxiosHeaders,
  type AxiosAdapter,
  type AxiosResponse,
  type InternalAxiosRequestConfig,
} from 'axios';
import fc from 'fast-check';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { apiClient } from '@/lib/apiClient';
import { clearSession, getSession, setSession, subscribe, type Session } from '@/lib/authStore';

// 属性测试与不变量证明：apiClient 的 Bearer 注入 + 401 单飞刷新。
//
// 被测的是真实的 apiClient（真实 axios 拦截器链），只把"网络"换成假后端：
// 每一次回包、每一个用户动作都是一个可以被调度的事件。两种调度方式：
//   - forEveryInterleaving：深度优先枚举事件的**所有**先后顺序（小规模内的穷举 = 证明）
//   - fc.scheduler：随机抽样更大规模的场景（证据，不是证明）
// 种子固定，结果可复现。

const SEED = 20261205;
// 平时每个测试都在 1 秒内跑完；机器很忙（别的套件并行）时也不该因为默认的 5 秒超时误报
vi.setConfig({ testTimeout: 30_000 });

declare const setImmediate: (callback: () => void) => unknown;

// 让出一个宏任务：此前由回包 / 用户动作引发的微任务（拦截器链、await 续体）全部跑完。
const settle = () => new Promise<void>((resolve) => setImmediate(resolve));

// ───────────────────────────── 假后端 ─────────────────────────────

/** 把"某件事稍后发生"登记成一个事件；事件被调度到时才计算结果。 */
type Defer = <T>(label: string, produce: () => T) => Promise<T>;

const immediately: Defer = (_label, produce) => Promise.resolve().then(produce);

type RefreshReply =
  | { kind: 'ok' }
  | { kind: 'status'; status: number }
  | { kind: 'network' }
  | { kind: 'not-json' };

interface SentRequest {
  url: string;
  method: string;
  authorization: string | undefined;
  sessionAtSend: Session | null;
  data: unknown;
  params: unknown;
  contentType: string | undefined;
}

interface RefreshCall {
  url: string;
  init: RequestInit;
  refreshToken: string;
  sessionAtCall: Session | null;
  inFlight: boolean;
}

function headerOf(config: InternalAxiosRequestConfig, name: string): string | undefined {
  const value = config.headers.get(name);
  return typeof value === 'string' ? value : undefined;
}

function httpError(config: InternalAxiosRequestConfig, status: number, data: unknown): AxiosError {
  return new AxiosError(
    `Request failed with status code ${status}`,
    status >= 500 ? AxiosError.ERR_BAD_RESPONSE : AxiosError.ERR_BAD_REQUEST,
    config,
    null,
    { data, status, statusText: '', headers: new AxiosHeaders(), config },
  );
}

// token 序号全局递增：不同场景之间不会出现同名 token（apiClient 的单飞是按 refresh token 字符串分的）
let tokenSerial = 0;

class FakeBackend {
  readonly sent: SentRequest[] = [];
  readonly refreshCalls: RefreshCall[] = [];
  /** 每个 URL 被答过的错误，按先后顺序（用来核对"抛出的是这个请求自己的原始错误"） */
  readonly errorsByUrl = new Map<string, AxiosError[]>();
  /** 刷新后签发的 access token 是否被接受（false = 重放仍然 401） */
  acceptsRefreshedTokens = true;
  private readonly defer: Defer;
  private readonly replyToRefresh: (call: number) => RefreshReply;
  private readonly accepted = new Set<string>();

  constructor(defer: Defer, replyToRefresh: (call: number) => RefreshReply) {
    this.defer = defer;
    this.replyToRefresh = replyToRefresh;
  }

  /** 登录签发的一对 token。access 过期 = 带它的请求一律 401；refresh token 是否有效由 replyToRefresh 决定。 */
  issue(account: string, access: 'valid' | 'expired'): Session {
    tokenSerial += 1;
    const session = {
      accessToken: `${account}.access.${tokenSerial}`,
      refreshToken: `${account}.refresh.${tokenSerial}`,
    };
    if (access === 'valid') this.accepted.add(session.accessToken);
    return session;
  }

  readonly adapter: AxiosAdapter = (config) => {
    const url = config.url ?? '';
    const authorization = headerOf(config, 'Authorization');
    this.sent.push({
      url,
      method: config.method ?? '',
      authorization,
      sessionAtSend: getSession(),
      data: config.data,
      params: config.params,
      contentType: headerOf(config, 'Content-Type'),
    });
    return this.defer(`回包 ${url}`, (): AxiosResponse => {
      if (authorization !== undefined && this.accepted.has(authorization.slice('Bearer '.length))) {
        return {
          data: { code: 0, message: 'ok', data: { url } },
          status: 200,
          statusText: 'OK',
          headers: new AxiosHeaders(),
          config,
        };
      }
      const error = httpError(config, 401, {
        code: 30001,
        message: 'Invalid or expired token',
        data: null,
      });
      this.errorsByUrl.set(url, [...(this.errorsByUrl.get(url) ?? []), error]);
      throw error;
    });
  };

  readonly fetch = (input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> => {
    const { refresh_token: refreshToken } = JSON.parse(String(init.body)) as {
      refresh_token: string;
    };
    const call: RefreshCall = {
      url: String(input),
      init,
      refreshToken,
      sessionAtCall: getSession(),
      inFlight: true,
    };
    const reply = this.replyToRefresh(this.refreshCalls.push(call) - 1);
    // 响应头和响应体各是一个事件：真实 fetch 里 `await fetch()` 与 `await res.json()` 之间可以插入别的任务。
    return this.defer('刷新回包(头)', () => {
      if (reply.kind === 'network') {
        call.inFlight = false;
        throw new TypeError('Failed to fetch');
      }
      const response = new Response(null, { status: reply.kind === 'status' ? reply.status : 200 });
      call.inFlight = response.ok;
      response.json = () =>
        this.defer('刷新回包(体)', () => {
          call.inFlight = false;
          if (reply.kind !== 'ok')
            throw new SyntaxError('Unexpected token < in JSON at position 0');
          return { code: 0, message: 'ok', data: this.refresh(refreshToken) };
        });
      return response;
    });
  };

  inFlightRefreshes(): number {
    return this.refreshCalls.filter((call) => call.inFlight).length;
  }

  private refresh(refreshToken: string) {
    const [account] = refreshToken.split('.');
    tokenSerial += 1;
    const accessToken = `${account}.access.${tokenSerial}`;
    if (this.acceptsRefreshedTokens) this.accepted.add(accessToken);
    return {
      access_token: accessToken,
      refresh_token: `${account}.refresh.${tokenSerial}`,
      token_type: 'bearer',
      expires_in: 1800,
    };
  }
}

function install(backend: FakeBackend): void {
  apiClient.defaults.adapter = backend.adapter;
  vi.stubGlobal('fetch', backend.fetch);
}

interface Tracked {
  url: string;
  state: 'pending' | 'fulfilled' | 'rejected';
  status: number | undefined;
  error: unknown;
}

function track(url: string, request: Promise<AxiosResponse>): Tracked {
  const tracked: Tracked = { url, state: 'pending', status: undefined, error: undefined };
  request.then(
    (response) => {
      tracked.state = 'fulfilled';
      tracked.status = response.status;
    },
    (error: unknown) => {
      tracked.state = 'rejected';
      tracked.error = error;
      tracked.status = axios.isAxiosError(error) ? error.response?.status : undefined;
    },
  );
  return tracked;
}

const accountOf = (token: string | undefined) => token?.split('.')[0];
const sentTo = (backend: FakeBackend, url: string) =>
  backend.sent.filter((request) => request.url === url);
const tokensSentTo = (backend: FakeBackend, url: string) =>
  sentTo(backend, url).map((request) => request.authorization);

// ───────────────────── 穷举所有交错顺序（驱动真实代码） ─────────────────────

interface Run {
  /** 每个事件及其全部微任务后果结束后检查（步间不变量） */
  afterEvent?: (label: string) => void;
  /** 再没有待发生的事件时检查（终态不变量） */
  atEnd: () => void;
  dispose: () => void;
}

/**
 * 对 start 搭出的场景，枚举其事件（回包、用户动作）的**每一种**先后顺序，每种顺序都从头真跑一遍。
 * 一个事件 = 一个宏任务：触发后等它引发的微任务全部结束，再决定下一个。
 * 超过 maxEvents 仍有事件待发生视为活锁（例如 401 → 刷新 → 401 无限循环），直接判失败而不是挂起。
 * 返回走过的完整顺序数。
 */
async function forEveryInterleaving(start: (defer: Defer) => Run, maxEvents = 30): Promise<number> {
  let replay: number[] = [];
  for (let executions = 1; ; executions += 1) {
    const pending: { label: string; fire: () => void }[] = [];
    const defer: Defer = (label, produce) =>
      new Promise((resolve, reject) => {
        pending.push({
          label,
          fire: () => {
            try {
              resolve(produce());
            } catch (error) {
              reject(error);
            }
          },
        });
      });
    const taken: { chosen: number; options: number }[] = [];
    const fired: string[] = [];
    const run = start(defer);
    try {
      await settle();
      while (pending.length > 0) {
        if (fired.length >= maxEvents) throw new Error(`${maxEvents} 个事件后仍未静止（活锁）`);
        const chosen = replay[taken.length] ?? 0;
        taken.push({ chosen, options: pending.length });
        const [event] = pending.splice(chosen, 1);
        fired.push(event.label);
        event.fire();
        await settle();
        run.afterEvent?.(event.label);
      }
      run.atEnd();
    } catch (error) {
      if (error instanceof Error) error.message += `\n事件顺序: ${fired.join(' → ')}`;
      // 把剩下的事件放完，不给后面的测试留下永远不结束的刷新
      for (let extra = 0; pending.length > 0 && extra < maxEvents; extra += 1) {
        pending.shift()?.fire();
        await settle();
      }
      throw error;
    } finally {
      run.dispose();
    }
    let depth = taken.length - 1;
    while (depth >= 0 && taken[depth].chosen + 1 >= taken[depth].options) depth -= 1;
    if (depth < 0) return executions;
    replay = [...taken.slice(0, depth).map((step) => step.chosen), taken[depth].chosen + 1];
  }
}

interface Storm {
  backend: FakeBackend;
  /** alice 的初始会话：access token 已过期 */
  initial: Session;
  requests: Tracked[];
  /** 会话被清空的次数 */
  clears: () => number;
  dispose: () => void;
}

/** alice 带着过期的 access token 同时发出 count 个受保护请求。 */
function startStorm(defer: Defer, count: number, refresh: RefreshReply): Storm {
  clearSession();
  const backend = new FakeBackend(defer, () => refresh);
  install(backend);
  const initial = backend.issue('alice', 'expired');
  setSession(initial);
  let clears = 0;
  const dispose = subscribe(() => {
    if (getSession() === null) clears += 1;
  });
  const requests = Array.from({ length: count }, (_, index) =>
    track(`/storm/${index}`, apiClient.get(`/storm/${index}`)),
  );
  return { backend, initial, requests, clears: () => clears, dispose };
}

/** 每个请求只发过一次（没有重放），并且以后端答给它自己的那个 401 错误对象结束 */
function expectEachFailedWithItsOwnError(storm: Storm): void {
  for (const request of storm.requests) {
    expect(sentTo(storm.backend, request.url)).toHaveLength(1);
    expect(request.error).toBe(storm.backend.errorsByUrl.get(request.url)?.[0]);
  }
}

const REJECTED: RefreshReply[] = [
  { kind: 'status', status: 401 },
  { kind: 'status', status: 403 },
];
const TRANSIENT: RefreshReply[] = [
  { kind: 'status', status: 429 },
  { kind: 'status', status: 500 },
  { kind: 'status', status: 503 },
  { kind: 'network' },
  { kind: 'not-json' },
];
const EVERY_REPLY: RefreshReply[] = [{ kind: 'ok' }, ...REJECTED, ...TRANSIENT];
const describeReply = (reply: RefreshReply) =>
  reply.kind === 'status' ? `${reply.status}` : reply.kind;

// JWT 形状的 token：三段 base64url
const tokenArb = fc.stringMatching(/^[A-Za-z0-9_-]{1,24}(\.[A-Za-z0-9_-]{1,24}){0,2}$/);
const sessionArb = fc.record({ accessToken: tokenArb, refreshToken: tokenArb });
const segmentArb = fc.stringMatching(/^[a-z0-9][a-z0-9-]{0,7}$/);
// 受保护资源路径：故意避开 /auth/ 前缀（发 token 的端点另测）
const protectedPathArb = fc
  .array(segmentArb, { minLength: 1, maxLength: 4 })
  .map((segments) => `/${segments.join('/')}`)
  .filter((path) => !path.startsWith('/auth'));
const methodArb = fc.constantFrom('get', 'post', 'put', 'patch', 'delete');
const jsonBodyArb = fc.dictionary(segmentArb, fc.oneof(fc.string(), fc.integer(), fc.boolean()), {
  maxKeys: 4,
});

afterEach(() => {
  clearSession();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  apiClient.defaults.adapter = undefined;
});

describe('已修复的 bug → 属性', () => {
  // bug 2dd420e: apiClient 没有请求拦截器，登录后的请求不带 Authorization，/auth/me 立刻 401
  it('任意会话 × 任意请求：Authorization 恒为 `Bearer <access token>`；没有会话就不带这个头', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.option(sessionArb, { nil: null }),
        methodArb,
        protectedPathArb,
        async (session, method, url) => {
          clearSession();
          if (session) setSession(session);
          const backend = new FakeBackend(immediately, () => ({ kind: 'network' }));
          install(backend);

          await apiClient.request({ method, url }).catch(() => undefined);

          expect(backend.sent[0].authorization).toBe(
            session ? `Bearer ${session.accessToken}` : undefined,
          );
        },
      ),
      { seed: SEED, numRuns: 100 },
    );
  });

  // bug 4063c0e: access token 过期后没有任何刷新，请求直接以 401 失败
  it('任意受保护请求撞上过期 token：静默刷新恰好一次，用新 token 原样重放并成功', async () => {
    await fc.assert(
      fc.asyncProperty(
        methodArb,
        protectedPathArb,
        jsonBodyArb,
        jsonBodyArb,
        async (method, url, body, params) => {
          clearSession();
          const backend = new FakeBackend(immediately, () => ({ kind: 'ok' }));
          install(backend);
          const expired = backend.issue('alice', 'expired');
          setSession(expired);
          const data = method === 'get' || method === 'delete' ? undefined : body;

          const response = await apiClient.request({ method, url, data, params });

          expect(response.status).toBe(200);
          expect(backend.refreshCalls).toHaveLength(1);
          const [first, replay, ...extra] = backend.sent;
          expect(extra).toEqual([]);
          expect(first.authorization).toBe(`Bearer ${expired.accessToken}`);
          expect(replay.authorization).toBe(`Bearer ${getSession()?.accessToken}`);
          expect(getSession()?.refreshToken).not.toBe(expired.refreshToken);
          // 重放与原请求只差 Authorization：方法、地址、查询参数、请求体、Content-Type 都不变（请求体不会被二次序列化）
          expect({ ...replay, authorization: null, sessionAtSend: null }).toEqual({
            ...first,
            authorization: null,
            sessionAtSend: null,
          });
          expect(first.data).toBe(data === undefined ? undefined : JSON.stringify(data));
        },
      ),
      { seed: SEED, numRuns: 100 },
    );
  });

  // bug 4063c0e: 并发的 N 个 401 各自打一次刷新（需要单飞）
  it.each([2, 3])(
    '%i 个并发 401、回包的每一种到达顺序：任何时刻在途的刷新请求不超过一个',
    async (count) => {
      const executions = await forEveryInterleaving((defer) => {
        const storm = startStorm(defer, count, { kind: 'ok' });
        return {
          afterEvent: () => expect(storm.backend.inFlightRefreshes()).toBeLessThanOrEqual(1),
          atEnd: () =>
            expect(storm.requests.map((request) => request.status)).toEqual(Array(count).fill(200)),
          dispose: storm.dispose,
        };
      });
      expect(executions).toBeGreaterThan(count);
    },
  );

  // bug 30ae66f: 刷新完成之后才到的 401（请求是带旧 token 发出的）又触发了一次刷新
  it.each([1, 2, 3])(
    '%i 个带过期 token 的请求、每一种到达顺序：总共只刷新一次，每个请求恰好用新 token 重放一次并成功',
    async (count) => {
      await forEveryInterleaving((defer) => {
        const storm = startStorm(defer, count, { kind: 'ok' });
        const { backend, initial } = storm;
        return {
          atEnd: () => {
            expect(backend.refreshCalls.map((call) => call.refreshToken)).toEqual([
              initial.refreshToken,
            ]);
            const refreshed = getSession();
            expect(accountOf(refreshed?.accessToken)).toBe('alice');
            expect(refreshed?.accessToken).not.toBe(initial.accessToken);
            for (const request of storm.requests) {
              expect(request.status).toBe(200);
              expect(tokensSentTo(backend, request.url)).toEqual([
                `Bearer ${initial.accessToken}`,
                `Bearer ${refreshed?.accessToken}`,
              ]);
            }
            expect(storm.clears()).toBe(0);
          },
          dispose: storm.dispose,
        };
      });
    },
  );

  // bug 4063c0e: 重放后仍然 401 时不能再刷新、再重放（否则 401 → 刷新 → 401 无限循环）
  it.each([1, 2])(
    '服务端连刷新后的 token 也不认、%i 个请求、每一种到达顺序：每个请求最多发两次，然后以 401 结束',
    async (count) => {
      await forEveryInterleaving((defer) => {
        const storm = startStorm(defer, count, { kind: 'ok' });
        storm.backend.acceptsRefreshedTokens = false;
        return {
          atEnd: () => {
            expect(storm.backend.refreshCalls).toHaveLength(1);
            for (const request of storm.requests) {
              expect(request).toMatchObject({ state: 'rejected', status: 401 });
              expect(sentTo(storm.backend, request.url)).toHaveLength(2);
            }
          },
          dispose: storm.dispose,
        };
      });
    },
  );

  // bug 30ae66f: 刷新结果在登出之后才回来，被写回会话——已登出的用户又"登录"了
  it.each(EVERY_REPLY.map((refresh) => ({ reply: describeReply(refresh), refresh })))(
    '刷新途中登出（刷新结果 $reply）、每一种顺序：登出之后会话始终为空，也不再有请求发出',
    async ({ refresh }) => {
      const executions = await forEveryInterleaving((defer) => {
        const storm = startStorm(defer, 2, refresh);
        let loggedOut = false;
        let sentAtLogout = 0;
        void defer('用户登出', () => {
          clearSession();
          loggedOut = true;
          sentAtLogout = storm.backend.sent.length;
        });
        return {
          afterEvent: () => {
            if (!loggedOut) return;
            expect(getSession()).toBeNull();
            expect(storm.backend.sent).toHaveLength(sentAtLogout);
          },
          atEnd: () => {
            expect(getSession()).toBeNull();
            // 没有请求被挂起：要么登出前已经重放成功，要么以 401 结束
            for (const request of storm.requests) expect([200, 401]).toContain(request.status);
          },
          dispose: storm.dispose,
        };
      });
      expect(executions).toBeGreaterThan(2);
    },
  );

  // bug 30ae66f: 旧会话的刷新在换账号之后才回来——成功则把旧账号写回(覆盖新会话)，被拒则把新会话清掉
  it.each(EVERY_REPLY.map((refresh) => ({ reply: describeReply(refresh), refresh })))(
    '刷新途中登出并换成 bob（旧刷新结果 $reply）、每一种顺序：bob 登录之后会话始终是 bob 的那一个',
    async ({ refresh }) => {
      await forEveryInterleaving((defer) => {
        const storm = startStorm(defer, 1, refresh);
        const bob = storm.backend.issue('bob', 'valid');
        let bobLoggedIn = false;
        void defer('用户登出', clearSession).then(() =>
          defer('bob 登录', () => {
            setSession(bob);
            bobLoggedIn = true;
          }),
        );
        return {
          afterEvent: () => {
            if (bobLoggedIn) expect(getSession()).toBe(bob);
          },
          atEnd: () => {
            expect(getSession()).toBe(bob);
            // 旧会话的 refresh token 最多被拿去刷新一次；bob 的没有理由被刷新
            expect(storm.backend.refreshCalls.map((call) => accountOf(call.refreshToken))).toEqual(
              storm.backend.refreshCalls.length ? ['alice'] : [],
            );
          },
          dispose: storm.dispose,
        };
      });
    },
  );

  // bug 30ae66f: 单飞不分会话——换账号后新会话的 401 搭上了旧会话那次（注定失败的）刷新
  it('旧会话的刷新还在途中时换成 token 同样过期的 bob、每一种顺序：bob 的请求走 bob 自己的刷新并成功', async () => {
    const executions = await forEveryInterleaving((defer) => {
      const storm = startStorm(defer, 1, { kind: 'ok' });
      const { backend } = storm;
      const bob = backend.issue('bob', 'expired');
      let bobRequest: Tracked | undefined;
      void defer('用户登出', clearSession).then(() =>
        defer('bob 登录并发请求', () => {
          setSession(bob);
          bobRequest = track('/bob', apiClient.get('/bob'));
        }),
      );
      return {
        atEnd: () => {
          expect(bobRequest?.status).toBe(200);
          expect(
            backend.refreshCalls.filter((call) => call.refreshToken === bob.refreshToken),
          ).toHaveLength(1);
          expect(accountOf(getSession()?.accessToken)).toBe('bob');
          expect(tokensSentTo(backend, '/bob')).toEqual([
            `Bearer ${bob.accessToken}`,
            `Bearer ${getSession()?.accessToken}`,
          ]);
        },
        dispose: storm.dispose,
      };
    });
    expect(executions).toBeGreaterThan(3);
  });

  // bug 30ae66f: 刷新接口任何失败（网络抖动、5xx、429）都清会话，把用户踢下线
  it('刷新接口的每一种失败（300–599 全部状态码、网络错误、响应体不是 JSON）：只有 401/403 结束会话', async () => {
    const failures: RefreshReply[] = [
      ...Array.from(
        { length: 300 },
        (_, offset): RefreshReply => ({ kind: 'status', status: 300 + offset }),
      ),
      { kind: 'network' },
      { kind: 'not-json' },
    ];
    for (const failure of failures) {
      clearSession();
      const backend = new FakeBackend(immediately, () => failure);
      install(backend);
      const session = backend.issue('alice', 'expired');
      setSession(session);

      const request = track('/me', apiClient.get('/me'));
      await settle();

      const rejected =
        failure.kind === 'status' && (failure.status === 401 || failure.status === 403);
      expect(getSession(), describeReply(failure)).toBe(rejected ? null : session);
      expect(request.error, describeReply(failure)).toBe(backend.errorsByUrl.get('/me')?.[0]);
      expect(backend.sent, describeReply(failure)).toHaveLength(1);
    }
  });
});

describe('不变量', () => {
  // invariant [PROVED-MODEL; N <= 3, macrotask order]: refresh token 被拒 → 等它的每个请求都以自己的原始 401 结束、不重放；会话恰好清一次；刷新只打一次
  // 界：1–3 个并发请求 × {401, 403} × 全部事件顺序，驱动真实 apiClient
  it.each(
    REJECTED.flatMap((refresh) =>
      [1, 2, 3].map((count) => ({ reply: describeReply(refresh), refresh, count })),
    ),
  )(
    'refresh token 被拒($reply)、$count 个并发请求、每一种顺序：全部以各自的原始错误失败，会话只清一次',
    async ({ refresh, count }) => {
      await forEveryInterleaving((defer) => {
        const storm = startStorm(defer, count, refresh);
        return {
          atEnd: () => {
            expect(getSession()).toBeNull();
            expect(storm.clears()).toBe(1);
            expect(storm.backend.refreshCalls).toHaveLength(1);
            expectEachFailedWithItsOwnError(storm);
          },
          dispose: storm.dispose,
        };
      });
    },
  );

  // invariant [PROVED-MODEL; N <= 3, macrotask order]: 刷新暂时失败 → 会话原封不动（同一个对象），每个请求以自己的原始 401 结束、不重放，刷新次数有界
  // 界：1–3 个并发请求 × {429, 500, 503, 网络错误, 非 JSON 响应体} × 全部事件顺序
  it.each(
    TRANSIENT.flatMap((refresh) =>
      [1, 2, 3].map((count) => ({ reply: describeReply(refresh), refresh, count })),
    ),
  )(
    '刷新暂时失败($reply)、$count 个并发请求、每一种顺序：会话保留，全部以各自的原始错误失败',
    async ({ refresh, count }) => {
      await forEveryInterleaving((defer) => {
        const storm = startStorm(defer, count, refresh);
        return {
          atEnd: () => {
            expect(getSession()).toBe(storm.initial);
            expect(storm.clears()).toBe(0);
            expect(storm.backend.refreshCalls.length).toBeGreaterThanOrEqual(1);
            expect(storm.backend.refreshCalls.length).toBeLessThanOrEqual(count);
            expectEachFailedWithItsOwnError(storm);
          },
          dispose: storm.dispose,
        };
      });
    },
  );

  // invariant [PROVED-MODEL; N = 3 (2 + 1 late), macrotask order]: 风暴中途任意时刻再发一个请求 → 仍然只刷新一次，后发的请求也成功，且每次发出时带的都是当时的 token
  // 界：2 个并发请求 + 1 个任意时刻发出的请求 × 全部事件顺序
  it('风暴途中任意时刻再发一个请求、每一种顺序：只刷新一次，三个请求都成功，带的都是发出那一刻的 token', async () => {
    await forEveryInterleaving((defer) => {
      const storm = startStorm(defer, 2, { kind: 'ok' });
      void defer('再发一个请求', () => {
        storm.requests.push(track('/late', apiClient.get('/late')));
      });
      return {
        atEnd: () => {
          expect(storm.backend.refreshCalls).toHaveLength(1);
          expect(storm.requests.map((request) => request.status)).toEqual([200, 200, 200]);
          for (const sent of storm.backend.sent) {
            expect(sent.authorization).toBe(`Bearer ${sent.sessionAtSend?.accessToken}`);
          }
        },
        dispose: storm.dispose,
      };
    });
  });

  // invariant [PROVED-MODEL; N = 3, macrotask order]: 刷新请求本身：只发往 <baseURL>/auth/refresh，请求体只有当时会话的 refresh token，不带 Authorization，
  // 也不经过 apiClient（所以它自己的 401 进不了响应拦截器，不存在"刷新接口重试自己"）
  // 界：3 个并发请求 × 全部事件顺序
  it('刷新请求的形状、每一种顺序：裸 fetch 打到 /auth/refresh，体里只有 refresh token，没有 Authorization', async () => {
    await forEveryInterleaving((defer) => {
      const storm = startStorm(defer, 3, { kind: 'status', status: 401 });
      return {
        atEnd: () => {
          for (const call of storm.backend.refreshCalls) {
            expect(call.url).toBe(`${apiClient.defaults.baseURL}/auth/refresh`);
            expect(call.init.method).toBe('POST');
            expect(JSON.parse(String(call.init.body))).toEqual({
              refresh_token: call.sessionAtCall?.refreshToken,
            });
            expect(new Headers(call.init.headers).has('Authorization')).toBe(false);
          }
          expect(storm.backend.sent.map((request) => request.url)).not.toContain('/auth/refresh');
        },
        dispose: storm.dispose,
      };
    });
  });

  // invariant [TESTED]: 更大规模的随机场景（fc.scheduler 抽样交错，不是穷举）下的通用安全性质
  it('随机风暴（≤6 个请求、刷新结果逐次随机、中途登出/换账号/再发请求）：不挂起、不循环、不串号', async () => {
    type Action = 'logout' | 'login-valid' | 'login-expired' | 'request';
    const replyArb: fc.Arbitrary<RefreshReply> = fc.oneof(
      { weight: 3, arbitrary: fc.constant<RefreshReply>({ kind: 'ok' }) },
      { weight: 2, arbitrary: fc.constantFrom(...REJECTED, ...TRANSIENT) },
    );
    await fc.assert(
      fc.asyncProperty(
        fc.scheduler(),
        fc.integer({ min: 1, max: 6 }),
        fc.array(replyArb, { minLength: 1, maxLength: 4 }),
        fc.boolean(),
        fc.array(fc.constantFrom<Action>('logout', 'login-valid', 'login-expired', 'request'), {
          maxLength: 4,
        }),
        async (scheduler, count, replies, acceptsRefreshedTokens, actions) => {
          const defer: Defer = (label, produce) =>
            scheduler.schedule(Promise.resolve(), label).then(produce);
          clearSession();
          const backend = new FakeBackend(defer, (call) => replies[call % replies.length]);
          backend.acceptsRefreshedTokens = acceptsRefreshedTokens;
          install(backend);
          setSession(backend.issue('user0', 'expired'));
          const requests = Array.from({ length: count }, (_, index) =>
            track(`/storm/${index}`, apiClient.get(`/storm/${index}`)),
          );
          // 用户最后一次选择的账号（null = 登出）；会话只能是它，或它刷新出来的后代，或因它自己的 refresh token 被拒而清空
          let chosen: string | null = 'user0';
          const perform = (action: Action, index: number) => {
            if (action === 'logout') {
              clearSession();
              chosen = null;
            } else if (action === 'request') {
              requests.push(track(`/late/${index}`, apiClient.get(`/late/${index}`)));
            } else {
              chosen = `user${index + 1}`;
              setSession(backend.issue(chosen, action === 'login-valid' ? 'valid' : 'expired'));
            }
          };
          scheduler.scheduleSequence(
            actions.map((action, index) => ({
              label: `用户动作 ${action}`,
              builder: async () => perform(action, index),
            })),
          );

          await settle();
          for (let events = 0; scheduler.count() > 0; events += 1) {
            expect(events, '活锁：事件数超出上限').toBeLessThan(200);
            await scheduler.waitNext(1);
            await settle();
            // 单飞：同一个 refresh token 任何时刻至多一个在途刷新
            const inFlight = backend.refreshCalls
              .filter((call) => call.inFlight)
              .map((call) => call.refreshToken);
            expect(new Set(inFlight).size).toBe(inFlight.length);
          }

          // 每个请求都有结果（不挂起），且最多发两次（至多重放一次）
          for (const request of requests) {
            expect(request.state).not.toBe('pending');
            expect(sentTo(backend, request.url).length).toBeLessThanOrEqual(2);
            if (request.state === 'rejected') {
              expect(backend.errorsByUrl.get(request.url)).toContain(request.error);
            }
          }
          // 每次发出的请求带的都是那一刻的 access token（没有会话就不带）；refresh token 从不出现在请求头里
          for (const sent of backend.sent) {
            expect(sent.authorization).toBe(
              sent.sessionAtSend ? `Bearer ${sent.sessionAtSend.accessToken}` : undefined,
            );
            expect(sent.authorization ?? '').not.toContain('.refresh.');
          }
          // 每次刷新用的都是发起那一刻的 refresh token
          for (const call of backend.refreshCalls) {
            expect(call.refreshToken).toBe(call.sessionAtCall?.refreshToken);
          }
          // 终态会话属于用户最后选择的账号；被清空只可能是登出，或该账号自己的 refresh token 被拒
          const final = getSession();
          if (final) {
            expect(accountOf(final.accessToken)).toBe(chosen);
            expect(accountOf(final.refreshToken)).toBe(chosen);
          } else if (chosen !== null) {
            const ownRefreshRejected = backend.refreshCalls.some((call, index) => {
              const reply = replies[index % replies.length];
              return accountOf(call.refreshToken) === chosen && REJECTED.includes(reply);
            });
            expect(ownRefreshRejected).toBe(true);
          }
        },
      ),
      { seed: SEED, numRuns: 300 },
    );
  });

  // invariant [TESTED; exhaustive over 400–599 except 401 + network / timeout / cancel]: 非 401 的失败一律原样抛出：不刷新、不重放、不动会话
  // 域是手工划定的（不是从代码里读出来的）：400–599 除 401 外的状态码逐个跑 + 没有响应的网络错误 / 超时 / 取消
  it('除 401 外的每一个 4xx/5xx 状态码、以及拿不到响应的失败：不刷新、不重放、会话不变，抛出的就是原错误', async () => {
    const session = { accessToken: 'alice.access.1', refreshToken: 'alice.refresh.1' };
    const fetchSpy = vi.fn();
    vi.stubGlobal('fetch', fetchSpy);
    const failures: ((config: InternalAxiosRequestConfig) => AxiosError)[] = [
      ...Array.from({ length: 200 }, (_, offset) => 400 + offset)
        .filter((status) => status !== 401)
        .map(
          (status) => (config: InternalAxiosRequestConfig) =>
            httpError(config, status, { code: status, message: 'x' }),
        ),
      (config) => new AxiosError('Network Error', AxiosError.ERR_NETWORK, config),
      (config) => new AxiosError('timeout of 0ms exceeded', AxiosError.ECONNABORTED, config),
      (config) => new axios.CanceledError('canceled', config),
    ];
    for (const failure of failures) {
      setSession(session);
      let thrown: AxiosError | undefined;
      let sent = 0;
      apiClient.defaults.adapter = async (config) => {
        sent += 1;
        thrown = failure(config);
        throw thrown;
      };

      const error: unknown = await apiClient.get('/me').catch((reason: unknown) => reason);

      expect(error).toBe(thrown);
      expect(sent).toBe(1);
      expect(fetchSpy).not.toHaveBeenCalled();
      expect(getSession()).toBe(session);
    }
  });

  // invariant [TESTED]: 受保护端点的首次 401 一定触发刷新——发 token 的端点按整段路径认，不按子串认
  // 域 = 每个发 token 的端点 × 三种"只是长得像"的写法（多一截、套在别的路径下、出现在查询串里）
  it('地址里只是含有发 token 端点片段的受保护请求：401 后照常刷新并重放成功', async () => {
    const lookalikes = fc
      .tuple(
        fc.constantFrom(
          '/auth/login',
          '/auth/register',
          '/auth/refresh',
          '/auth/google',
          '/auth/oauth',
        ),
        fc.constantFrom<(endpoint: string, extra: string) => string>(
          (endpoint, extra) => `${endpoint}-${extra}`,
          (endpoint, extra) => `/${extra}${endpoint}`,
          (endpoint, extra) => `/${extra}?next=${endpoint}`,
          (endpoint, extra) => `${endpoint}/${extra}/${extra}`,
        ),
        segmentArb,
      )
      .map(([endpoint, shape, extra]) => shape(endpoint, extra));
    await fc.assert(
      fc.asyncProperty(lookalikes, async (url) => {
        clearSession();
        const backend = new FakeBackend(immediately, () => ({ kind: 'ok' }));
        install(backend);
        setSession(backend.issue('alice', 'expired'));

        const request = track(url, apiClient.get(url));
        await settle();

        expect(request.status).toBe(200);
        expect(backend.refreshCalls).toHaveLength(1);
      }),
      { seed: SEED, numRuns: 100 },
    );
  });

  for (const url of ['/auth/login-history', '/admin/auth/logins', '/documents?next=/auth/login']) {
    it(`受保护请求 ${url}（地址里含发 token 端点的子串）：401 后照常刷新并成功`, async () => {
      const backend = new FakeBackend(immediately, () => ({ kind: 'ok' }));
      install(backend);
      setSession(backend.issue('alice', 'expired'));

      const request = track(url, apiClient.get(url));
      await settle();

      expect(request.status).toBe(200);
    });
  }

  // invariant [TESTED]: 发 token 的端点带上查询串或片段仍然是它自己：它的 401 不触发刷新
  it.each(['/auth/login?next=/home', '/auth/refresh#x', '/auth/oauth/feishu?from=login'])(
    '发 token 的端点 %s：自己的 401 不触发刷新、不重放',
    async (url) => {
      const backend = new FakeBackend(immediately, () => ({ kind: 'ok' }));
      install(backend);
      const session = backend.issue('alice', 'expired');
      setSession(session);

      const request = track(url, apiClient.post(url, {}));
      await settle();

      expect(request).toMatchObject({ state: 'rejected', status: 401 });
      expect(backend.refreshCalls).toEqual([]);
      expect(backend.sent).toHaveLength(1);
      expect(getSession()).toBe(session);
    },
  );

  // invariant [TESTED]: access token 只发给自己的后端（baseURL 所在的源）
  // apiClient 设了 allowAbsoluteUrls: false：绝对地址、`//host/…` 都只当成 baseURL 下的路径
  /** 这个请求实际会打到哪个源（getUri 与真实 xhr/fetch adapter 用的是同一个 buildFullPath） */
  const originOf = (config: InternalAxiosRequestConfig) =>
    new URL(apiClient.getUri(config), window.location.href).origin;

  for (const url of [
    'https://uploads.example.com/bucket/key?X-Amz-Signature=abc',
    '//uploads.example.com/key',
  ]) {
    it(`apiClient 收到别的源的地址 ${url}：请求不会带着 Bearer 发到那个源`, async () => {
      setSession({ accessToken: 'alice.access', refreshToken: 'alice.refresh' });
      const leakedTo: string[] = [];
      apiClient.defaults.adapter = async (config) => {
        const origin = originOf(config);
        if (origin !== window.location.origin && headerOf(config, 'Authorization')) {
          leakedTo.push(origin);
        }
        return { data: null, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config };
      };

      await apiClient.get(url);

      expect(leakedTo).toEqual([]);
    });
  }

  it('任意别的源的地址（绝对地址或 `//host/…`）× 任意方法：请求只会发到自己的后端', async () => {
    const foreignUrlArb = fc
      .tuple(fc.webUrl({ withQueryParameters: true }), fc.boolean())
      .map(([url, protocolRelative]) => (protocolRelative ? url.replace(/^https?:/, '') : url));
    await fc.assert(
      fc.asyncProperty(sessionArb, methodArb, foreignUrlArb, async (session, method, url) => {
        setSession(session);
        const origins: string[] = [];
        apiClient.defaults.adapter = async (config) => {
          origins.push(originOf(config));
          return { data: null, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config };
        };

        await apiClient.request({ method, url });

        expect(origins).toEqual([window.location.origin]);
      }),
      { seed: SEED, numRuns: 100 },
    );
  });

  // invariant [TESTED]: 请求只会以发出它的那次登录的身份被重放（同一次登录里刷新出来的 token 算同一身份）
  // "401 属于旧 token → 用当前 token 重放"只在同一次登录里成立：authStore 的登录序号变了，就不重放
  // 界：1 个带过期 token 的写请求 × 之后登出、再有人登录 × 全部事件顺序
  it('alice 发出的写请求在换成 bob 之后才收到 401、每一种顺序：这个请求只带过 alice 的 token，bob 的会话不受影响', async () => {
    const executions = await forEveryInterleaving((defer) => {
      clearSession();
      const backend = new FakeBackend(defer, () => ({ kind: 'ok' }));
      install(backend);
      setSession(backend.issue('alice', 'expired'));
      const bob = backend.issue('bob', 'valid');
      const request = track('/documents', apiClient.post('/documents', { title: 'alice 的文档' }));
      void defer('用户登出', clearSession).then(() => defer('bob 登录', () => setSession(bob)));
      return {
        atEnd: () => {
          const accounts = tokensSentTo(backend, '/documents').map((token) =>
            accountOf(token?.slice(7)),
          );
          expect(accounts.filter((account) => account !== 'alice')).toEqual([]);
          expect(request.state).not.toBe('pending');
          expect(getSession()).toBe(bob);
          expect(backend.refreshCalls.map((call) => accountOf(call.refreshToken))).toEqual(
            backend.refreshCalls.length ? ['alice'] : [],
          );
        },
        dispose: () => undefined,
      };
    });
    expect(executions).toBeGreaterThan(3);
  });

  // 认的是"哪一次登录"，不是"哪个账号"：同一个人登出再登录，也是一次新的登录
  it('alice 发出的写请求在她登出又重新登录之后才收到 401、每一种顺序：不会带着新登录的 token 重放', async () => {
    await forEveryInterleaving((defer) => {
      clearSession();
      const backend = new FakeBackend(defer, () => ({ kind: 'ok' }));
      install(backend);
      setSession(backend.issue('alice', 'expired'));
      const again = backend.issue('alice', 'valid');
      const request = track('/documents', apiClient.post('/documents', { title: '旧登录的文档' }));
      void defer('用户登出', clearSession).then(() =>
        defer('alice 重新登录', () => setSession(again)),
      );
      return {
        atEnd: () => {
          expect(tokensSentTo(backend, '/documents')).not.toContain(`Bearer ${again.accessToken}`);
          expect(request.state).not.toBe('pending');
          expect(getSession()).toBe(again);
        },
        dispose: () => undefined,
      };
    });
  });

  // 没登录时发出的请求不属于任何一次登录：之后有人登录了，它的 401 也不会被拿去以那个人的身份重放
  it('未登录时发出的请求在 bob 登录之后才收到 401、每一种顺序：只发过一次，不带任何 token', async () => {
    await forEveryInterleaving((defer) => {
      clearSession();
      const backend = new FakeBackend(defer, () => ({ kind: 'ok' }));
      install(backend);
      const bob = backend.issue('bob', 'valid');
      const request = track('/documents', apiClient.post('/documents', { title: '没登录时发的' }));
      void defer('bob 登录', () => setSession(bob));
      return {
        atEnd: () => {
          expect(tokensSentTo(backend, '/documents')).toEqual([undefined]);
          expect(request).toMatchObject({ state: 'rejected', status: 401 });
          expect(getSession()).toBe(bob);
          expect(backend.refreshCalls).toEqual([]);
        },
        dispose: () => undefined,
      };
    });
  });
});
