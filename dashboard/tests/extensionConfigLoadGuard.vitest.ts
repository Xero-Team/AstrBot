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
    config: vi.fn(),
    updateConfig: vi.fn(),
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
  return mountWithVuetify(PageHarness);
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe('extension config load guard', () => {
  beforeEach(() => {
    localStorage.clear();
    api.pluginApi.list.mockResolvedValue({
      data: { status: 'ok', message: 'ok', data: [] },
    });
    api.pluginApi.market.mockResolvedValue({
      data: { status: 'ok', data: {} },
    });
    api.pluginApi.sources.mockResolvedValue({
      data: { status: 'ok', data: { sources: [] } },
    });
    api.pluginApi.config.mockReset();
    api.pluginApi.updateConfig.mockReset();
    api.statsApi.version.mockResolvedValue({
      data: { status: 'ok', data: { version: '4.30.0' } },
    });
    api.commandApi.list.mockResolvedValue({
      data: { status: 'ok', data: { summary: { conflicts: 0 } } },
    });
  });

  it('blocks saving while loading and enables saving after a successful load', async () => {
    const wrapper = mountPage();
    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    const pending = deferred<{
      data: {
        status: string;
        data: {
          metadata: Record<string, unknown>;
          config: Record<string, unknown>;
          i18n: Record<string, unknown>;
          log_level: string;
        };
      };
    }>();
    api.pluginApi.config.mockReturnValue(pending.promise);

    const opening = page.openExtensionConfig('plugin-alpha');
    expect(page.configDialog.value).toBe(true);
    expect(page.configLoading.value).toBe(true);
    expect(page.canSaveConfig.value).toBe(false);
    await page.updateConfig();
    expect(api.pluginApi.updateConfig).not.toHaveBeenCalled();

    pending.resolve({
      data: {
        status: 'ok',
        data: {
          metadata: { plugin: { type: 'object' } },
          config: { enabled: true },
          i18n: {},
          log_level: 'INFO',
        },
      },
    });
    await opening;
    await flushPromises();

    expect(page.configLoading.value).toBe(false);
    expect(page.configLoadError.value).toBe('');
    expect(page.canSaveConfig.value).toBe(true);
  });

  it('surfaces non-ok and rejected loads without enabling saving', async () => {
    const wrapper = mountPage();
    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    api.pluginApi.config.mockResolvedValueOnce({
      data: { status: 'error', message: 'load failed', data: {} },
    });

    await page.openExtensionConfig('plugin-alpha');

    expect(page.configLoading.value).toBe(false);
    expect(page.configLoadError.value).toBe('load failed');
    expect(page.canSaveConfig.value).toBe(false);

    api.pluginApi.config.mockRejectedValueOnce(new Error('network down'));
    await page.openExtensionConfig('plugin-alpha');

    expect(page.configLoading.value).toBe(false);
    expect(page.configLoadError.value).toContain('network down');
    expect(page.canSaveConfig.value).toBe(false);
  });

  it('never enables saving when metadata is null', async () => {
    const wrapper = mountPage();
    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    api.pluginApi.config.mockResolvedValue({
      data: {
        status: 'ok',
        data: { metadata: null, config: null, i18n: {}, log_level: null },
      },
    });

    await page.openExtensionConfig('plugin-no-config');
    await flushPromises();

    expect(page.extension_config.metadata).toBeNull();
    expect(page.canSaveConfig.value).toBe(false);
    await page.updateConfig();
    expect(api.pluginApi.updateConfig).not.toHaveBeenCalled();
  });

  it('discards a stale response when another plugin is opened', async () => {
    const wrapper = mountPage();
    const page = (
      wrapper.vm as unknown as { page: ReturnType<typeof useExtensionPage> }
    ).page;
    const first = deferred<{ data: { status: string; data: unknown } }>();
    const second = deferred<{ data: { status: string; data: unknown } }>();
    api.pluginApi.config
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const firstOpen = page.openExtensionConfig('plugin-one');
    const secondOpen = page.openExtensionConfig('plugin-two');
    second.resolve({
      data: {
        status: 'ok',
        data: {
          metadata: { plugin: { type: 'object' } },
          config: { second: true },
          i18n: {},
          log_level: null,
        },
      },
    });
    await secondOpen;
    first.resolve({
      data: {
        status: 'ok',
        data: {
          metadata: { plugin: { type: 'object' } },
          config: { first: true },
          i18n: {},
          log_level: null,
        },
      },
    });
    await firstOpen;
    await flushPromises();

    expect(page.extension_config.config).toEqual({ second: true });
    expect(page.configLoading.value).toBe(false);
  });
});
