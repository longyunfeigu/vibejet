// @ts-expect-error -- 应用的 tsconfig 不含 Node 类型；这里只在 Vitest(Node) 里读后端源码做前后端契约核对
import { readFileSync } from 'node:fs';

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, render, screen } from '@testing-library/react';
import axios, { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios';
import fc from 'fast-check';
import { createElement, StrictMode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { apiClient } from '@/lib/apiClient';
import { clearSession, getSession, setSession } from '@/lib/authStore';
import { routeTree } from '@/routeTree.gen';

import tokenPairSource from '../../lib/tokenPair.ts?raw';
import viteEnvSource from '../../vite-env.d.ts?raw';
import * as authApi from './api/authApi';
import authApiSource from './api/authApi.ts?raw';
import { extractAuthErrorMessage, isAccountDeactivated } from './helpers/authError';
import { getConfiguredOAuthProviders, type OAuthProviderConfig } from './helpers/oauthProviders';
import oauthProvidersSource from './helpers/oauthProviders.ts?raw';
import { startOAuthRedirect, takeStoredOAuthState } from './helpers/oauthRedirect';
import { loginSchema } from './types';

// 属性测试与不变量证明：auth feature（登录表单校验、authApi、OAuth 跳转与回调、路由守卫）以及它与后端的契约。
//
// 后端一侧的事实（DTO 字段与长度约束、路由、provider 枚举、默认端口）直接从后端源码里读出来，
// 不在测试里手抄一份——两边谁改了、另一边没跟上，这里就会红。种子固定，结果可复现。

const SEED = 20261205;
// 平时每个测试都在 1 秒内跑完；机器很忙（别的套件并行）时也不该因为默认的 5 秒超时误报
vi.setConfig({ testTimeout: 30_000 });

// ───────────────────────────── 后端源码里的事实 ─────────────────────────────

const testFileUrl = import.meta.url;
const repoFile = (path: string): string =>
  readFileSync(new URL(`../../../../${path}`, testFileUrl), 'utf8');

const dtoSource = repoFile('backend/application/dto.py');
const authRoutesSource = repoFile('backend/api/routes/auth.py');

/** Python 类体：类声明之后所有缩进行 */
function classBody(source: string, declaration: string): string {
  const start = source.indexOf(`\nclass ${declaration}:\n`);
  if (start < 0) throw new Error(`后端源码里找不到 class ${declaration}`);
  const lines = source
    .slice(start + 1)
    .split('\n')
    .slice(1);
  const end = lines.findIndex((line) => line !== '' && !line.startsWith(' '));
  return lines.slice(0, end < 0 ? undefined : end).join('\n');
}

/** 后端 DTO 的类体。会落库的请求体继承 RequestDTO，其余（含全部响应 DTO）继承 DTOBase */
function dtoBody(dto: string): string {
  const base = dtoSource.includes(`\nclass ${dto}(RequestDTO):\n`) ? 'RequestDTO' : 'DTOBase';
  return classBody(dtoSource, `${dto}(${base})`);
}

interface FieldRule {
  required: boolean;
  minLength: number;
  maxLength: number;
}

/** 请求体 DTO 的字符串字段及长度约束。遇到这里不认识的约束（如 pattern）直接报错，而不是悄悄忽略。 */
function requestFields(dto: string): Record<string, FieldRule> {
  const fields: Record<string, FieldRule> = {};
  for (const line of dtoBody(dto).split('\n')) {
    const declaration = /^ {4}(\w+): (.+?) = Field\((.*)\)$/.exec(line);
    if (!declaration) {
      if (/^ {4}\w+\s*[:=]/.test(line)) throw new Error(`${dto}: 读不懂的字段声明 ${line.trim()}`);
      continue;
    }
    const [, name, type, constraints] = declaration;
    if (type !== 'str') throw new Error(`${dto}.${name}: 只支持 str 字段，实际是 ${type}`);
    const rule: FieldRule = { required: true, minLength: 0, maxLength: Infinity };
    for (const [key, value] of constraints.split(', ').map((part) => part.split('='))) {
      if (key === 'min_length') rule.minLength = Number(value);
      else if (key === 'max_length') rule.maxLength = Number(value);
      else if (key === 'default') rule.required = false;
      else throw new Error(`${dto}.${name}: 不认识的约束 ${key}`);
    }
    fields[name] = rule;
  }
  return fields;
}

interface BackendRoute {
  method: string;
  /** 路径模板，含 /auth 前缀，如 /auth/oauth/{provider} */
  template: string;
  requestDto: string | undefined;
  responseDto: string | undefined;
}

const authPrefix = /APIRouter\(prefix="([^"]+)"/.exec(authRoutesSource)?.[1] ?? '';
/** 后端 /auth 下的每条路由。按 @router. 装饰器切块逐条解析，一条路由缺了某项不会错拿下一条的。 */
const backendAuthRoutes: BackendRoute[] = authRoutesSource
  .split(/^@router\./m)
  .slice(1)
  .map((chunk) => ({
    method: /^\w+/.exec(chunk)?.[0] ?? '',
    template: authPrefix + (/"([^"]+)"/.exec(chunk)?.[1] ?? ''),
    requestDto: /payload: (\w+)/.exec(chunk)?.[1],
    responseDto: /response_model=ApiResponse\[(\w+)\]/.exec(chunk)?.[1],
  }));

function backendRouteFor(method: string, path: string): BackendRoute {
  const matches = backendAuthRoutes.filter(
    (route) =>
      route.method === method &&
      new RegExp(`^${route.template.replace(/\{\w+\}/g, '[^/]+')}$`).test(path),
  );
  if (matches.length !== 1) throw new Error(`后端没有唯一匹配 ${method} ${path} 的路由`);
  return matches[0];
}

const JSON_TYPE_OF: Record<string, string> = {
  str: 'string',
  int: 'number',
  bool: 'boolean',
  'Optional[str]': 'string | null',
  'Optional[datetime]': 'string | null',
};

