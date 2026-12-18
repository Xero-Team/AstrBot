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
    api.pluginApi.failed.mockResolvedValue({
      data: { status: 'ok', data: {} },
    });
    api.pluginApi.updateMany.mockReset();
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
