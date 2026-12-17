import { createRouter, createWebHashHistory } from 'vue-router';
import MainRoutes from './MainRoutes';
import AuthRoutes from './AuthRoutes';
import ChatBoxRoutes from './ChatBoxRoutes';
import SharedRoutes from './SharedRoutes';
import { useRouterLoadingStore } from '@/stores/routerLoading';
import {
  getPluginInstallReturnUrl,
  hasPluginInstallLink,
} from '@/utils/pluginInstallLink';

export const router = createRouter({
  history: createWebHashHistory(import.meta.env.BASE_URL),
  routes: [MainRoutes, AuthRoutes, ChatBoxRoutes, SharedRoutes],
});

interface AuthStore {
  username: string;
  returnUrl: string | null;
  login(
    username: string,
    password: string,
    code?: string,
    trustDeviceToken?: boolean,
  ): Promise<void | 'totp_required' | 'upgrade_recovery_required'>;
  logout(): void;
  has_token(): boolean;
}

router.beforeEach(async (to, from) => {
  if (from.name && from.path !== to.path) {
    const loadingStore = useRouterLoadingStore();
    loadingStore.start();
  }

  const publicPages = ['/auth/login', '/auth/setup'];
  const authRequired = !publicPages.includes(to.path);
  const { useAuthStore } = await import('@/stores/auth');
  const auth: AuthStore = useAuthStore();

  // 如果用户已登录且试图访问登录页面，则重定向到首页
  if (to.path === '/auth/login' && auth.has_token()) {
    return getPluginInstallReturnUrl(router, to.query.redirect) || '/welcome';
  }

  const explicitlyPublic = to.matched.some(
    (record) => record.meta.requiresAuth === false,
  );
  if (authRequired && !explicitlyPublic && !auth.has_token()) {
    auth.returnUrl = to.fullPath;
    if (hasPluginInstallLink(to)) {
      return { path: '/auth/login', query: { redirect: to.fullPath } };
    }
    return '/auth/login';
  }
});

router.afterEach(() => {
  const loadingStore = useRouterLoadingStore();
  loadingStore.finish();
});