/** 响应 DTO 的字段 → 它在 JSON 里的类型（写成 TS 的写法）。遇到不认识的 Python 类型直接报错。 */
function responseFields(dto: string): Record<string, string> {
  const fields: Record<string, string> = {};
  for (const line of dtoBody(dto).split('\n')) {
    const declaration = /^ {4}(\w+): ([^=]+?)(?: = .+)?$/.exec(line);
    if (!declaration) continue;
    const [, name, type] = declaration;
    if (!(type in JSON_TYPE_OF)) throw new Error(`${dto}.${name}: 不认识的类型 ${type}`);
    fields[name] = JSON_TYPE_OF[type];
  }
  return fields;
}

/** 前端源码里某个响应接口声明的字段 → 类型 */
function declaredFields(interfaceName: string): Record<string, string> {
  const body = new RegExp(`interface ${interfaceName} \\{([^}]*)\\}`).exec(
    authApiSource + tokenPairSource,
  )?.[1];
  if (body === undefined) throw new Error(`前端源码里找不到 interface ${interfaceName}`);
  return Object.fromEntries(
    [...body.matchAll(/^\s*(\w+)\??: ([^;]+);$/gm)].map(([, field, type]) => [field, type]),
  );
}

/** authApi 源码里的每一个 apiClient 调用：方法、路径（模板里的变量换成占位段）、声明的响应接口 */
const frontendAuthCalls = [
  ...authApiSource.matchAll(/apiClient\.(\w+)<ApiEnvelope<(\w+)>>\(\s*[`'"]([^`'"]+)[`'"]/g),
].map(([, method, responseInterface, path]) => ({
  method,
  responseInterface,
  path: path.replace(/\$\{\w+\}/g, 'x'),
}));

const backendOAuthProviders = [
  ...classBody(authRoutesSource, 'OAuthProvider(str, Enum)').matchAll(/^ {4}\w+ = "(\w+)"$/gm),
].map(([, value]) => value);

const loginRules = requestFields('LoginRequestDTO');

/** 后端按码点数长度；JS 的 .length 是 UTF-16 码元数 */
const codePoints = (text: string) => [...text].length;

function backendAcceptsLogin(input: Record<string, unknown>): boolean {
  return Object.entries(loginRules).every(([field, { minLength, maxLength }]) => {
    const value = input[field];
    if (typeof value !== 'string') return false;
    return codePoints(value) >= minLength && codePoints(value) <= maxLength;
  });
}

// ───────────────────────────── 测试装置 ─────────────────────────────

declare const setImmediate: (callback: () => void) => unknown;
const settle = () => new Promise<void>((resolve) => setImmediate(resolve));

function reply(config: InternalAxiosRequestConfig, data: unknown) {
  return {
    data: { code: 0, message: 'ok', data },
    status: 200,
    statusText: 'OK',
    headers: new AxiosHeaders(),
    config,
  };
}

function httpError(config: InternalAxiosRequestConfig, status: number, data: unknown): AxiosError {
  const response = { data, status, statusText: '', headers: new AxiosHeaders(), config };
  return new AxiosError(`HTTP ${status}`, AxiosError.ERR_BAD_REQUEST, config, null, response);
}

interface Exchange {
  method: string | undefined;
  url: string | undefined;
  body: unknown;
}

const asExchange = (config: InternalAxiosRequestConfig): Exchange => ({
  method: config.method,
  url: config.url,
  body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data,
});

const tokenPair = (accessToken: string, refreshToken: string) => ({
  access_token: accessToken,
  refresh_token: refreshToken,
  token_type: 'bearer',
  expires_in: 1800,
});
const userPayload = {
  id: 7,
  username: 'alice',
  email: 'alice@example.com',
  full_name: null,
  is_active: true,
  is_superuser: false,
};

/** 前端支持的全部联合登录 provider：把 vite-env.d.ts 里声明的每个 VITE_*_APP_ID 都配上，再问 getConfiguredOAuthProviders */
function allOAuthProviders(): OAuthProviderConfig[] {
  for (const [name] of viteEnvSource.matchAll(/VITE_[A-Z]+_APP_ID/g))
    vi.stubEnv(name, `cli_${name.toLowerCase()}`);
  return getConfiguredOAuthProviders();
}

/** authApi 的每个导出各调一次。新增导出不在这里登记，类型检查就过不了。 */
const sampleCalls: Record<keyof typeof authApi, () => Promise<unknown>> = {
  login: () => authApi.login({ username: 'alice', password: 'correct horse' }),
  loginWithGoogle: () => authApi.loginWithGoogle('google-auth-code'),
  loginWithOAuth: () => authApi.loginWithOAuth(backendOAuthProviders[0], 'oauth-auth-code'),
  fetchMe: () => authApi.fetchMe(),
};

interface Probe {
  name: string;
  call: () => Promise<unknown>;
  exchange: Exchange;
  issuesTokens: boolean;
}

/** 把 authApi 的每个导出真跑一遍，记下它打到哪里、带什么，以及它是不是"发 token"的调用（返回值是一对 token）。 */
async function probeAuthApi(): Promise<Probe[]> {
  const probes: Probe[] = [];
  for (const [name, call] of Object.entries(sampleCalls)) {
    let exchange: Exchange | undefined;
    apiClient.defaults.adapter = async (config) => {
      exchange = asExchange(config);
      return reply(config, { ...userPayload, ...tokenPair('probe-access', 'probe-refresh') });
    };
    const result = (await call()) as Record<string, unknown>;
    if (!exchange) throw new Error(`${name} 没有发请求`);
    const issuesTokens = 'accessToken' in result && 'refreshToken' in result;
    probes.push({ name, call, exchange, issuesTokens });
  }
  return probes;
}

/** authApi 里发 token 的调用：名字 → 调用。属性里按名字抽，失败时反例里看到的就是调用名。 */
async function tokenIssuers(): Promise<Record<string, Probe>> {
  const issuers = (await probeAuthApi()).filter((probe) => probe.issuesTokens);
  return Object.fromEntries(issuers.map((issuer) => [issuer.name, issuer]));
}

/** 像 main.tsx 那样（StrictMode + QueryClient + 真实路由树）把应用开在某个地址上。 */
function openApp(url: string) {
  const router = createRouter({
    routeTree,
    history: createMemoryHistory({ initialEntries: [url] }),
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    createElement(
      StrictMode,
      null,
      createElement(QueryClientProvider, { client }, createElement(RouterProvider, { router })),
    ),
  );
  const path = () => router.state.location.pathname.replace(/(.)\/$/, '$1');
  const matchedRouteIds = () => router.state.matches.map((match) => match.routeId as string);
  return { router, view, path, matchedRouteIds };
}

/** 等路由与随后的异步渲染都静下来（每一拍单独一个 act：路由的状态提交要等 act 退出才生效） */
async function settleApp(app: ReturnType<typeof openApp>): Promise<void> {
  for (let calm = 0; calm < 2; ) {
    await act(settle);
    calm = app.router.state.status === 'idle' ? calm + 1 : 0;
  }
}

const tokenArb = fc.stringMatching(/^[A-Za-z0-9_-]{1,24}(\.[A-Za-z0-9_-]{1,24}){0,2}$/);
const sessionArb = fc.record({ accessToken: tokenArb, refreshToken: tokenArb });
// OAuth 授权码：不透明字符串，可以含 URL 里要转义的字符。首字符限定为字母——见文末反例（纯数字等会被路由解析成别的类型）
const authCodeArb = fc
  .tuple(fc.stringMatching(/^[A-Za-z]$/), fc.string({ unit: 'grapheme', maxLength: 30 }))
  .map(([head, tail]) => head + tail)
  .filter((code) => !['true', 'false', 'null'].includes(code));

beforeEach(() => {
  clearSession();
  sessionStorage.clear();
  // jsdom 没实现 scrollTo，路由每次导航都会调它：换成空函数，免得刷一屏 "Not implemented"
  vi.spyOn(window, 'scrollTo').mockImplementation(() => undefined);
});

afterEach(() => {
  clearSession();
  sessionStorage.clear();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  apiClient.defaults.adapter = undefined;
});

describe('已修复的 bug → 属性', () => {
  // bug 4063c0e: 发 token 的端点自己返回 401（如密码错）时不能触发刷新（否则刷新 → 重放登录 → 递归）
  // "发 token 的调用"这一维是穷举：authApi 里每一个返回 token 的导出（运行时探出来的，不是手抄的清单）；已有会话这一维是抽样
  it('authApi 里每个发 token 的调用 × 任意已有会话：它自己的 401 不触发刷新、不重放、不动会话', async () => {
    const issuers = await tokenIssuers();
    expect(Object.keys(issuers)).not.toContain('fetchMe');
    expect(Object.keys(issuers).length).toBeGreaterThan(0);
    const refresh = vi.fn();
    vi.stubGlobal('fetch', refresh);

    await fc.assert(
      fc.asyncProperty(sessionArb, async (session) => {
        for (const [name, issuer] of Object.entries(issuers)) {
          refresh.mockClear();
          setSession(session);
          let sent = 0;
          apiClient.defaults.adapter = async (config) => {
            sent += 1;
            throw httpError(config, 401, { code: 20003, message: '用户名或密码错误', data: null });
          };

          const error: unknown = await issuer.call().catch((reason: unknown) => reason);

          expect(axios.isAxiosError(error) && error.response?.status, name).toBe(401);
          expect(sent, name).toBe(1);
          expect(refresh, name).not.toHaveBeenCalled();
          expect(getSession(), name).toBe(session);
        }
      }),
      { seed: SEED, numRuns: 30 },
    );
  });

  // bug 4063c0e: fetchMe 不接收 AbortSignal，React Query 取消查询（如登出清缓存）时 HTTP 请求照发
  it('任意用户载荷 × 信号的每种状态：fetchMe 把同一个 AbortSignal 交给传输层，已取消的信号不发请求', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.record({
          id: fc.integer(),
          username: fc.string(),
          email: fc.string(),
          full_name: fc.option(fc.string(), { nil: null }),
          is_active: fc.boolean(),
          is_superuser: fc.boolean(),
        }),
        fc.dictionary(fc.constantFrom('created_at', 'updated_at', 'password_hash'), fc.string()),
        fc.constantFrom('没传信号', '信号未取消', '信号已取消'),
        async (user, extra, signalState) => {
          const controller = new AbortController();
          const signal = signalState === '没传信号' ? undefined : controller.signal;
          if (signalState === '信号已取消') controller.abort();
          const seen: (AbortSignal | undefined)[] = [];
          apiClient.defaults.adapter = async (config) => {
            seen.push(config.signal as AbortSignal | undefined);
            return reply(config, { ...extra, ...user });
          };

          const outcome: unknown = await authApi.fetchMe(signal).catch((reason: unknown) => reason);

          if (signalState === '信号已取消') {
            expect(axios.isCancel(outcome)).toBe(true);
            expect(seen).toEqual([]);
            return;
          }
          expect(seen).toHaveLength(1);
          expect(seen[0]).toBe(signal);
          // 只映射这六个字段：后端多给的字段不会带进前端模型
          expect(outcome).toStrictEqual({
            id: user.id,
            username: user.username,
            email: user.email,
            fullName: user.full_name,
            isActive: user.is_active,
            isSuperuser: user.is_superuser,
          });
        },
      ),
      { seed: SEED, numRuns: 100 },
    );
  });
});

describe('不变量：登录表单与后端契约', () => {
  // invariant [TESTED]: 后端接受的登录输入，前端表单校验一定放行，并且原样提交（不裁剪空白、不改写）
  // 长度上限取自 backend/application/dto.py 的 LoginRequestDTO
  it('后端 LoginRequestDTO 接受的任意 用户名/密码：loginSchema 放行且输出与输入完全相同', () => {
    const fieldArb = (rule: FieldRule) =>
      fc.oneof(
        fc.string({ unit: 'grapheme', minLength: 1, maxLength: 40 }),
        fc.stringMatching(/^[ \t\u3000]{1,5}$/),
        fc.constantFrom(rule.minLength, rule.maxLength).map((length) => 'a'.repeat(length)),
        fc.constant('😀'.repeat(rule.maxLength)),
      );
    fc.assert(
      fc.property(
        fieldArb(loginRules.username),
        fieldArb(loginRules.password),
        (username, password) => {
          fc.pre(backendAcceptsLogin({ username, password }));

          const parsed = loginSchema.safeParse({ username, password });

          expect(parsed.success).toBe(true);
          expect(parsed.data).toStrictEqual({ username, password });
        },
      ),
      { seed: SEED, numRuns: 300 },
    );
  });

  // invariant [TESTED]: loginSchema 恰好接受"两个字段都是字符串、长度在后端 LoginRequestDTO 的范围内"的输入，多余字段不会进请求体
  // （表单放行的后端都收，后端收的表单都放行；长度按码点数，上限两侧的 ASCII 与表情都在取样里）
  it('任意形状的输入：loginSchema 通过 ⇔ 用户名和密码都是长度在后端范围内的字符串；通过时只留下这两个字段', () => {
    const valueArb = (rule: FieldRule) =>
      fc.oneof(
        fc.string(),
        fc.constantFrom('', ' ', undefined, null, 0, false),
        fc.anything(),
        fc
          .tuple(
            fc.constantFrom('a', '😀'),
            fc.constantFrom(rule.maxLength - 1, rule.maxLength, rule.maxLength + 1),
          )
          .map(([char, length]) => char.repeat(length)),
      );
    fc.assert(
      fc.property(
        fc.record(
          {
            username: valueArb(loginRules.username),
            password: valueArb(loginRules.password),
            remember: fc.boolean(),
          },
          { requiredKeys: [] },
        ),
        (input) => {
          const { username, password } = input;

          const parsed = loginSchema.safeParse(input);

          expect(parsed.success).toBe(backendAcceptsLogin(input));
          if (parsed.success) expect(parsed.data).toStrictEqual({ username, password });
        },
      ),
      { seed: SEED, numRuns: 300 },
    );
  });

  // invariant [TESTED]: 前端表单校验拒绝的输入 ⊇ 后端拒绝的输入（表单放行的，后端都收）
  // loginSchema 的长度上限照搬后端 LoginRequestDTO 的 max_length：超长输入在表单里就拦下，不用等后端 422
  for (const field of Object.keys(loginRules)) {
    it(`${field} 比后端上限多 1 个字符：loginSchema 不放行（与后端一致），提示里写的就是后端的上限`, () => {
      const { maxLength } = loginRules[field];
      for (const char of ['a', '😀']) {
        const input = {
          username: 'alice',
          password: 'secret',
          [field]: char.repeat(maxLength + 1),
        };

        const parsed = loginSchema.safeParse(input);

        expect(parsed.success).toBe(backendAcceptsLogin(input));
        expect(parsed.success).toBe(false);
        expect(parsed.error?.issues.map((issue) => issue.path)).toEqual([[field]]);
        expect(parsed.error?.issues[0].message).toContain(`最多 ${maxLength} 个字符`);
      }
    });
  }

  // invariant [TESTED; exhaustive over every authApi export + the refresh request, one sample call each]: 前端发往后端 /auth 的每一个请求体，字段名与后端该路由的 DTO 一致（多一个少一个都是 422）
  // 域 = authApi 里每个发 token 的调用（sampleCalls 手工登记，类型检查保证不漏，每个只跑一组样例参数）+ apiClient 的刷新请求；后端一侧的路由和 DTO 从源码读出
  // （afb374a 把 Google 登录的字段从 credential 改成 code，就是这条契约的一次变更）
  it('authApi 的每个发 token 调用与刷新请求：请求体字段恰好是后端对应 DTO 的字段', async () => {
    const issuers = Object.values(await tokenIssuers());
    const bodies: { path: string; body: unknown }[] = issuers.map(({ exchange }) => ({
      path: exchange.url ?? '',
      body: exchange.body,
    }));
    // 刷新请求走裸 fetch：让一个受保护请求 401 把它引出来
    setSession({ accessToken: 'expired', refreshToken: 'refresh-token' });
    apiClient.defaults.adapter = async (config) => {
      throw httpError(config, 401, null);
    };
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      bodies.push({
        path: url.replace(apiClient.defaults.baseURL ?? '', ''),
        body: JSON.parse(String(init.body)),
      });
      return new Response(null, { status: 503 });
    });
    await apiClient.get('/anything').catch(() => undefined);

    expect(bodies).toHaveLength(issuers.length + 1);
    for (const { path, body } of bodies) {
      // backendRouteFor：后端没有（或不止一条）匹配的 POST 路由就直接报错
      const rules = requestFields(backendRouteFor('post', path).requestDto ?? '');
      const sent = Object.keys(body as object);
      const required = Object.keys(rules).filter((field) => rules[field].required);
      expect(Object.keys(rules), `${path} 发了后端不认识的字段`).toEqual(
        expect.arrayContaining(sent),
      );
      expect(sent, `${path} 漏了后端必填的字段`).toEqual(expect.arrayContaining(required));
      for (const [field, value] of Object.entries(body as object)) {
        expect(typeof value, `${path} ${field}`).toBe('string');
        const length = codePoints(value as string);
        const { minLength, maxLength } = rules[field];
        expect(length >= minLength && length <= maxLength, `${path} ${field} 长度`).toBe(true);
      }
    }
  });

  // invariant [PROVED-EXHAUSTIVE]: 前端为每个 /auth 调用声明的响应字段，后端该路由的 response_model 里都有，且类型对得上
  // 域 = authApi 源码里的每一个 apiClient 调用 × 它声明的响应接口的每个字段。对照的是两边的类型声明（源码），不是线上响应
  it('authApi 每个调用声明的响应接口：每个字段在后端该路由的响应 DTO 里都有，类型一致', () => {
    expect(frontendAuthCalls).toHaveLength(Object.keys(sampleCalls).length);
    for (const { method, path, responseInterface } of frontendAuthCalls) {
      const { responseDto } = backendRouteFor(method, path);
      if (!responseDto) throw new Error(`${method} ${path}: 后端路由没有声明 response_model`);
      const backend = responseFields(responseDto);
      const declared = declaredFields(responseInterface);
      expect(Object.keys(declared).length, responseInterface).toBeGreaterThan(0);
      for (const [field, type] of Object.entries(declared)) {
        expect(backend[field], `${responseInterface}.${field} 对后端 ${responseDto}`).toBe(type);
      }
    }
  });

  // invariant [TESTED]: 登录路径与刷新路径对同一个 token 信封的解码结果相同（两处共用 lib/tokenPair，不能各解各的）
  // 发 token 的调用这一维穷举，信封内容抽样
  it('任意 token 信封：每个发 token 的调用得到的会话，与刷新路径写进 authStore 的会话相同', async () => {
    const issuers = await tokenIssuers();
    await fc.assert(
      fc.asyncProperty(tokenArb, tokenArb, async (access, refresh) => {
        const envelope = tokenPair(`new.${access}`, `new.${refresh}`);
        // 刷新路径：过期 token 的请求 401 → 刷新拿到这个信封 → 会话被写成解码结果
        setSession({ accessToken: 'expired', refreshToken: 'old-refresh' });
        apiClient.defaults.adapter = async (config) => {
          if (config.headers.get('Authorization') === `Bearer ${envelope.access_token}`)
            return reply(config, null);
          throw httpError(config, 401, null);
        };
        vi.stubGlobal('fetch', async () =>
          Response.json({ code: 0, message: 'ok', data: envelope }),
        );
        await apiClient.get('/anything');
        const fromRefresh = getSession();
        clearSession();

        // 登录路径：每个发 token 的调用拿到同一个信封
        apiClient.defaults.adapter = async (config) => reply(config, envelope);
        for (const [name, issuer] of Object.entries(issuers)) {
          expect(await issuer.call(), name).toStrictEqual(fromRefresh);
        }
      }),
      { seed: SEED, numRuns: 60 },
    );
  });

  // invariant [PROVED-STATIC]: dev 代理的默认目标端口 = 后端默认端口（vite.config.ts 与 backend/core/config.py 各写了一遍）
  it('vite dev 代理默认指向的端口与后端 PORT 默认值一致', () => {
    const proxyPort = /['"]http:\/\/localhost:(\d+)['"]/.exec(
      repoFile('frontend/vite.config.ts'),
    )?.[1];
    const backendPort = /^\s*PORT: int = Field\(default=(\d+)/m.exec(
      repoFile('backend/core/config.py'),
    )?.[1];
    expect(proxyPort).toBeDefined();
    expect(proxyPort).toBe(backendPort);
  });
});

