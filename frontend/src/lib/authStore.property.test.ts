import type { QueryClient } from '@tanstack/react-query';
import fc from 'fast-check';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import type { Session } from '@/lib/authStore';
import { toSession } from '@/lib/tokenPair';

import indexHtmlSource from '../../index.html?raw';

// 属性测试与不变量证明：authStore（会话的内存态 + localStorage 持久化 + 订阅）与它连带清空的 query 缓存。
//
// authStore 在模块加载时从 localStorage 读一次会话，所以"刷新页面"在这里就是重新求值模块：
// loadPage() 用 vi.resetModules() 拿到一份全新的 authStore / queryClient。种子固定，结果可复现。

const SEED = 20261205;

type AuthStore = typeof import('@/lib/authStore');

interface Page {
  store: AuthStore;
  queryClient: QueryClient;
  /** 本页加载以来订阅者被通知的次数 */
  heard: number;
}

/** 一次整页加载：authStore 重新从 localStorage 读会话，订阅者与 query 缓存都是新的。 */
async function loadPage(): Promise<Page> {
  vi.resetModules();
  const store = await import('@/lib/authStore');
  const { queryClient } = await import('@/lib/queryClient');
  const page: Page = { store, queryClient, heard: 0 };
  store.subscribe(() => {
    page.heard += 1;
  });
  return page;
}

/** 规格的独立复述：存储里的文本只有是"带两个字符串字段的 JSON 对象"时才算会话，其余一律当作未登录。 */
function decode(raw: string | null): Session | null {
  if (!raw) return null;
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof value !== 'object' || value === null) return null;
  const { accessToken, refreshToken } = value as Record<string, unknown>;
  return typeof accessToken === 'string' && typeof refreshToken === 'string'
    ? { accessToken, refreshToken }
    : null;
}

// authStore 写会话用的 localStorage key：从行为里探出来，不在测试里抄一份常量
let storageKey = '';

beforeAll(async () => {
  localStorage.clear();
  const { store } = await loadPage();
  store.setSession({ accessToken: 'probe', refreshToken: 'probe' });
  expect(localStorage.length).toBe(1);
  storageKey = localStorage.key(0) ?? '';
  store.clearSession();
});

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

// 任意 UTF-16 码元序列（含空串、孤立代理项）：token 对 authStore 来说只是不透明字符串
const tokenArb = fc.string({ unit: 'binary', maxLength: 40 });
const sessionArb: fc.Arbitrary<Session> = fc.record({
  accessToken: tokenArb,
  refreshToken: tokenArb,
});
const queryKeyArb = fc.array(fc.string({ maxLength: 8 }), { minLength: 1, maxLength: 3 });
// localStorage 里可能出现的任何东西：乱码、任意 JSON、字段类型不对的"会话"、只剩一半的会话、带多余字段的会话、被截断的会话
const storedTextArb = fc.oneof(
  fc.constantFrom('', 'null', '[]', '{}', '0', '""', 'undefined'),
  fc
    .tuple(tokenArb, fc.constantFrom('accessToken', 'refreshToken'))
    .map(([token, field]) => JSON.stringify({ [field]: token })),
  fc.string({ unit: 'binary', maxLength: 30 }),
  fc.json(),
  fc
    .record(
      { accessToken: fc.jsonValue(), refreshToken: fc.jsonValue(), role: fc.jsonValue() },
      { requiredKeys: [] },
    )
    .map((value) => JSON.stringify(value)),
  sessionArb.map((session) => JSON.stringify({ ...session, expiresIn: 1800 })),
  fc
    .tuple(sessionArb, fc.nat({ max: 60 }))
    .map(([session, cut]) => JSON.stringify(session).slice(0, cut)),
);

/** 全部生产源码（不含测试与测试辅助）：[路径, 源文本] */
function productionSources(): [string, string][] {
  const sources = import.meta.glob<string>('/src/**/*.{ts,tsx}', {
    query: '?raw',
    import: 'default',
    eager: true,
  });
  const production = Object.entries(sources).filter(
    ([path]) => !/\.test\.tsx?$/.test(path) && !path.startsWith('/src/test/'),
  );
  expect(production.length).toBeGreaterThan(20);
  return production;
}

