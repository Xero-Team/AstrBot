import { flushPromises } from '@vue/test-utils';
import { defineComponent } from 'vue';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { mountWithVuetify } from './utils/mountWithVuetify';

const api = vi.hoisted(() => ({
  pluginApi: {
    list: vi.fn(),
    failed: vi.fn(),
    market: vi.fn(),
    sources: vi.fn(),
  },
  statsApi: {
    version: vi.fn(),
  },
  commandApi: {
    list: vi.fn(),
  },
  logApi: {
    liveUrl: vi.fn(() => '/api/v1/log/live'),
  },
}));

vi.mock('@/api/v1', () => api);

vi.mock('vue-router', async () => {
  const actual =
    await vi.importActual<typeof import('vue-router')>('vue-router');
  return {
    ...actual,
    useRoute: () => ({
      path: '/extension',
      hash: '#market',
      params: {},
      query: {},
      name: 'Extensions',
      fullPath: '/extension#market',
    }),
    useRouter: () => ({
      push: vi.fn(),
      replace: vi.fn().mockResolvedValue(undefined),
    }),
  };
});

import { useExtensionPage } from '@/views/extension/useExtensionPage';

const CUSTOM_SOURCE_URL = 'https://market.example.com/registry.json';

describe('extension plugin source mount', () => {
  beforeEach(() => {
    api.pluginApi.list.mockResolvedValue({
      data: { status: 'ok', message: 'ok', data: [] },
    });
    api.pluginApi.failed.mockResolvedValue({
      data: { status: 'ok', data: {} },
    });
    api.pluginApi.market.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          custom_plugin: {
            name: 'astrbot_plugin_custom',
            desc: 'Custom source plugin',
            author: 'alice',
            repo: 'https://github.com/alice/astrbot_plugin_custom',
            version: '1.0.0',
            category: 'utility',
          },
        },
      },
    });
    api.pluginApi.sources.mockResolvedValue({
      data: {
        status: 'ok',
        data: { sources: [{ name: 'Custom', url: CUSTOM_SOURCE_URL }] },
      },
    });
    api.statsApi.version.mockResolvedValue({
      data: {
        status: 'ok',
        data: { version: '4.30.0', dashboard_version: '1.0.0' },
      },
    });
    api.commandApi.list.mockResolvedValue({
      data: { status: 'ok', data: { summary: { conflicts: 0 } } },
    });
  });

  it('loads the persisted custom source before fetching market data', async () => {
    localStorage.setItem('selectedPluginSource', CUSTOM_SOURCE_URL);
    let resolveSources!: (value: unknown) => void;
    api.pluginApi.sources.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveSources = resolve;
        }),
    );

    const Harness = defineComponent({
      setup() {
        return { page: useExtensionPage() };
      },
      template: '<div />',
    });
    const wrapper = mountWithVuetify(Harness);
    await flushPromises();

    expect(api.pluginApi.sources).toHaveBeenCalledTimes(1);
    expect(api.pluginApi.market).not.toHaveBeenCalled();

    resolveSources({
      data: {
        status: 'ok',
        data: { sources: [{ name: 'Custom', url: CUSTOM_SOURCE_URL }] },
      },
    });
    await flushPromises();

    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    expect(page.selectedSource.value).toBe(CUSTOM_SOURCE_URL);
    expect(api.pluginApi.market).toHaveBeenCalledWith({
      force_refresh: undefined,
      custom_registry: CUSTOM_SOURCE_URL,
    });
    expect(page.pluginMarketData.value).toHaveLength(1);
    expect(page.pluginMarketData.value[0]?.name).toBe('astrbot_plugin_custom');
    expect(page.marketCategoryItems.value).toMatchObject([
      { value: '', count: 1 },
    ]);

    wrapper.unmount();
  });
});
