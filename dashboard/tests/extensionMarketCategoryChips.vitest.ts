import { flushPromises } from '@vue/test-utils';
import { defineComponent, ref } from 'vue';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import MarketPluginsTab from '@/views/extension/MarketPluginsTab.vue';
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

vi.mock('@/components/extension/MarketPluginCard.vue', () => ({
  default: {
    props: ['plugin'],
    template: '<div class="market-plugin-card-stub">{{ plugin.name }}</div>',
  },
}));

vi.mock('@/components/extension/PluginSortControl.vue', () => ({
  default: {
    props: ['modelValue', 'items', 'label', 'order'],
    template: '<div class="plugin-sort-control-stub">{{ label }}</div>',
  },
}));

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

function mountMarketTab(state: Record<string, unknown>) {
  return mountWithVuetify(MarketPluginsTab, {
    props: {
      state: {
        tm: (key: string) => key,
        router: { push: vi.fn() },
        activeTab: ref('market'),
        pluginMarketData: ref([]),
        loading_: ref(false),
        currentPage: ref(1),
        customSources: ref([]),
        selectedSource: ref(null),
        showPluginFullName: ref(false),
        marketSearch: ref(''),
        refreshingMarket: ref(false),
        sortBy: ref('default'),
        sortOrder: ref('desc'),
        marketCategoryFilter: ref(''),
        marketCategoryItems: ref([]),
        randomPlugins: ref([]),
        refreshRandomPlugins: vi.fn(),
        totalPages: ref(1),
        paginatedPlugins: ref([]),
        openInstallDialog: vi.fn(),
        handleInstallPlugin: vi.fn(),
        openSourceManagerDialog: vi.fn(),
        refreshPluginMarket: vi.fn(),
        ...state,
      },
    },
  });
}

describe('extension market category chips', () => {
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
          $meta: { categories: [] },
          plugin_a: {
            name: 'plugin_a',
            author: 'alice',
            repo: 'https://github.com/alice/plugin_a',
            version: '1.0.0',
            category: 'missing',
          },
          plugin_b: {
            name: 'plugin_b',
            author: 'bob',
            repo: 'https://github.com/bob/plugin_b',
            version: '1.0.0',
          },
        },
      },
    });
    api.pluginApi.sources.mockResolvedValue({
      data: { status: 'ok', data: { sources: [] } },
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

  it('keeps the All chip when market data has no usable categories', async () => {
    const Harness = defineComponent({
      setup() {
        return { page: useExtensionPage() };
      },
      template: '<div />',
    });
    const wrapper = mountWithVuetify(Harness);
    await flushPromises();

    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    expect(page.marketCategoryItems.value).toHaveLength(1);
    expect(page.marketCategoryItems.value[0]).toMatchObject({
      value: '',
      count: 2,
    });

    wrapper.unmount();
  });

  it('hides the category toggle when only the All chip remains', async () => {
    const scrollWidthSpy = vi
      .spyOn(Element.prototype, 'scrollWidth', 'get')
      .mockImplementation(function (this: Element) {
        return this.classList.contains('market-category-chips-scroll')
          ? 480
          : 0;
      });
    const clientWidthSpy = vi
      .spyOn(Element.prototype, 'clientWidth', 'get')
      .mockImplementation(function (this: Element) {
        return this.classList.contains('market-category-chips') ? 200 : 0;
      });

    const marketCategoryItems = ref([
      { value: '', label: 'All', count: 3 },
      { value: 'utility', label: 'Utility', count: 2 },
      { value: 'ai', label: 'AI', count: 1 },
    ]);
    const wrapper = mountMarketTab({ marketCategoryItems });

    expect(wrapper.find('.market-category-chips-toggle').exists()).toBe(false);

    marketCategoryItems.value = [...marketCategoryItems.value];
    await flushPromises();
    expect(wrapper.find('.market-category-chips-toggle').exists()).toBe(true);

    await wrapper.find('.market-category-chips-toggle').trigger('click');
    await flushPromises();
    expect(wrapper.find('.market-category-chips-toggle').exists()).toBe(true);

    marketCategoryItems.value = [{ value: '', label: 'All', count: 3 }];
    await flushPromises();
    expect(wrapper.find('.market-category-chips-toggle').exists()).toBe(false);

    scrollWidthSpy.mockRestore();
    clientWidthSpy.mockRestore();
    wrapper.unmount();
  });

  it('mounts with a single All chip without showing the toggle', async () => {
    const response = mountMarketTab({
      marketCategoryItems: ref([{ value: '', label: 'All', count: 2 }]),
    });

    const marketCategoryItems = response.vm.$props.state.marketCategoryItems;
    marketCategoryItems.value = [...marketCategoryItems.value];
    await flushPromises();

    expect(response.find('.market-category-chips-toggle').exists()).toBe(false);
    response.unmount();
  });
});
