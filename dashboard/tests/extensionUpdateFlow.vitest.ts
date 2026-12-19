import { flushPromises } from '@vue/test-utils';
import { createPinia } from 'pinia';
import { defineComponent, ref } from 'vue';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { mountWithVuetify } from './utils/mountWithVuetify';

const api = vi.hoisted(() => ({
  pluginApi: {
    list: vi.fn(),
    failed: vi.fn(),
    market: vi.fn(),
    sources: vi.fn(),
    bindSource: vi.fn(),
    update: vi.fn(),
    updateMany: vi.fn(),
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

vi.mock('@/composables/useDashboardStepUp', () => ({
  useDashboardStepUp: () => ({
    dialogOpen: ref(false),
    loading: ref(false),
    errorMessage: ref(''),
    requestStepUp: vi.fn(async () => 'step-up-token'),
    submitStepUp: vi.fn(),
    cancelStepUp: vi.fn(),
  }),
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
      query: {},
      name: 'Extensions',
      fullPath: '/extension',
    }),
    useRouter: () => ({
      push: vi.fn(),
      replace: vi.fn().mockResolvedValue(undefined),
    }),
  };
});

import { useExtensionPage } from '@/views/extension/useExtensionPage';

const PageHarness = defineComponent({
  setup() {
    return { page: useExtensionPage() };
  },
  template: '<div />',
});

function mountPage() {
  return mountWithVuetify(PageHarness, {
    global: { plugins: [createPinia()] },
  });
}

function setInstalledPlugin(page: ReturnType<typeof useExtensionPage>) {
  page.extension_data.data = [
    {
      name: 'plugin-alpha',
      version: '1.0.0',
      has_update: true,
      online_version: '2.0.0',
    },
  ];
}

describe('extension update flow', () => {
  beforeEach(() => {
    localStorage.clear();
    api.pluginApi.list.mockResolvedValue({
      data: { status: 'ok', message: 'ok', data: [] },
    });
    api.pluginApi.updateMany.mockReset();
    api.pluginApi.bindSource.mockReset();
    api.pluginApi.update.mockReset();
    api.pluginApi.sources.mockResolvedValue({
      data: { status: 'ok', data: { sources: [] } },
    });
    api.pluginApi.market.mockResolvedValue({
      data: { status: 'ok', data: {} },
    });
  });

  it('closes the update-all dialog after every plugin updates', async () => {
    const wrapper = mountPage();
    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    setInstalledPlugin(page);
    api.pluginApi.updateMany.mockResolvedValue({
      data: {
        status: 'ok',
        message: 'updated',
        data: { results: [{ name: 'plugin-alpha', status: 'ok' }] },
      },
    });

    page.showUpdateAllConfirm();
    expect(page.updateAllConfirmDialog.show).toBe(true);
    await page.updateAllExtensions();
    await flushPromises();

    expect(api.pluginApi.updateMany).toHaveBeenCalledWith(
      { names: ['plugin-alpha'] },
      'step-up-token',
    );
    expect(page.updateAllConfirmDialog.show).toBe(false);
    expect(page.updateAllError.value).toBe('');
  });

  it('keeps partial failures visible in the update-all dialog', async () => {
    const wrapper = mountPage();
    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    setInstalledPlugin(page);
    api.pluginApi.updateMany.mockResolvedValue({
      data: {
        status: 'ok',
        message: 'partial',
        data: {
          results: [
            { name: 'plugin-alpha', status: 'error', message: 'clone failed' },
          ],
        },
      },
    });

    page.showUpdateAllConfirm();
    await page.updateAllExtensions();
    await flushPromises();

    expect(page.updateAllConfirmDialog.show).toBe(true);
    expect(page.updateAllError.value).toContain('plugin-alpha: clone failed');
  });

  it('binds a custom market source before continuing a failed plugin update', async () => {
    const sourceUrl = 'https://market.example.com/registry.json';
    const repo = 'https://github.com/alice/astrbot_plugin_custom';
    const dirName = 'astrbot_plugin_custom_dir';
    const failedPlugin = {
      name: 'astrbot_plugin_custom',
      root_dir_name: dirName,
      repo,
      version: '1.0.0',
      activated: false,
      failed: true,
      error: 'load failed',
    };
    localStorage.setItem('selectedPluginSource', sourceUrl);
    api.pluginApi.list.mockResolvedValue({
      data: { status: 'ok', message: 'ok', data: [{ ...failedPlugin }] },
    });
    api.pluginApi.sources.mockResolvedValue({
      data: {
        status: 'ok',
        data: { sources: [{ name: 'Custom Market', url: sourceUrl }] },
      },
    });
    api.pluginApi.market.mockImplementation(
      async (params?: { custom_registry?: string }) => ({
        data: {
          status: 'ok',
          data:
            params?.custom_registry === sourceUrl
              ? {
                  custom_plugin: {
                    name: 'astrbot_plugin_custom',
                    author: 'alice',
                    repo,
                    version: '2.0.0',
                    download_url: 'https://market.example.com/custom.zip',
                  },
                }
              : {},
        },
      }),
    );
    api.pluginApi.bindSource.mockResolvedValue({
      data: { status: 'ok', message: '插件源已更新。', data: {} },
    });
    api.pluginApi.update.mockResolvedValue({
      data: { status: 'ok', message: '更新成功', data: {} },
    });

    const wrapper = mountPage();
    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    await flushPromises();
    await flushPromises();

    await page.updateExtension(failedPlugin.name, { failedDirName: dirName });
    await flushPromises();

    expect(page.updateConfirmDialog.show).toBe(false);
    expect(page.sourceBindingDialog.show).toBe(true);
    const marketCandidate = page.sourceBindingDialog.candidates.find(
      (candidate) =>
        candidate.install_method === 'market' &&
        candidate.registry_url === sourceUrl,
    );
    expect(marketCandidate).toMatchObject({
      registry_name: 'Custom Market',
      market_plugin_id: 'alice/astrbot_plugin_custom',
      repo,
    });
    expect(
      page.sourceBindingDialog.candidates.some(
        (candidate) => candidate.install_method === 'github',
      ),
    ).toBe(true);
    page.sourceBindingDialog.selectedKey = marketCandidate!.key;

    await page.confirmPluginSourceBinding();
    await flushPromises();

    expect(api.pluginApi.bindSource).toHaveBeenCalledWith(dirName, {
      install_method: 'market',
      registry_url: sourceUrl,
      market_plugin_id: 'alice/astrbot_plugin_custom',
    });
    expect(page.sourceBindingDialog.show).toBe(false);
    expect(page.updateConfirmDialog.show).toBe(true);
    expect(page.updateConfirmDialog.failedDirName).toBe(dirName);

    await page.confirmUpdatePlugin();
    await flushPromises();

    expect(api.pluginApi.update).toHaveBeenCalledWith(
      dirName,
      {},
      'step-up-token',
    );
    wrapper.unmount();
  });

  it('excludes failed plugins without a bound source from update-all', async () => {
    const pluginList = [
      {
        name: 'plugin-alpha',
        version: '1.0.0',
        has_update: true,
        online_version: '2.0.0',
      },
      {
        name: 'plugin-failed-unbound',
        root_dir_name: 'plugin_failed_unbound_dir',
        repo: 'https://github.com/example/plugin-failed-unbound',
        failed: true,
        has_update: true,
        online_version: '2.0.0',
      },
      {
        name: 'plugin-failed-bound',
        root_dir_name: 'plugin_failed_bound_dir',
        repo: 'https://github.com/example/plugin-failed-bound',
        failed: true,
        has_update: true,
        online_version: '2.0.0',
        install_source: {
          install_method: 'market',
          repo: 'https://github.com/example/plugin-failed-bound',
        },
      },
    ];
    api.pluginApi.list.mockResolvedValue({
      data: { status: 'ok', message: 'ok', data: pluginList },
    });
    api.pluginApi.updateMany.mockResolvedValue({
      data: {
        status: 'ok',
        message: 'updated',
        data: {
          results: [
            { name: 'plugin-alpha', status: 'ok' },
            { name: 'plugin_failed_bound_dir', status: 'ok' },
          ],
        },
      },
    });

    const wrapper = mountPage();
    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    await flushPromises();
    await flushPromises();
    page.extension_data.data = pluginList.map((plugin) => ({
      ...plugin,
      has_update: true,
    }));

    page.showUpdateAllConfirm();
    expect(page.updateAllConfirmDialog.show).toBe(true);
    await page.updateAllExtensions();
    await flushPromises();

    expect(api.pluginApi.updateMany).toHaveBeenCalledWith(
      { names: ['plugin-alpha', 'plugin_failed_bound_dir'] },
      'step-up-token',
    );
    wrapper.unmount();
  });

  it('shows a rejected update-all request inside the dialog', async () => {
    const wrapper = mountPage();
    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    setInstalledPlugin(page);
    api.pluginApi.updateMany.mockRejectedValue(new Error('network down'));

    page.showUpdateAllConfirm();
    await page.updateAllExtensions();
    await flushPromises();

    expect(page.updateAllConfirmDialog.show).toBe(true);
    expect(page.updateAllError.value).toContain('network down');
  });
});
