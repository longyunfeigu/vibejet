import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import { GoogleOAuthProvider } from '@react-oauth/google';
import { QueryClientProvider } from '@tanstack/react-query';
import { createRouter, RouterProvider } from '@tanstack/react-router';
import { Toaster } from 'sonner';

import { queryClient } from '@/lib/queryClient';

import { routeTree } from './routeTree.gen';

// 自托管字体(替代 Google Fonts，去掉渲染阻塞的外链)：只导入实际使用的字族与字重——
// DESIGN.md 字重上限 600、src/ 内仅用到 font-medium(500)/font-semibold(600)。
// @fontsource/geist-sans 注册族名为 'Geist Sans'(index.css 的 --font-sans 已加该别名回退)。
// 西文字体的声明只有几条，留在入口 CSS；CJK 的声明体积大，见 fonts-cjk.ts。
import '@fontsource/geist-sans/400.css';
import '@fontsource/geist-sans/500.css';
import '@fontsource/geist-sans/600.css';
import '@fontsource/geist-mono/600.css';
import '@fontsource/instrument-serif/400-italic.css';
import './index.css';

// 加载失败（断网、发版后旧页面引用旧文件）时继续用系统中文字体，不当成错误
void import('./fonts-cjk').catch(() => undefined);

const router = createRouter({
  routeTree,
  defaultPreload: 'intent',
});

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router;
  }
}

const rootElement = document.getElementById('root');
if (!rootElement) throw new Error('Root element #root not found');

const googleClientId = import.meta.env.VITE_GOOGLE_CLIENT_ID;

const app = (
  <QueryClientProvider client={queryClient}>
    <RouterProvider router={router} />
    <Toaster position="top-center" richColors />
  </QueryClientProvider>
);

createRoot(rootElement).render(
  <StrictMode>
    {googleClientId ? (
      <GoogleOAuthProvider clientId={googleClientId}>{app}</GoogleOAuthProvider>
    ) : (
      app
    )}
  </StrictMode>,
);