describe('不变量：OAuth 跳转与回调', () => {
  // invariant [PROVED-EXHAUSTIVE]: 前端的每个联合登录 provider，后端 /auth/oauth/{provider} 都认；默认回调地址落在一条真实存在的前端路由上
  // 域 = OAuthProviderId 联合类型的全部成员（从源码读出），并核对配齐所有 VITE_*_APP_ID 后 getConfiguredOAuthProviders() 一个不落地给出了它们
  it('前端每个 OAuth provider：id 在后端 OAuthProvider 枚举里，默认回调路径是路由树里的一条路由', () => {
    const providers = allOAuthProviders();
    const declared = /type OAuthProviderId = ([^;]+);/.exec(oauthProvidersSource)?.[1] ?? '';
    expect(providers.map((config) => config.provider).sort()).toEqual(
      declared.match(/\w+/g)?.sort(),
    );
    const router = createRouter({ routeTree, history: createMemoryHistory() });
    const routePaths = Object.values(router.routesById).map((route) => route.fullPath as string);
    for (const config of providers) {
      expect(backendOAuthProviders).toContain(config.provider);
      const redirect = new URL(config.redirectUri);
      expect(redirect.origin).toBe(window.location.origin);
      expect(routePaths).toContain(redirect.pathname);
      expect(new URL(config.authorizeUrl).protocol).toBe('https:');
    }
  });

  // invariant [TESTED]: 发起授权时的地址构造
  it('任意 provider 配置：跳转地址 = 授权页原地址 + client_id / redirect_uri / response_type=code / state，原有参数不丢，state 与存下的一致', () => {
    const providers = allOAuthProviders();
    const own = ['client_id', 'redirect_uri', 'response_type', 'state'];
    // 授权页地址：任意 URL，可以已经带着查询参数——包括恰好与我们要写的同名的（那就必须覆盖，不能出现两份）
    const authorizeUrlArb = fc
      .tuple(fc.webUrl({ withQueryParameters: true, withFragments: true }), fc.subarray(own))
      .map(([base, preset]) => {
        const url = new URL(base);
        for (const name of preset) url.searchParams.append(name, 'stale');
        return url.toString();
      });
    fc.assert(
      fc.property(
        fc.record({
          provider: fc.constantFrom(...providers.map((config) => config.provider)),
          label: fc.string(),
          appId: fc.string({ unit: 'grapheme', minLength: 1, maxLength: 30 }),
          authorizeUrl: authorizeUrlArb,
          redirectUri: fc.webUrl({ withQueryParameters: true }),
        }),
        (config) => {
          const assign = vi.fn<(url: string) => void>();
          vi.stubGlobal('location', { assign });

          startOAuthRedirect(config);

          expect(assign).toHaveBeenCalledTimes(1);
          const target = new URL(assign.mock.calls[0][0]);
          const original = new URL(config.authorizeUrl);
          expect(target.origin + target.pathname + target.hash).toBe(
            original.origin + original.pathname + original.hash,
          );
          const state = takeStoredOAuthState();
          expect(own.map((name) => target.searchParams.getAll(name))).toEqual([
            [config.appId],
            [config.redirectUri],
            ['code'],
            [state],
          ]);
          expect(state?.startsWith(`${config.provider}:`)).toBe(true);
          expect(state?.length).toBeGreaterThan(config.provider.length + 9);
          const others = (url: URL) =>
            [...url.searchParams].filter(([name]) => !own.includes(name));
          expect(others(target)).toEqual(others(original));
        },
      ),
      { seed: SEED, numRuns: 200 },
    );
  });

  // invariant [TESTED]: state 每次不同、只能取一次（防重放）；没有 crypto.randomUUID 的环境（非安全上下文）下同样成立
  it('连续发起任意多次授权：每次的 state 都不同，存下的是最后一次，取出一次之后就没有了', () => {
    const [config] = allOAuthProviders();
    fc.assert(
      fc.property(fc.integer({ min: 1, max: 6 }), fc.boolean(), (starts, secureContext) => {
        vi.stubGlobal('location', { assign: () => undefined });
        if (!secureContext) vi.stubGlobal('crypto', {});
        const states = Array.from({ length: starts }, () => {
          startOAuthRedirect(config);
          return sessionStorage.getItem(sessionStorage.key(0) ?? '');
        });

        expect(new Set(states).size).toBe(starts);
        expect(sessionStorage.length).toBe(1);
        expect(takeStoredOAuthState()).toBe(states[starts - 1]);
        expect(takeStoredOAuthState()).toBeNull();
        expect(sessionStorage.length).toBe(0);
        vi.unstubAllGlobals();
      }),
      { seed: SEED, numRuns: 60 },
    );
  });

  // invariant [TESTED]: 可选的环境变量留空 = 没配，走默认值
  // APP_ID 用真值判断（留空 = 不启用）；AUTHORIZE_URL / REDIRECT_URI 同样：.env 里写了 key 没写值得到空串，不能拿空串去 new URL('')
  // 域 = 每个 provider 的这两个可选变量"没配 / 留空"的全部组合
  it('每个 provider 的 VITE_*_AUTHORIZE_URL / VITE_*_REDIRECT_URI 留空的每一种组合：配置与没配时相同，点登录按钮照常跳转', () => {
    const optional = allOAuthProviders().flatMap(({ provider }) =>
      ['AUTHORIZE_URL', 'REDIRECT_URI'].map((name) => `VITE_${provider.toUpperCase()}_${name}`),
    );
    for (const name of optional) vi.stubEnv(name, undefined);
    const unset = getConfiguredOAuthProviders();
    expect(unset.length).toBeGreaterThan(0);

    for (let blanks = 1; blanks < 2 ** optional.length; blanks += 1) {
      optional.forEach((name, bit) => vi.stubEnv(name, blanks & (2 ** bit) ? '' : undefined));

      const configs = getConfiguredOAuthProviders();

      expect(configs).toEqual(unset);
      for (const config of configs) {
        const assign = vi.fn<(url: string) => void>();
        vi.stubGlobal('location', { assign });
        startOAuthRedirect(config);
        expect(assign).toHaveBeenCalledTimes(1);
        vi.unstubAllGlobals();
      }
    }
  });

  // invariant [TESTED]: 防 CSRF 的 state 随机数来自密码学安全的随机源
  // crypto.randomUUID 只在安全上下文（https / localhost）里有；http 部署时用 crypto.getRandomValues，不退到 Math.random
  it('非安全上下文（没有 crypto.randomUUID，但有 getRandomValues）：state 只由 getRandomValues 给的字节决定，至少 128 位，不碰 Math.random', () => {
    const [config] = allOAuthProviders();
    const mathRandom = vi.spyOn(Math, 'random');
    /** 让 getRandomValues 依次吐出 entropy 里的字节，发起一次授权；返回存下的 state 和实际取走的字节数 */
    const stateFrom = (entropy: Uint8Array) => {
      let taken = 0;
      const getRandomValues = vi.fn(<T extends ArrayBufferView>(array: T): T => {
        const bytes = new Uint8Array(array.buffer, array.byteOffset, array.byteLength);
        bytes.set(entropy.subarray(taken, taken + bytes.length));
        taken += bytes.length;
        return array;
      });
      vi.stubGlobal('crypto', { getRandomValues });
      vi.stubGlobal('location', { assign: () => undefined });
      startOAuthRedirect(config);
      vi.unstubAllGlobals();
      expect(getRandomValues).toHaveBeenCalled();
      return { state: takeStoredOAuthState(), taken };
    };
    const entropyArb = fc.uint8Array({ minLength: 32, maxLength: 32 });
    fc.assert(
      fc.property(entropyArb, entropyArb, fc.boolean(), (bytes, others, same) => {
        const first = stateFrom(bytes);
        const second = stateFrom(same ? bytes : others);

        expect(first.taken).toBeGreaterThanOrEqual(16);
        expect(first.taken).toBeLessThanOrEqual(bytes.length);
        const sameBytes =
          String(bytes.subarray(0, first.taken)) ===
          String((same ? bytes : others).subarray(0, first.taken));
        // 字节相同 state 就相同（没有掺别的来源）；字节不同 state 就不同（编码不丢熵）
        expect(first.state === second.state).toBe(sameBytes);
        expect(mathRandom).not.toHaveBeenCalled();
      }),
      { seed: SEED, numRuns: 100 },
    );
  });

  // invariant [TESTED]: 回调页的 CSRF 校验（整条链路：真实 startOAuthRedirect → 模拟授权页带参跳回 → 真实路由 + OAuthCallbackScreen）
  //   换 token 当且仅当：本标签页发起过授权 ∧ 回调带回的 state 与当时存下的逐字相同 ∧ 带了 code
  //   其余情况一个请求都不发、不建立会话、显示失败态；无论成败，存下的 state 都被消耗掉
  //   成立时恰好换一次（StrictMode 下 effect 跑两遍也只一次，等回包期间也不会先显示失败态），provider 取自 state，code 原样送到后端；
  //   同一个回调地址再打开一次（刷新、后退）不会再换第二次
  // 判定表（provider × 是否发起过 × 带回的 state 的 5 种情况 × 有无 code × 后端收不收）每一格都跑；code 与"任意 state"的取值是抽样
  it('回调判定表的每一格 × 任意 code / state 取值：只有 state 与本次发起的一致且有 code 才换 token，且只换一次', async () => {
    const providers = allOAuthProviders();
    const RETURNED_STATES = ['原样带回', '没带', '差一位', '换 provider', '任意字符串'] as const;
    const cells = providers.flatMap((config) =>
      [true, false].flatMap((started) =>
        RETURNED_STATES.flatMap((returnedState) =>
          [true, false].flatMap((hasCode) =>
            [true, false].map((accepts) => ({
              config,
              started,
              returnedState,
              hasCode,
              accepts,
            })),
          ),
        ),
      ),
    );
    type Cell = (typeof cells)[number];

    async function checkCell(cell: Cell, someCode: string, strayState: string): Promise<void> {
      const { config, started, returnedState, hasCode, accepts } = cell;
      const where = `${config.provider} 发起过=${started} state=${returnedState} 有code=${hasCode} 后端接受=${accepts}`;
      clearSession();
      sessionStorage.clear();
      // 1. 发起授权（或者根本没发起过：别人塞来的回调链接）
      let issued = `${config.provider}:00000000-0000-4000-8000-000000000000`;
      if (started) {
        const assign = vi.fn<(url: string) => void>();
        vi.stubGlobal('location', { assign });
        startOAuthRedirect(config);
        vi.unstubAllGlobals();
        issued = new URL(assign.mock.calls[0][0]).searchParams.get('state') ?? '';
      }
      // 2. 授权页带着 code / state 跳回回调地址
      const otherProvider =
        providers.find((other) => other.provider !== config.provider)?.provider ?? 'x';
      const state = {
        原样带回: issued,
        没带: undefined,
        差一位: issued.replace(/.$/, (last) => (last === '0' ? '1' : '0')),
        '换 provider': issued.replace(/^[^:]+/, otherProvider),
        任意字符串: strayState,
      }[returnedState];
      const code = hasCode ? someCode : undefined;
      const query = new URLSearchParams({
        ...(code !== undefined && { code }),
        ...(state !== undefined && { state }),
      });
      const callbackUrl = `${new URL(config.redirectUri).pathname}?${query}`;
      const exchanges: Exchange[] = [];
      let backendReplies = () => {};
      const backendReplied = new Promise<void>((resolve) => {
        backendReplies = resolve;
      });
      apiClient.defaults.adapter = async (requestConfig) => {
        if (requestConfig.url === '/auth/me') return reply(requestConfig, userPayload);
        exchanges.push(asExchange(requestConfig));
        await backendReplied;
        if (accepts) return reply(requestConfig, tokenPair('issued-access', 'issued-refresh'));
        throw httpError(requestConfig, 401, {
          code: 30001,
          message: '授权码无效或已过期',
          data: null,
        });
      };
      const legitimate = started && state === issued && code !== undefined;
      const expectedExchanges = legitimate
        ? [{ method: 'post', url: `/auth/oauth/${config.provider}`, body: { code } }]
        : [];

      // 3. 回调页加载。后端还没回包的这段时间里，正当的回调只显示"进行中"，不能先闪一下失败态
      const app = openApp(callbackUrl);
      try {
        await settleApp(app);
        if (legitimate) {
          expect(screen.getByText('正在完成登录…')).toBeInTheDocument();
          expect(screen.queryByRole('heading', { name: '登录未完成' }), where).toBeNull();
        }
        backendReplies();
        await settleApp(app);

        expect(exchanges, where).toEqual(expectedExchanges);
        expect(takeStoredOAuthState(), where).toBeNull();
        if (legitimate && accepts) {
          expect(getSession(), where).toEqual({
            accessToken: 'issued-access',
            refreshToken: 'issued-refresh',
          });
          expect(app.path(), where).toBe('/');
        } else {
          expect(getSession(), where).toBeNull();
          expect(app.path(), where).toBe('/auth/callback');
          expect(screen.getByRole('heading', { name: '登录未完成' })).toBeInTheDocument();
          if (legitimate) expect(screen.getByText('授权码无效或已过期')).toBeInTheDocument();
        }
      } finally {
        app.view.unmount();
      }
      if (!legitimate) return;

      // 4. 同一个回调地址再打开一次：state 已经用掉，不会再换一次 token
      const replay = openApp(callbackUrl);
      try {
        await settleApp(replay);

        expect(exchanges, `${where}（重放）`).toEqual(expectedExchanges);
      } finally {
        replay.view.unmount();
      }
    }

    await fc.assert(
      fc.asyncProperty(
        authCodeArb,
        fc.string({ unit: 'grapheme', minLength: 1, maxLength: 40 }),
        async (someCode, strayState) => {
          for (const cell of cells) await checkCell(cell, someCode, strayState);
        },
      ),
      { seed: SEED, numRuns: 2 },
    );
  });
});

