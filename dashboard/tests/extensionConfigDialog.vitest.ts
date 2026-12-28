import { flushPromises } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { mountWithVuetify } from './utils/mountWithVuetify';

const api = vi.hoisted(() => {
  const ok = { data: { status: 'ok', data: {}, message: '' } };
  const makeApi = () =>
    new Proxy(
      {},
      {
        get(_target, prop) {
          if (prop === 'then') return undefined;
          return vi.fn().mockResolvedValue(ok);
        },
      },
    );
  const pluginApi = {
    list: vi.fn(),
    failed: vi.fn(),
    market: vi.fn(),
    sources: vi.fn(),
    config: vi.fn(),
    updateConfig: vi.fn(),
    update: vi.fn(),
    updateMany: vi.fn(),
    bindSource: vi.fn(),
  };
  return {
    api: {
      pluginApi,
      pluginDashboardApi: makeApi(),
      statsApi: makeApi(),
      commandApi: makeApi(),
      logApi: makeApi(),
    },
  };
});

vi.mock('@/api/v1', () => api.api);
vi.mock('@guolao/vue-monaco-editor', () => ({
  VueMonacoEditor: { template: '<div class="monaco-stub"></div>' },
}));
vi.mock('@/utils/monacoLoader', () => ({}));
vi.mock('@/utils/confirmDialog', () => ({
  askForConfirmation: vi.fn().mockResolvedValue(true),
  useConfirmDialog: () => undefined,
}));
vi.mock('vue-router', async () => {
  const actual =
    await vi.importActual<typeof import('vue-router')>('vue-router');
  return {
    ...actual,
    useRoute: () => ({
      path: '/extension',
      hash: '',
      params: {},
      query: { open_config: 'plugin-alpha' },
      name: 'Extensions',
      fullPath: '/extension',
    }),
    useRouter: () => ({
      push: vi.fn(),
      replace: vi.fn().mockResolvedValue(undefined),
    }),
    onBeforeRouteLeave: vi.fn(),
  };
});

import ExtensionPage from '@/views/ExtensionPage.vue';

const stubs = {
  PluginDetailPage: { template: '<div />' },
  InstalledPluginsTab: { template: '<div />' },
  MarketPluginsTab: { template: '<div />' },
  ComponentPanel: { template: '<div />' },
  SkillsSection: { template: '<div />' },
  McpServersSection: { template: '<div />' },
  ReadmeDialog: { template: '<div />' },
  UninstallConfirmDialog: { template: '<div />' },
  ProxySelector: { template: '<div />' },
  DashboardStepUpDialog: { template: '<div />' },
};

function dialogCardText() {
  const card = document.querySelector('.extension-config-dialog__card');
  if (!card) throw new Error('config dialog did not render');
  return card;
}

describe('extension config dialog presentation', () => {
  beforeEach(() => {
    localStorage.clear();
    api.api.pluginApi.list.mockResolvedValue({
      data: {
        status: 'ok',
        message: 'ok',
        data: [
          {
            name: 'plugin-alpha',
            display_name: 'Alpha Display',
            i18n: {
              'en-US': {
                metadata: { display_name: 'Alpha Localized' },
              },
            },
          },
        ],
      },
    });
    api.api.pluginApi.sources.mockResolvedValue({
      data: { status: 'ok', data: { sources: [] } },
    });
    api.api.pluginApi.market.mockResolvedValue({
      data: { status: 'ok', data: {} },
    });
    api.api.pluginApi.config.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          metadata: {
            'plugin-alpha': { type: 'object', items: {} },
          },
          config: {},
          i18n: {
            'en-US': {
              config: { enabled: { description: 'Enabled' } },
            },
          },
          log_level: 'INFO',
        },
      },
    });
  });

  it('uses the localized plugin display name and hides an empty config divider', async () => {
    const wrapper = mountWithVuetify(ExtensionPage, {
      global: { stubs },
    });
    await flushPromises();

    const card = dialogCardText();
    expect(card.querySelector('.v-card-title')?.textContent).toContain(
      'Alpha Localized Configuration',
    );
    expect(card.querySelectorAll('.v-divider')).toHaveLength(0);

    wrapper.unmount();
  });

  it('shows the configured fields and divider when metadata has items', async () => {
    api.api.pluginApi.config.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          metadata: {
            'plugin-alpha': {
              type: 'object',
              items: {
                enabled: {
                  type: 'bool',
                  description: 'Enabled',
                  default: true,
                },
              },
            },
          },
          config: { enabled: true },
          i18n: {},
          log_level: null,
        },
      },
    });
    const wrapper = mountWithVuetify(ExtensionPage, {
      global: { stubs },
    });
    await flushPromises();

    const card = dialogCardText();
    expect(card.querySelector('.v-card-title')?.textContent).toContain(
      'Alpha Localized Configuration',
    );
    expect(card.querySelectorAll('.v-divider')).toHaveLength(1);

    wrapper.unmount();
  });
});
