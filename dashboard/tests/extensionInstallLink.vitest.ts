import { flushPromises, mount } from '@vue/test-utils';
import { createPinia } from 'pinia';
import { defineComponent } from 'vue';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import vuetify from '@/plugins/vuetify';
import { mountWithVuetify } from './utils/mountWithVuetify';

const api = vi.hoisted(() => ({
  pluginApi: {
    list: vi.fn(),
    failed: vi.fn(),
    market: vi.fn(),
    sources: vi.fn(),
    createSource: vi.fn(),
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

const routeState = vi.hoisted(() => ({
  route: {
    path: '/extension',
    hash: '',
    params: {},
    query: {} as Record<string, unknown>,
    name: 'Extensions',
    fullPath: '/extension',
  },
  replace: vi.fn(),
}));

vi.mock('@/api/v1', () => api);

vi.mock('vue-router', async () => {
  const actual =
    await vi.importActual<typeof import('vue-router')>('vue-router');
  return {
    ...actual,
    useRoute: () => routeState.route,
    useRouter: () => ({
      push: vi.fn(),
      replace: routeState.replace,
    }),
  };
});

import { useExtensionPage } from '@/views/extension/useExtensionPage';

const CLOUD_REGISTRY = 'https://cloud.astrbot.app/api/v1/market/plugins.json';
const CUSTOM_REGISTRY = 'https://market.example/plugins.json';

const marketPayload = {
  $meta: { schema_version: 1 },
  'alice/astrbot_plugin_weather': {
    name: 'astrbot_plugin_weather',
    author: 'alice',
    desc: 'Weather plugin',
    repo: 'https://github.com/alice/astrbot_plugin_weather',
    version: '1.2.0',
  },
};

const customMarketPayload = {
  $meta: { schema_version: 1 },
  'market/astrbot_plugin_custom': {
    name: 'astrbot_plugin_custom',
    author: 'market',
    desc: 'Custom plugin',
    repo: 'https://github.com/market/astrbot_plugin_custom',
    version: '1.0.0',
  },
};

const defaultMarketPayload = {
  $meta: { schema_version: 1 },
  'default/astrbot_plugin_default': {
    name: 'astrbot_plugin_default',
    author: 'default',
    desc: 'Default plugin',
    repo: 'https://github.com/default/astrbot_plugin_default',
    version: '1.0.0',
  },
};

function setInstallLinkRoute(query: Record<string, unknown>, fullPath: string) {
  routeState.route = {
    path: '/extension',
    hash: '',
    params: {},
    query,
    name: 'Extensions',
    fullPath,
  };
}

const PageHarness = defineComponent({
  setup() {
    return { page: useExtensionPage() };
  },
  template: '<div />',
});

function mountPage() {
  return mountWithVuetify(PageHarness);
}

describe('extension install links', () => {
  beforeEach(() => {
    localStorage.clear();
    routeState.replace.mockReset().mockResolvedValue(undefined);
    api.pluginApi.list.mockResolvedValue({
      data: { status: 'ok', message: 'ok', data: [] },
    });
    api.pluginApi.failed.mockResolvedValue({
      data: { status: 'ok', data: {} },
    });
    api.pluginApi.market.mockResolvedValue({
      data: { status: 'ok', data: marketPayload },
    });
    api.pluginApi.sources.mockResolvedValue({
      data: {
        status: 'ok',
        data: { sources: [], default_registry_url: CLOUD_REGISTRY },
      },
    });
    api.pluginApi.createSource.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          sources: [{ name: 'market.example', url: CUSTOM_REGISTRY }],
        },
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

  it('previews a default-registry marketplace install link', async () => {
    const linkQuery = { market_plugin_id: 'alice/astrbot_plugin_weather' };
    setInstallLinkRoute(
      linkQuery,
      '/extension?market_plugin_id=alice%2Fastrbot_plugin_weather',
    );
    const wrapper = mountPage();
    await flushPromises();

    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    expect(routeState.replace).toHaveBeenCalledWith({
      path: '/extension',
      query: {},
      hash: '',
    });
    expect(page.dialog.value).toBe(true);
    expect(page.marketInstallLink.value).toMatchObject({
      pluginId: 'alice/astrbot_plugin_weather',
      registryUrl: null,
      needsSource: false,
      error: '',
    });
    expect(page.selectedMarketInstallPlugin.value?.name).toBe(
      'astrbot_plugin_weather',
    );
    expect(page.extension_url.value).toBe(
      'https://github.com/alice/astrbot_plugin_weather',
    );
    wrapper.unmount();
  });

  it('asks to add an unknown custom source before installing', async () => {
    setInstallLinkRoute(
      {
        market_plugin_id: 'alice/astrbot_plugin_weather',
        registry_url: CUSTOM_REGISTRY,
      },
      '/extension?market_plugin_id=alice%2Fastrbot_plugin_weather&registry_url=https%3A%2F%2Fmarket.example%2Fplugins.json',
    );
    const wrapper = mountPage();
    await flushPromises();

    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    expect(page.marketInstallLink.value).toMatchObject({
      registryUrl: CUSTOM_REGISTRY,
      needsSource: true,
      loading: false,
    });
    expect(page.selectedMarketInstallPlugin.value).toBeNull();
    expect(api.pluginApi.createSource).not.toHaveBeenCalled();

    await page.resolveMarketInstallLink(true);
    await flushPromises();

    expect(api.pluginApi.createSource).toHaveBeenCalledWith({
      name: 'market.example',
      url: CUSTOM_REGISTRY,
    });
    expect(api.pluginApi.market).toHaveBeenLastCalledWith({
      force_refresh: true,
      custom_registry: CUSTOM_REGISTRY,
    });
    expect(page.marketInstallLink.value?.needsSource).toBe(false);
    expect(page.selectedMarketInstallPlugin.value?.name).toBe(
      'astrbot_plugin_weather',
    );
    wrapper.unmount();
  });

  it('does not let a custom-registry link replace the default market cache', async () => {
    localStorage.setItem('selectedPluginSource', CUSTOM_REGISTRY);
    api.pluginApi.sources.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          sources: [{ name: 'market.example', url: CUSTOM_REGISTRY }],
          default_registry_url: CLOUD_REGISTRY,
        },
      },
    });
    api.pluginApi.market.mockImplementation(
      (params: { custom_registry?: string } | undefined) =>
        Promise.resolve({
          data: {
            status: 'ok',
            data: params?.custom_registry
              ? customMarketPayload
              : defaultMarketPayload,
          },
        }),
    );
    setInstallLinkRoute(
      {
        market_plugin_id: 'market/astrbot_plugin_custom',
        registry_url: CUSTOM_REGISTRY,
      },
      '/extension?market_plugin_id=market%2Fastrbot_plugin_custom&registry_url=https%3A%2F%2Fmarket.example%2Fplugins.json',
    );

    const pinia = createPinia();
    const first = mount(PageHarness, {
      global: { plugins: [pinia, vuetify] },
      attachTo: document.body,
    });
    await flushPromises();
    const firstPage = (
      first.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    expect(firstPage.selectedMarketInstallPlugin.value?.name).toBe(
      'astrbot_plugin_custom',
    );
    first.unmount();

    localStorage.removeItem('selectedPluginSource');
    setInstallLinkRoute({}, '/extension');
    api.pluginApi.market.mockClear();
    const second = mount(PageHarness, {
      global: { plugins: [pinia, vuetify] },
      attachTo: document.body,
    });
    await flushPromises();
    const secondPage = (
      second.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    expect(api.pluginApi.market).toHaveBeenCalledWith({
      force_refresh: undefined,
      custom_registry: undefined,
    });
    expect(secondPage.pluginMarketData.value.map((item) => item.name)).toEqual([
      'astrbot_plugin_default',
    ]);
    second.unmount();
  });

  it('prefills the URL installer for repository install links', async () => {
    setInstallLinkRoute(
      { install_url: 'https://github.com/alice/weather' },
      '/extension?install_url=https%3A%2F%2Fgithub.com%2Falice%2Fweather',
    );
    const wrapper = mountPage();
    await flushPromises();

    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    expect(page.dialog.value).toBe(true);
    expect(page.marketInstallLink.value).toBeNull();
    expect(page.extension_url.value).toBe('https://github.com/alice/weather');
    expect(page.uploadTab.value).toBe('url');
    wrapper.unmount();
  });
});