describe('不变量：路由守卫', () => {
  // 不需要登录就能看的路由。路由树里其余的每一条都必须有守卫——新增路由不加守卫、也不登记到这里，下面的测试就会红。
  const PUBLIC_ROUTE_IDS = ['/login/', '/auth/callback'];

  const routes = Object.values(
    createRouter({ routeTree, history: createMemoryHistory() }).routesById,
  )
    .filter((route) => route.id !== '__root__')
    .map((route) => ({
      id: route.id as string,
      url: (route.fullPath as string).replace(/\$\w+/g, '1'),
    }));

  // invariant [PROVED-EXHAUSTIVE]: 域 = 路由树里的每一条路由 × {未登录, 已登录}
  //   未登录：非公开路由一律落到 /login，它的组件不渲染，也不发任何请求
  //   已登录：/login 送回首页；其余路由原地打开
  //   每种组合导航都会停下来（/ ⇄ /login 两个守卫不会互相弹）
  it.each(routes.flatMap((route) => [false, true].map((signedIn) => ({ ...route, signedIn }))))(
    '路由 $id、已登录=$signedIn：守卫结果符合"公开路由清单"',
    async ({ id, url, signedIn }) => {
      expect(routes.map((route) => route.id)).toEqual(expect.arrayContaining(PUBLIC_ROUTE_IDS));
      if (signedIn) setSession({ accessToken: 'access', refreshToken: 'refresh' });
      const requests: Exchange[] = [];
      apiClient.defaults.adapter = async (config) => {
        requests.push(asExchange(config));
        return reply(config, userPayload);
      };

      const app = openApp(url);
      await settleApp(app);

      let expected = id;
      if (!signedIn && !PUBLIC_ROUTE_IDS.includes(id)) expected = '/login/';
      if (signedIn && id === '/login/') expected = '/';
      expect(app.matchedRouteIds()).toEqual(['__root__', expected]);
      if (!signedIn) expect(requests).toEqual([]);
    },
  );

  // invariant [TESTED]: 未登录时，任意地址（不存在的路径、多余的斜杠、.. 、编码、大小写变体、带查询串）都匹配不到非公开路由
  it('未登录访问任意地址：匹配到的只可能是公开路由（或什么都没匹配到）', async () => {
    const segmentArb = fc.oneof(
      fc.constantFrom(
        '',
        '.',
        '..',
        '%2e%2e',
        'login',
        'LOGIN',
        'auth',
        'callback',
        'index',
        '%2F',
        ...routes.map((route) => route.url.slice(1)),
      ),
      fc.string({ unit: 'grapheme', maxLength: 6 }).map(encodeURIComponent),
    );
    await fc.assert(
      fc.asyncProperty(
        fc.array(segmentArb, { maxLength: 4 }),
        fc.constantFrom('', '/', '?next=/', '?code=1&state=2', '#/'),
        async (segments, suffix) => {
          const router = createRouter({
            routeTree,
            history: createMemoryHistory({ initialEntries: [`/${segments.join('/')}${suffix}`] }),
          });

          await router.load();

          const matched = router.state.matches.map((match) => match.routeId as string);
          expect(
            matched.filter((id) => id !== '__root__' && !PUBLIC_ROUTE_IDS.includes(id)),
          ).toEqual([]);
        },
      ),
      { seed: SEED, numRuns: 300 },
    );
  });
});