describe('已修复的 bug → 属性', () => {
  // bug 4063c0e: 登出不清 React Query 缓存，换账号后 staleTime 内仍命中上一个用户的数据
  it('缓存里无论放了哪些 query：clearSession 之后一条不剩', async () => {
    await fc.assert(
      fc.asyncProperty(
        sessionArb,
        fc.uniqueArray(queryKeyArb, {
          minLength: 1,
          maxLength: 6,
          selector: (key) => JSON.stringify(key),
        }),
        async (session, keys) => {
          const { store, queryClient } = await loadPage();
          store.setSession(session);
          for (const key of keys) queryClient.setQueryData(key, { owner: session.accessToken });
          expect(queryClient.getQueryCache().getAll()).toHaveLength(keys.length);

          store.clearSession();

          expect(queryClient.getQueryCache().getAll()).toEqual([]);
          for (const key of keys) expect(queryClient.getQueryData(key)).toBeUndefined();
        },
      ),
      { seed: SEED, numRuns: 100 },
    );
  });

  // bug 4063c0e（上一条修复成立的前提）: main.tsx 自己 new 了一个 QueryClient，authStore 清的就不是页面在用的那份缓存
  // invariant [PROVED-STATIC]: 生产代码里只有 lib/queryClient.ts 构造 QueryClient，挂 Provider 的地方用的都是这个单例
  it('全部生产源码里只有 lib/queryClient.ts 构造 QueryClient，每个 QueryClientProvider 挂的都是它', () => {
    const production = productionSources();

    const constructing = production.filter(([, code]) => /new\s+QueryClient\s*\(/.test(code));
    expect(constructing.map(([path]) => path)).toEqual(['/src/lib/queryClient.ts']);

    const mounting = production.filter(([, code]) => /<QueryClientProvider\b/.test(code));
    expect(mounting.length).toBeGreaterThan(0);
    for (const [path, code] of mounting) {
      expect(code, path).toContain("import { queryClient } from '@/lib/queryClient'");
      expect(code.match(/<QueryClientProvider\b[^>]*>/g), path).toEqual([
        '<QueryClientProvider client={queryClient}>',
      ]);
    }
  });

  // bug 4063c0e: 入口 HTML 外链 Google Fonts（渲染阻塞的第三方请求），已改为自托管字体
  // invariant [PROVED-STATIC]: index.html 不加载任何第三方源的资源
  it('index.html 里每一个带 href/src 的元素都指向本站', () => {
    const document = new DOMParser().parseFromString(indexHtmlSource, 'text/html');
    const references = [...document.querySelectorAll('[href], [src]')].map(
      (element) => element.getAttribute('href') ?? element.getAttribute('src') ?? '',
    );
    expect(references.length).toBeGreaterThan(0);
    for (const reference of references) {
      expect(new URL(reference, 'http://self.invalid').origin, reference).toBe(
        'http://self.invalid',
      );
    }
  });
});

describe('不变量', () => {
  // invariant [TESTED]: 任意操作序列下，内存态 / localStorage / 订阅通知 / query 缓存始终互相一致
  //   - getSession() 要么是 null，要么恰好是两个字符串字段（两个 token 同有同无）
  //   - 快照引用只在 setSession / renewSession / clearSession 时变（useSyncExternalStore 的要求）
  //   - 每次 set/renew/clear 恰好通知订阅者一次，退订后不再通知
  //   - set/renew/clear 之后存储里的内容解码回来就是内存里的会话；刷新页面读回的就是存储里的那一个
  //   - clearSession 之后 query 缓存为空
  //   - 登录序号恰好数的是本页加载以来登录了几次：setSession 加一；刷新 token、登出和别的操作都不动它
  it('登录 / 刷新 token / 登出 / 写缓存 / 篡改存储 / 刷新页面 / 订阅退订 的任意序列：各处状态始终一致', async () => {
    interface Model {
      session: Session | null;
      logins: number;
      heard: number;
      cached: Set<string>;
      extraHeard: number | null;
    }
    interface Real {
      page: Page;
      extra: { heard: number; unsubscribe: () => void } | null;
    }
    type Command = fc.AsyncCommand<Model, Real>;

    const verify = (model: Model, real: Real) => {
      const { store, queryClient } = real.page;
      const session = store.getSession();
      expect(session).toEqual(model.session);
      expect(store.getSession()).toBe(session);
      if (session !== null) {
        expect(Object.entries(session).map(([key, value]) => `${key}:${typeof value}`)).toEqual([
          'accessToken:string',
          'refreshToken:string',
        ]);
      }
      expect(store.getLoginSerial()).toBe(model.logins);
      expect(real.page.heard).toBe(model.heard);
      expect(real.extra?.heard ?? null).toBe(model.extraHeard);
      const cached = queryClient.getQueryCache().getAll();
      expect(cached.map((query) => query.queryHash).sort()).toEqual([...model.cached].sort());
    };
    /** 不改会话的操作：快照引用必须原样不动 */
    const keepingSnapshot = (act: (real: Real) => void) => async (_model: Model, real: Real) => {
      const before = real.page.store.getSession();
      act(real);
      expect(real.page.store.getSession()).toBe(before);
    };
    const command = (name: string, run: (model: Model, real: Real) => Promise<void>): Command => ({
      check: () => true,
      run: async (model, real) => {
        await run(model, real);
        verify(model, real);
      },
      toString: () => name,
    });

    const commandArbs = [
      sessionArb.map((session) =>
        command(`登录(${JSON.stringify(session)})`, async (model, real) => {
          real.page.store.setSession(session);
          model.session = session;
          model.logins += 1;
          model.heard += 1;
          if (model.extraHeard !== null) model.extraHeard += 1;
          expect(decode(localStorage.getItem(storageKey))).toEqual(session);
        }),
      ),
      sessionArb.map((session) =>
        command(`刷新 token(${JSON.stringify(session)})`, async (model, real) => {
          real.page.store.renewSession(session);
          model.session = session;
          model.heard += 1;
          if (model.extraHeard !== null) model.extraHeard += 1;
          expect(decode(localStorage.getItem(storageKey))).toEqual(session);
        }),
      ),
      fc.constant(
        command('登出', async (model, real) => {
          real.page.store.clearSession();
          model.session = null;
          model.heard += 1;
          if (model.extraHeard !== null) model.extraHeard += 1;
          model.cached.clear();
          expect(localStorage.getItem(storageKey)).toBeNull();
        }),
      ),
      queryKeyArb.map((key) =>
        command(`写缓存(${JSON.stringify(key)})`, async (model, real) => {
          await keepingSnapshot(({ page }) => page.queryClient.setQueryData(key, { cached: true }))(
            model,
            real,
          );
          model.cached.add(JSON.stringify(key));
        }),
      ),
      fc.option(storedTextArb, { nil: null }).map((raw) =>
        command(`篡改存储(${JSON.stringify(raw)})`, async (model, real) => {
          await keepingSnapshot(() => {
            if (raw === null) localStorage.removeItem(storageKey);
            else localStorage.setItem(storageKey, raw);
          })(model, real);
        }),
      ),
      fc.constant(
        command('刷新页面', async (model, real) => {
          real.page = await loadPage();
          real.extra = null;
          model.session = decode(localStorage.getItem(storageKey));
          model.logins = 0;
          model.heard = 0;
          model.extraHeard = null;
          model.cached.clear();
        }),
      ),
      fc.constant(
        command('第二个订阅者 订阅/退订', async (model, real) => {
          await keepingSnapshot(() => {
            if (real.extra) {
              real.extra.unsubscribe();
              real.extra = null;
              return;
            }
            const extra = { heard: 0, unsubscribe: () => {} };
            extra.unsubscribe = real.page.store.subscribe(() => {
              extra.heard += 1;
            });
            real.extra = extra;
          })(model, real);
          model.extraHeard = real.extra ? 0 : null;
        }),
      ),
    ];

    await fc.assert(
      fc.asyncProperty(fc.commands(commandArbs, { maxCommands: 25 }), async (commands) => {
        localStorage.clear();
        const setup = async () => ({
          model: {
            session: null,
            logins: 0,
            heard: 0,
            cached: new Set<string>(),
            extraHeard: null,
          } as Model,
          real: { page: await loadPage(), extra: null } as Real,
        });
        await fc.asyncModelRun(setup, commands);
      }),
      { seed: SEED, numRuns: 150 },
    );
  });

  // invariant [TESTED]: 加载是全函数——存储里无论是什么都不抛错，结果只可能是 null 或一个合法会话
  it('localStorage 里放任意内容再加载页面：从不抛错，读到的要么是合法会话要么是未登录', async () => {
    await fc.assert(
      fc.asyncProperty(storedTextArb, async (raw) => {
        localStorage.setItem(storageKey, raw);

        const { store } = await loadPage();

        expect(store.getSession()).toEqual(decode(raw));
      }),
      { seed: SEED, numRuns: 300 },
    );
  });

  // invariant [TESTED]: 任意 token 字符串（含空串、孤立代理项）的持久化往返：存进去、刷新页面，读回来一字不差
  it('任意 token 字符串：setSession 后刷新页面，读回的会话与存入的完全相同', async () => {
    await fc.assert(
      fc.asyncProperty(sessionArb, async (session) => {
        (await loadPage()).store.setSession(session);

        const reloaded = await loadPage();

        expect(reloaded.store.getSession()).toEqual(session);
      }),
      { seed: SEED, numRuns: 200 },
    );
  });

  // invariant [TESTED]: 存储不可用（隐私模式、配额满、被禁用）不阻断登录/登出：不抛错，内存态照常更新，订阅者照常收到通知
  it('localStorage 的读/写/删任意组合抛错：加载、setSession、clearSession 都不抛，内存态与通知照常', async () => {
    await fc.assert(
      fc.asyncProperty(
        sessionArb,
        fc.subarray(['getItem', 'setItem', 'removeItem'] as const, { minLength: 1 }),
        async (session, broken) => {
          for (const method of broken) {
            vi.spyOn(Storage.prototype, method).mockImplementation(() => {
              throw new DOMException('storage is unavailable', 'SecurityError');
            });
          }

          const page = await loadPage();
          if (broken.includes('getItem')) expect(page.store.getSession()).toBeNull();
          page.store.setSession(session);
          expect(page.store.getSession()).toEqual(session);
          page.queryClient.setQueryData(['auth', 'me'], { id: 1 });
          page.store.clearSession();

          expect(page.store.getSession()).toBeNull();
          expect(page.queryClient.getQueryCache().getAll()).toEqual([]);
          expect(page.heard).toBe(2);
          vi.restoreAllMocks();
          localStorage.clear();
        },
      ),
      { seed: SEED, numRuns: 60 },
    );
  });

  // invariant [PROVED-STATIC]: 没有开放重定向——应用内跳转的目标全是写死的站内路径，没有一处取自地址栏参数或后端返回；
  //   整页跳转只有发起 OAuth 授权那一处（它的目标地址另有性质约束，见 features/auth/auth.property.test.ts）
  it('全部生产源码里每一处 navigate / redirect 的目标都是字面量站内路径，整页跳转只出现在 oauthRedirect.ts', () => {
    const production = productionSources();

    const targets = production.flatMap(([path, code]) =>
      [...code.matchAll(/\b(?:navigate|redirect)\(([^)]*)\)/g)].map((call) => ({
        path,
        target: call[1],
      })),
    );
    expect(targets.length).toBeGreaterThan(0);
    for (const { path, target } of targets) {
      expect(target, path).toMatch(/^\{ to: '\/(?:[a-z]+(?:\/[a-z]+)*)?' \}$/);
    }

    // 其余能改变地址的写法：路由组件、非占位的链接、history、整页跳转
    const otherWays =
      /<Link\b|<Navigate\b|\bto=|href=(?!"#")|\.history\b|pushState|replaceState|window\.open|location\.(?:href|replace|assign)/;
    expect(production.filter(([, code]) => otherWays.test(code)).map(([path]) => path)).toEqual([
      '/src/features/auth/helpers/oauthRedirect.ts',
    ]);
  });

  // invariant [TESTED]: token 信封 → 会话的映射只取两个 token，信封里别的字段（过期时间、类型、以后新增的）不会混进会话
  it('任意 token 信封（含多余字段）：toSession 恰好产出 accessToken / refreshToken 两个字段', () => {
    fc.assert(
      fc.property(
        tokenArb,
        tokenArb,
        fc.dictionary(fc.string({ maxLength: 8 }), fc.jsonValue(), { maxKeys: 4 }),
        (accessToken, refreshToken, extra) => {
          const envelope = { ...extra, access_token: accessToken, refresh_token: refreshToken };

          expect(toSession(envelope)).toStrictEqual({ accessToken, refreshToken });
        },
      ),
      { seed: SEED, numRuns: 200 },
    );
  });
});
