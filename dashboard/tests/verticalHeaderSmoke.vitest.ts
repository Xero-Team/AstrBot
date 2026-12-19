import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import { defineComponent, nextTick, ref } from 'vue';
import VerticalHeader from '@/layouts/full/vertical-header/VerticalHeader.vue';
import { useCustomizerStore } from '@/stores/customizer';
import { mountWithVuetify } from './utils/mountWithVuetify';

const testState = vi.hoisted(() => ({
  routerPush: vi.fn(),
  logout: vi.fn(),
  setAstrBotVersion: vi.fn(),
  createEventSource: vi.fn(),
  getStartTime: vi.fn(() => -1),
  version: vi.fn(),
  commonStore: {
    startTime: -1,
    setAstrBotVersion: vi.fn(),
    createEventSource: vi.fn(),
    getStartTime: vi.fn(() => -1),
  },
}));

vi.mock('axios', () => ({
  default: {
    get: vi.fn(),
    create: vi.fn(() => ({
      defaults: {},
      interceptors: {
        request: { use: vi.fn() },
        response: { use: vi.fn() },
      },
    })),
    defaults: {},
  },
}));

vi.mock('vue-router', () => ({
  useRoute: () => ({
    path: '/welcome',
    fullPath: '/welcome',
    params: {},
  }),
}));

vi.mock('@/router', () => ({
  router: {
    push: testState.routerPush,
  },
}));

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({
    logout: testState.logout,
  }),
}));

vi.mock('@/stores/common', () => ({
  useCommonStore: () => testState.commonStore,
}));

vi.mock('@/utils/desktopRuntime', () => ({
  getDesktopRuntimeInfo: vi.fn(async () => ({
    bridge: undefined,
    hasDesktopRuntimeProbe: false,
    hasDesktopRestartCapability: false,
    isDesktopRuntime: false,
  })),
}));

vi.mock('@/api/v1', () => ({
  authApi: {
    updateAccount: vi.fn(async () => ({
      data: { status: 'ok', message: 'updated' },
    })),
  },
  statsApi: {
    version: testState.version,
    startTime: vi.fn(async () => ({
      data: { data: { start_time: 1 } },
    })),
  },
  updatesApi: {
    installPip: vi.fn(),
  },
}));

vi.mock('@/i18n/composables', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/i18n/composables')>();
  return {
    ...actual,
    useLanguageSwitcher: () => ({
      languageOptions: ref([
        { value: 'en-US', label: 'English', flag: 'EN' },
        { value: 'zh-CN', label: '中文', flag: 'ZH' },
      ]),
      currentLanguage: ref('en-US'),
      switchLanguage: vi.fn(async () => {}),
      locale: ref('en-US'),
    }),
  };
});

vi.mock('@/components/shared/Logo.vue', () => ({
  default: {
    template: '<div class="logo-stub"></div>',
  },
}));

vi.mock('@/components/shared/StyledMenu.vue', () => ({
  default: {
    template:
      '<div class="styled-menu-stub"><slot name="activator" :props="{}" /><slot /></div>',
  },
}));

const VerticalHeaderHost = defineComponent({
  name: 'VerticalHeaderHost',
  components: {
    VerticalHeader,
  },
  template: `
    <v-app>
      <v-layout>
        <VerticalHeader />
      </v-layout>
    </v-app>
  `,
});

function hasCriticalWarning(calls: unknown[][]) {
  const blockedWarnings = [
    'Translation key not found',
    'theme.global.name.value',
    'Unhandled error during execution',
  ];

  return calls.some((args) =>
    args.some((arg) =>
      blockedWarnings.some((warning) => String(arg).includes(warning)),
    ),
  );
}

describe('VerticalHeader smoke', () => {
  beforeEach(() => {
    testState.routerPush.mockReset();
    testState.logout.mockReset();
    testState.commonStore = {
      startTime: -1,
      setAstrBotVersion: vi.fn(),
      createEventSource: vi.fn(),
      getStartTime: vi.fn(() => -1),
    };
    localStorage.setItem('user', 'astrbot');
    localStorage.removeItem('change_pwd_hint');
    localStorage.removeItem('password_upgrade_required');
    testState.version.mockReset();
    testState.version.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          version: '4.26.2',
          dashboard_version: '4.26.2',
          change_pwd_hint: false,
          password_upgrade_required: false,
        },
      },
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('opens the account dialog without translation warnings', async () => {
    vi.spyOn(console, 'log').mockImplementation(() => {});
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});

    const wrapper = mountWithVuetify(VerticalHeaderHost, {
      global: {
        stubs: {
          VDialog: {
            props: ['modelValue'],
            template: '<div v-if="modelValue"><slot /></div>',
          },
          AboutPage: {
            template: '<div class="about-page-stub"></div>',
          },
        },
      },
    });

    await flushPromises();

    const accountTriggers = wrapper
      .findAll('.styled-menu-item')
      .filter((node) => node.text().includes('Modify Account'));
    expect(accountTriggers).toHaveLength(1);

    await accountTriggers[0].trigger('click');
    await flushPromises();

    expect(wrapper.text()).toContain('Modify Account');
    expect(hasCriticalWarning(warnSpy.mock.calls)).toBe(false);
    expect(hasCriticalWarning(errorSpy.mock.calls)).toBe(false);
  });

  it('dismisses a stale password warning when all backend hints are explicitly false', async () => {
    vi.spyOn(console, 'log').mockImplementation(() => {});
    localStorage.setItem('change_pwd_hint', 'true');
    localStorage.setItem('password_upgrade_required', 'true');

    const wrapper = mountWithVuetify(VerticalHeaderHost, {
      global: {
        stubs: {
          VDialog: {
            props: ['modelValue'],
            template:
              '<div class="account-dialog-stub" v-if="modelValue"><slot /></div>',
          },
        },
      },
    });

    await flushPromises();

    expect(wrapper.find('.account-dialog').exists()).toBe(false);
    expect(localStorage.getItem('change_pwd_hint')).toBeNull();
    expect(
      localStorage.getItem('password_upgrade_required'),
    ).toBeNull();
    wrapper.unmount();
  });

  it('keeps the stale password warning when hint fields are absent', async () => {
    vi.spyOn(console, 'log').mockImplementation(() => {});
    localStorage.setItem('change_pwd_hint', 'true');
    testState.version.mockResolvedValueOnce({
      data: {
        status: 'ok',
        data: {
          version: '4.26.2',
          dashboard_version: '4.26.2',
        },
      },
    });

    const wrapper = mountWithVuetify(VerticalHeaderHost, {
      global: {
        stubs: {
          VDialog: {
            props: ['modelValue'],
            template:
              '<div class="account-dialog-stub" v-if="modelValue"><slot /></div>',
          },
        },
      },
    });

    await flushPromises();

    expect(wrapper.find('.account-dialog').exists()).toBe(true);
    expect(localStorage.getItem('change_pwd_hint')).toBe('true');
    wrapper.unmount();
  });

  it('hides the Bot/Chat mode switch when chat navigation moves to the sidebar', async () => {
    vi.spyOn(console, 'log').mockImplementation(() => {});
    const wrapper = mountWithVuetify(VerticalHeaderHost);
    await flushPromises();

    expect(wrapper.find('.v-btn-toggle').exists()).toBe(true);

    const customizer = useCustomizerStore();
    customizer.SET_CHAT_NAVIGATION_IN_SIDEBAR(true);
    await nextTick();

    expect(wrapper.find('.v-btn-toggle').exists()).toBe(false);
    wrapper.unmount();
  });
});