describe('不变量：错误信息提取', () => {
  // invariant [TESTED]: 前端认"账号已停用"的依据就是后端 UserInactiveException 发出来的那个信封：403 + error.type
  // error.type 从后端源码读出；别的 403（网关、别的业务错误）、别的状态码上的同名 type、任何不是 axios 错误的值都不算
  it('任意错误值：isAccountDeactivated 为真 ⇔ 这是一个 403 响应且 error.type 是后端 UserInactiveException 的 error_type', () => {
    const exceptionsSource = repoFile('backend/domain/common/exceptions.py');
    const inactiveType = /error_type="(\w+)"/.exec(
      classBody(exceptionsSource, 'UserInactiveException(BusinessException)'),
    )?.[1];
    expect(inactiveType).toBeDefined();
    const config = { headers: new AxiosHeaders() } as InternalAxiosRequestConfig;
    const typeArb = fc.oneof(fc.constant(inactiveType), fc.string(), fc.jsonValue());
    fc.assert(
      fc.property(
        fc.oneof(
          // 后端的错误信封：各种状态码 × 各种 error.type
          fc
            .tuple(fc.oneof(fc.constant(403), fc.integer({ min: 400, max: 599 })), typeArb)
            .map(([status, type]) => ({
              error: httpError(config, status, {
                code: 30002,
                message: 'x',
                data: null,
                error: { type },
              }) as unknown,
              expected: status === 403 && type === inactiveType,
            })),
          // 403 但响应体不是信封（网关的 HTML、空体、error 不是对象）
          fc
            .oneof(
              fc.constantFrom(undefined, null, '', '<html>403 Forbidden</html>', 0, []),
              fc.record({ error: fc.oneof(fc.constant(null), fc.string(), fc.integer()) }),
            )
            .map((data) => ({ error: httpError(config, 403, data) as unknown, expected: false })),
          fc.constant({
            error: new AxiosError('Network Error', AxiosError.ERR_NETWORK, config) as unknown,
            expected: false,
          }),
          fc.anything().map((error) => ({ error, expected: false })),
        ),
        ({ error, expected }) => {
          expect(isAccountDeactivated(error)).toBe(expected);
        },
      ),
      { seed: SEED, numRuns: 300 },
    );
  });

  // invariant [TESTED]: extractAuthErrorMessage 是全函数：后端信封里的 message 原样返回，其余任何东西都得到兜底文案，从不抛错
  it('任意错误值：有后端 message 就返回它，否则返回兜底文案', () => {
    const config = { headers: new AxiosHeaders() } as InternalAxiosRequestConfig;
    const withBody = (status: number, data: unknown) => httpError(config, status, data);
    const messageArb = fc.string({ unit: 'grapheme', minLength: 1, maxLength: 40 });
    const fallbackArb = fc.string({ minLength: 1, maxLength: 20 });
    fc.assert(
      fc.property(
        fc.oneof(
          // 后端的错误信封
          fc.tuple(fc.integer({ min: 400, max: 599 }), messageArb).map(([status, message]) => ({
            error: withBody(status, {
              code: status,
              message,
              data: null,
              error: { type: 'x' },
            }) as unknown,
            expected: message as string | null,
          })),
          // 拿到了响应，但响应体不是信封（网关的 HTML、空体、没有 message 的 JSON）
          fc
            .oneof(
              fc.constantFrom(undefined, null, '', '<html>502 Bad Gateway</html>', 0, []),
              fc.dictionary(fc.constantFrom('detail', 'error', 'msg'), fc.jsonValue()),
            )
            .map((data) => ({ error: withBody(502, data) as unknown, expected: null })),
          // 没有响应的 axios 错误（断网、超时），以及根本不是 axios 错误的任何值
          fc.constant({
            error: new AxiosError('Network Error', AxiosError.ERR_NETWORK, config) as unknown,
            expected: null,
          }),
          fc.anything().map((error) => ({ error, expected: null })),
        ),
        fallbackArb,
        ({ error, expected }, fallback) => {
          expect(extractAuthErrorMessage(error, fallback)).toBe(expected ?? fallback);
        },
      ),
      { seed: SEED, numRuns: 300 },
    );
  });
});

