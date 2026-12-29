import { defineStore } from 'pinia';
import {
  authApi,
  providerApi,
  statsApi,
  systemConfigApi,
  UPGRADE_RECOVERY_EVENT,
  UPGRADE_RECOVERY_TOKEN_KEY,
} from '@/api/v1';
import { useProviderModelSelection } from '@/composables/useProviderModelSelection';
import { resolveErrorMessage } from '@/utils/errorUtils';
import { getPluginInstallReturnUrl } from '@/utils/pluginInstallLink';

// Imported lazily so the router module (which reads this store in its guards)
// does not form a static import cycle with the store.
async function navigateTo(path: string): Promise<void> {
  const { router } = await import('@/router');
  await router.push(path);
}

interface AuthSessionData {
  username: string;
  token: string;
  password_upgrade_required?: boolean;
  change_pwd_hint?: boolean;
}

function toAuthSessionData(value: unknown): AuthSessionData {
  const source: Record<string, unknown> =
    value && typeof value === 'object'
      ? (value as Record<string, unknown>)
      : {};
  return {
    username: typeof source.username === 'string' ? source.username : '',
    token: typeof source.token === 'string' ? source.token : '',
    password_upgrade_required: Boolean(source.password_upgrade_required),
    change_pwd_hint: Boolean(source.change_pwd_hint),
  };
}

interface SystemConfigPayload {
  config?: {
    platform?: unknown[];
  };
}

interface ProviderRecord {
  provider_type?: string;
}

export const useAuthStore = defineStore('auth', {
  state: () => ({
    username: '',
    returnUrl: null as string | null,
  }),
  actions: {
    async finishAuthenticatedSession(data: AuthSessionData): Promise<void> {
      this.username = data.username;
      // The dashboard session token is persisted by design; logout clears it.
      // codeql[js/clear-text-storage-of-sensitive-data]
      localStorage.setItem('user', this.username);
      // codeql[js/clear-text-storage-of-sensitive-data]
      localStorage.setItem('token', data.token);
      const passwordUpgradeRequired = Boolean(data?.password_upgrade_required);
      const passwordWarning = Boolean(data?.change_pwd_hint);
      if (passwordWarning) {
        localStorage.setItem('change_pwd_hint', 'true');
      } else {
        localStorage.removeItem('change_pwd_hint');
      }
      if (passwordUpgradeRequired) {
        localStorage.setItem('password_upgrade_required', 'true');
      } else {
        localStorage.removeItem('password_upgrade_required');
      }

      const { router } = await import('@/router');
      const installReturnUrl = getPluginInstallReturnUrl(
        router,
        router.currentRoute.value.query.redirect || this.returnUrl,
      );
      this.returnUrl = null;
      if (passwordWarning) {
        await router.replace({
          path: '/auth/setup',
          query: { redirect: installReturnUrl },
        });
        return;
      }
      if (installReturnUrl) {
        await router.replace(installReturnUrl);
        return;
      }
      if (await this.checkOnboardingCompleted()) {
        await router.push('/dashboard');
      } else {
        await router.push('/welcome');
      }
    },
    async login(
      username: string,
      password: string,
      code?: string,
      trustDeviceToken = false,
    ): Promise<'totp_required' | 'upgrade_recovery_required' | void> {
      try {
        const res = await authApi.login({
          username,
          password,
          code,
          trust_device_flag: trustDeviceToken,
        });

        if (res.data.status === 'error') {
          throw new Error(String(res.data.message || ''));
        }

        const sessionToken = String(res.data.data?.token || '');
        if (sessionToken) {
          const versionRes = await statsApi.version({
            headers: {
              Authorization: `Bearer ${sessionToken}`,
            },
            validateStatus: () => true,
          });
          const versionData = versionRes.data?.data || {};
          const coreVersion = String(versionData.version || '')
            .trim()
            .replace(/^v/i, '');
          const dashboardVersion = String(versionData.dashboard_version || '')
            .trim()
            .replace(/^v/i, '');
          if (
            versionRes.status < 400 &&
            coreVersion &&
            dashboardVersion &&
            coreVersion !== dashboardVersion
          ) {
            sessionStorage.setItem(UPGRADE_RECOVERY_TOKEN_KEY, sessionToken);
            window.dispatchEvent(
              new CustomEvent(UPGRADE_RECOVERY_EVENT, {
                detail: {
                  version: versionData.version,
                  dashboard_version: versionData.dashboard_version,
                  blocking: true,
                },
              }),
            );
            return 'upgrade_recovery_required';
          }
        }

        await this.finishAuthenticatedSession(toAuthSessionData(res.data.data));
      } catch (error) {
        const typedError = error as {
          response?: {
            status?: number;
            data?: { data?: { totp_required?: boolean } };
          };
        };
        if (
          typedError.response?.status === 401 &&
          typedError.response?.data?.data?.totp_required
        ) {
          return 'totp_required';
        }
        const fallbackMessage =
          error instanceof Error ? error.message : String(error ?? '');
        throw new Error(resolveErrorMessage(error, fallbackMessage));
      }
    },
    async setup(
      username: string,
      password: string,
      confirmPassword: string,
    ): Promise<void> {
      try {
        const res = await authApi.setup({
          username,
          password,
          confirm_password: confirmPassword,
        });

        if (res.data.status === 'error') {
          throw new Error(String(res.data.message || ''));
        }

        await this.finishAuthenticatedSession(toAuthSessionData(res.data.data));
      } catch (error) {
        throw error instanceof Error ? error : new Error(String(error));
      }
    },
    async checkOnboardingCompleted(): Promise<boolean> {
      try {
        // 1. 检查平台配置
        const platformRes = await systemConfigApi.get();
        const systemConfig =
          (platformRes.data.data as SystemConfigPayload | undefined)?.config ||
          {};
        const hasPlatform = (systemConfig.platform || []).length > 0;
        if (!hasPlatform) return false;

        // 2. 检查提供者配置
        const providerRes = await providerApi.schema();
        const providers = Array.isArray(providerRes.data.data?.providers)
          ? (providerRes.data.data.providers as ProviderRecord[])
          : [];
        const hasProvider = providers.some((provider) => {
          return provider.provider_type === 'chat_completion';
        });

        return hasProvider;
      } catch (e) {
        console.error('Failed to check onboarding status:', e);
        return false;
      }
    },
    logout() {
      this.username = '';
      useProviderModelSelection().setSelection('');
      try {
        localStorage.removeItem('user');
        localStorage.removeItem('token');
        localStorage.removeItem('change_pwd_hint');
        localStorage.removeItem('password_upgrade_required');
        for (let index = localStorage.length - 1; index >= 0; index--) {
          const key = localStorage.key(index);
          if (key?.startsWith('chat.sessionProvider.')) {
            localStorage.removeItem(key);
          }
        }
      } catch {
        // Storage availability must not prevent logout or the in-memory reset.
      }
      void authApi.logout().catch(() => undefined);
      void navigateTo('/auth/login');
    },
    has_token(): boolean {
      return Boolean(localStorage.getItem('token'));
    },
  },
});