describe('反例（不变量不成立；代码修好后这些测试会从"预期失败"变红，届时把 it.fails 改回 it）', () => {
  // invariant [COUNTEREXAMPLE; latent, depends on the provider's code format]: 授权页带回的 code 原样送到后端
  // TanStack Router 默认把查询参数按 JSON 解析：纯数字、true/false/null 等被解析成非字符串，validateSearch 把它当成"没带 code"丢掉
  for (const code of ['123456', '1e5', 'true', 'null']) {
    it.fails(
      `counterexample（潜在，取决于 provider 的 code 格式）: 授权码恰好是 ${code}（合法的不透明字符串）时，回调页报"缺少 code"，登录失败`,
      async () => {
        const [config] = allOAuthProviders();
        const assign = vi.fn<(url: string) => void>();
        vi.stubGlobal('location', { assign });
        startOAuthRedirect(config);
        vi.unstubAllGlobals();
        const state = new URL(assign.mock.calls[0][0]).searchParams.get('state') ?? '';
        const exchanges: Exchange[] = [];
        apiClient.defaults.adapter = async (requestConfig) => {
          if (requestConfig.url === '/auth/me') return reply(requestConfig, userPayload);
          exchanges.push(asExchange(requestConfig));
          return reply(requestConfig, tokenPair('issued-access', 'issued-refresh'));
        };

        const app = openApp(`/auth/callback?${new URLSearchParams({ code, state })}`);
        await settleApp(app);
        app.view.unmount();

        expect(exchanges).toEqual([
          { method: 'post', url: `/auth/oauth/${config.provider}`, body: { code } },
        ]);
      },
    );
  }
});
