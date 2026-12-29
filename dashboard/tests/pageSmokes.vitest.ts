import { beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import ConfigPage from '@/views/ConfigPage.vue';
import PlatformPage from '@/views/PlatformPage.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const testState = vi.hoisted(() => ({
  routerPushMock: vi.fn(),
  routerReplaceMock: vi.fn(),
  configProfileListMock: vi.fn(),
  configProfileGetMock: vi.fn(),
  configProfileUpdateMock: vi.fn(),
  configProfileCreateMock: vi.fn(),
  configProfileDeleteMock: vi.fn(),
  configProfileRenameMock: vi.fn(),
  systemConfigGetMock: vi.fn(),
  systemConfigUpdateMock: vi.fn(),
  systemConfigRuntimeMock: vi.fn(),
  botStatsMock: vi.fn(),
  botDeleteMock: vi.fn(),
  botSetEnabledMock: vi.fn(),
  fileTokenUrlMock: vi.fn(),
  unsavedDialogResponseMock: vi.fn(async () => true),
}));

vi.mock('vue-router', async () => {
  const actual =
    await vi.importActual<typeof import('vue-router')>('vue-router');
  return {
    ...actual,
    useRoute: () => ({
      fullPath: '/config#normal',
      path: '/config',
    }),
    useRouter: () => ({
      push: testState.routerPushMock,
      replace: testState.routerReplaceMock,
    }),
    onBeforeRouteLeave: vi.fn(),
  };
});

vi.mock('@/api/v1', () => ({
  configProfileApi: {
    list: testState.configProfileListMock,
    get: testState.configProfileGetMock,
    update: testState.configProfileUpdateMock,
    create: testState.configProfileCreateMock,
    delete: testState.configProfileDeleteMock,
    rename: testState.configProfileRenameMock,
  },
  systemConfigApi: {
    get: testState.systemConfigGetMock,
    update: testState.systemConfigUpdateMock,
    runtime: testState.systemConfigRuntimeMock,
  },
  botApi: {
    stats: testState.botStatsMock,
    delete: testState.botDeleteMock,
    setEnabled: testState.botSetEnabledMock,
  },
  fileApi: {
    tokenUrl: testState.fileTokenUrlMock,
  },
}));

vi.mock('@/components/config/AstrBotCoreConfigWrapper.vue', () => ({
  default: {
    props: ['configData', 'metadata', 'searchKeyword'],
    template:
      '<div class="config-wrapper-stub">{{ searchKeyword }}|{{ Object.keys(configData || {}).length }}</div>',
  },
}));

vi.mock('@/components/chat/StandaloneChat.vue', () => ({
  default: {
    props: ['configId'],
    template: '<div class="standalone-chat-stub">{{ configId }}</div>',
  },
}));

vi.mock('@guolao/vue-monaco-editor', () => ({
  VueMonacoEditor: {
    props: ['value'],
    template: '<div class="monaco-editor-stub"></div>',
  },
}));

vi.mock('@/utils/monacoLoader', () => ({}));

vi.mock('@/utils/confirmDialog', () => ({
  askForConfirmation: vi.fn(),
  useConfirmDialog: () => undefined,
}));

vi.mock('@/components/config/UnsavedChangesConfirmDialog.vue', () => ({
  default: {
    methods: { open: async () => testState.unsavedDialogResponseMock() },
    template: '<div class="unsaved-changes-dialog-stub"></div>',
  },
}));

vi.mock('@/components/shared/DashboardTwoFactorDialog.vue', () => ({
  default: {
    props: ['modelValue', 'errorMessage', 'saving', 'rotationHint'],
    emits: ['update:modelValue', 'confirm', 'cancel'],
    template:
      '<div class="two-factor-dialog-stub" :data-open="String(modelValue)"></div>',
  },
}));

vi.mock('@/components/shared/ConsoleDisplayer.vue', () => ({
  default: {
    template: '<div class="console-displayer-stub"></div>',
  },
}));

vi.mock('@/components/platform/AddNewPlatform.vue', () => ({
  default: {
    name: 'AddNewPlatform',
    props: ['show', 'metadata', 'config_data', 'updatingMode', 'requestStepUp'],
    template: '<div class="add-platform-stub"></div>',
  },
}));

vi.mock('@/components/platform/PlatformEditor.vue', () => ({
  default: {
    name: 'PlatformEditor',
    props: [
      'platform',
      'metadata',
      'runtimeStat',
      'hasQrPayload',
      'requestStepUp',
    ],
    template: '<div class="platform-editor-stub">{{ platform?.id }}</div>',
  },
}));

vi.mock('@/components/shared/QrCodeViewer.vue', () => ({
  default: {
    props: ['value'],
    template: '<div class="qr-code-viewer-stub">{{ value }}</div>',
  },
}));

function hasAttrWarning(calls: unknown[][]) {
  return calls.some((args) =>
    args.some((arg) => String(arg).includes('Extraneous non-props attributes')),
  );
}

function hasCriticalRuntimeWarning(calls: unknown[][]) {
  const blockedWarnings = [
    'Extraneous non-props attributes',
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

describe('page smoke tests', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    testState.unsavedDialogResponseMock.mockResolvedValue(true);

    testState.configProfileListMock.mockResolvedValue({
      data: {
        data: {
          info_list: [{ id: 'default', name: 'Default Config' }],
        },
      },
    });
    testState.configProfileGetMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          revision: 'r1',
          config: {
            provider: { model: 'gpt-4.1-mini' },
          },
          metadata: {
            provider: { items: {} },
          },
        },
      },
    });
    testState.configProfileUpdateMock.mockResolvedValue({
      data: { status: 'ok', message: 'saved', data: { revision: 'r2' } },
    });
    testState.systemConfigGetMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          revision: 'system-1',
          config: {},
          metadata: {},
        },
      },
    });
    testState.systemConfigUpdateMock.mockResolvedValue({
      status: 200,
      data: { status: 'ok', message: 'saved', data: { revision: 'system-2' } },
    });

    testState.systemConfigRuntimeMock.mockResolvedValue({
      data: {
        data: {
          config: {
            callback_api_base: 'https://astrbot.example',
            platform: [
              {
                id: 'wecom-main',
                type: 'wecom',
                enable: true,
                webhook_uuid: 'wh-1',
              },
            ],
          },
          metadata: {
            platform_group: {
              metadata: {
                platform: {
                  config_template: {
                    wecom: {
                      id: 'default',
                      type: 'wecom',
                    },
                  },
                  logo_tokens: {
                    wecom: 'logo-token-1',
                  },
                },
              },
            },
          },
          platform_i18n_translations: {},
        },
      },
    });
    testState.botStatsMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          platforms: [
            {
              id: 'wecom-main',
              status: 'error',
              error_count: 2,
              last_error: {
                message: 'Webhook auth failed',
                timestamp: '2026-06-29T00:00:00Z',
              },
              unified_webhook: true,
              weixin_oc: {
                qrcode: 'qr://payload',
                qr_status: 'pending',
              },
            },
          ],
        },
      },
    });
    testState.fileTokenUrlMock.mockImplementation(
      (token: string) => `/tokens/${token}`,
    );
  });

  it('renders ConfigPage core content without fragment attr warnings', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});

    const wrapper = mountWithVuetify(ConfigPage, {
      attrs: {
        class: 'config-page-test',
      },
      props: {
        initialConfigId: 'default',
      },
    });

    await flushPromises();

    expect(wrapper.classes()).toContain('config-page-test');
    expect(wrapper.find('.config-wrapper-stub').exists()).toBe(true);
    expect(hasAttrWarning(warnSpy.mock.calls)).toBe(false);
    expect(hasCriticalRuntimeWarning(warnSpy.mock.calls)).toBe(false);
    expect(hasCriticalRuntimeWarning(errorSpy.mock.calls)).toBe(false);
  });

  it('keeps the general editor bound to the most recently saved profile revision', async () => {
    const wrapper = mountWithVuetify(ConfigPage);
    await flushPromises();
    const save = wrapper.get('button[aria-label="Save Configuration"]');
    await save.trigger('click');
    await flushPromises();
    expect(testState.configProfileUpdateMock).toHaveBeenLastCalledWith(
      'default',
      expect.anything(),
      expect.objectContaining({ headers: { 'X-Config-Revision': 'r1' } }),
    );
    testState.configProfileUpdateMock.mockResolvedValueOnce({
      status: 409,
      data: { status: 'error', data: { revision_conflict: true } },
    });
    await save.trigger('click');
    await flushPromises();
    expect(testState.configProfileUpdateMock).toHaveBeenLastCalledWith(
      'default',
      expect.anything(),
      expect.objectContaining({ headers: { 'X-Config-Revision': 'r2' } }),
    );
    expect(wrapper.text()).toContain('This profile changed elsewhere');
    expect(wrapper.find('.config-wrapper-stub').exists()).toBe(true);
    expect(testState.systemConfigUpdateMock).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('also sends the loaded revision through the system editor branch', async () => {
    const wrapper = mountWithVuetify(ConfigPage);
    await flushPromises();
    const vm = wrapper.vm as unknown as {
      configType: string;
      onConfigTypeToggle: () => Promise<void>;
    };
    vm.configType = 'system';
    await vm.onConfigTypeToggle();
    await flushPromises();
    const save = wrapper.get('button[aria-label="Save Configuration"]');
    for (const revision of ['system-1', 'system-2']) {
      await save.trigger('click');
      await flushPromises();
      expect(testState.systemConfigUpdateMock).toHaveBeenLastCalledWith(
        {},
        expect.objectContaining({ headers: { 'X-Config-Revision': revision } }),
      );
    }
    expect(testState.configProfileUpdateMock).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('keeps the editor and draft when save-and-switch conflicts', async () => {
    const wrapper = mountWithVuetify(ConfigPage);
    await flushPromises();
    const vm = wrapper.vm as unknown as {
      configType: string;
      config_data: Record<string, unknown>;
      onConfigTypeToggle: () => Promise<void>;
    };
    testState.configProfileUpdateMock.mockResolvedValueOnce({
      status: 409,
      data: { status: 'error', data: { revision_conflict: true } },
    });
    vm.config_data.btw = { enabled: true };
    vm.configType = 'system';
    await vm.onConfigTypeToggle();
    await flushPromises();
    expect(vm.configType).toBe('normal');
    expect(vm.config_data.btw).toEqual({ enabled: true });
    expect(wrapper.text()).toContain('This profile changed elsewhere');
    expect(testState.systemConfigGetMock).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('ignores a stale failed save after discarding and switching profiles', async () => {
    testState.configProfileListMock.mockResolvedValue({
      data: {
        data: {
          info_list: [
            { id: 'default', name: 'Default Config' },
            { id: 'second', name: 'Second Config' },
          ],
        },
      },
    });
    testState.configProfileGetMock.mockImplementation((id: string) =>
      Promise.resolve({
        data: {
          status: 'ok',
          data: {
            revision: id === 'second' ? 's1' : 'r1',
            config: { provider: { model: id } },
            metadata: {},
          },
        },
      }),
    );
    let rejectUpdate: (reason?: unknown) => void = () => {};
    testState.configProfileUpdateMock.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectUpdate = reject;
        }),
    );
    testState.unsavedDialogResponseMock.mockResolvedValueOnce(false);

    const wrapper = mountWithVuetify(ConfigPage);
    await flushPromises();
    const vm = wrapper.vm as unknown as {
      config_data: Record<string, unknown>;
      selectedConfigID: string | null;
      save_message: string;
      save_message_snack: boolean;
      onConfigSelect: (value: string) => Promise<void>;
    };
    vm.config_data.btw = { enabled: true };
    await wrapper
      .get('button[aria-label="Save Configuration"]')
      .trigger('click');
    await flushPromises();
    expect(testState.configProfileUpdateMock).toHaveBeenCalledOnce();

    await vm.onConfigSelect('second');
    await flushPromises();
    rejectUpdate(new Error('stale save failed'));
    await flushPromises();

    expect(vm.selectedConfigID).toBe('second');
    expect((vm.config_data.provider as { model: string }).model).toBe('second');
    expect(vm.save_message_snack).toBe(false);
    expect(vm.save_message).not.toContain('Failed to save configuration');
    wrapper.unmount();
  });

  it('keeps an unsaved profile draft when the profile list refreshes', async () => {
    const wrapper = mountWithVuetify(ConfigPage);
    await flushPromises();
    const vm = wrapper.vm as unknown as {
      config_data: Record<string, unknown>;
      selectedConfigID: string | null;
      getConfigInfoList: (id?: string | null) => Promise<void>;
    };
    vm.config_data.btw = { enabled: true };
    const loadsBefore = testState.configProfileGetMock.mock.calls.length;

    await vm.getConfigInfoList('default');
    await flushPromises();

    expect(vm.selectedConfigID).toBe('default');
    expect(vm.config_data.btw).toEqual({ enabled: true });
    expect(testState.configProfileGetMock).toHaveBeenCalledTimes(loadsBefore);
    wrapper.unmount();
  });

  it('saves the edited profile before switching to another profile', async () => {
    testState.configProfileListMock.mockResolvedValue({
      data: {
        data: {
          info_list: [
            { id: 'default', name: 'Default Config' },
            { id: 'second', name: 'Second Config' },
          ],
        },
      },
    });
    testState.configProfileGetMock.mockImplementation((id: string) =>
      Promise.resolve({
        data: {
          status: 'ok',
          data: {
            revision: id === 'second' ? 's1' : 'r1',
            config: { provider: { model: id } },
            metadata: {},
          },
        },
      }),
    );

    const wrapper = mountWithVuetify(ConfigPage);
    await flushPromises();
    const vm = wrapper.vm as unknown as {
      config_data: Record<string, unknown>;
      selectedConfigID: string | null;
      onConfigSelect: (value: string) => Promise<void>;
    };
    vm.config_data.btw = { enabled: true };

    await vm.onConfigSelect('second');
    await flushPromises();

    expect(testState.configProfileUpdateMock).toHaveBeenLastCalledWith(
      'default',
      expect.objectContaining({ btw: { enabled: true } }),
      expect.objectContaining({ headers: { 'X-Config-Revision': 'r1' } }),
    );
    expect(vm.selectedConfigID).toBe('second');
    expect((vm.config_data.provider as { model: string }).model).toBe('second');
    wrapper.unmount();
  });

  it('clears a stale save two-factor prompt when another profile loads', async () => {
    testState.configProfileListMock.mockResolvedValue({
      data: {
        data: {
          info_list: [
            { id: 'default', name: 'Default Config' },
            { id: 'second', name: 'Second Config' },
          ],
        },
      },
    });
    testState.configProfileGetMock.mockImplementation((id: string) =>
      Promise.resolve({
        data: {
          status: 'ok',
          data: {
            revision: 'r1',
            config: { provider: { model: id } },
            metadata: {},
          },
        },
      }),
    );
    testState.configProfileUpdateMock.mockResolvedValueOnce({
      status: 401,
      data: { status: 'error', data: { totp_required: true } },
    });

    const wrapper = mountWithVuetify(ConfigPage);
    await flushPromises();
    await wrapper
      .get('button[aria-label="Save Configuration"]')
      .trigger('click');
    await flushPromises();
    expect(wrapper.find('.two-factor-dialog-stub').exists()).toBe(true);

    const vm = wrapper.vm as unknown as {
      onConfigSelect: (value: string) => Promise<void>;
    };
    await vm.onConfigSelect('second');
    await flushPromises();

    expect(wrapper.find('.two-factor-dialog-stub').exists()).toBe(false);
    wrapper.unmount();
  });

  it('ignores a JSON editor draft opened for a previous profile', async () => {
    testState.configProfileListMock.mockResolvedValue({
      data: {
        data: {
          info_list: [
            { id: 'default', name: 'Default Config' },
            { id: 'second', name: 'Second Config' },
          ],
        },
      },
    });
    testState.configProfileGetMock.mockImplementation((id: string) =>
      Promise.resolve({
        data: {
          status: 'ok',
          data: {
            revision: 'r1',
            config: { provider: { model: id } },
            metadata: {},
          },
        },
      }),
    );

    const wrapper = mountWithVuetify(ConfigPage);
    await flushPromises();
    const vm = wrapper.vm as unknown as {
      config_data: Record<string, unknown>;
      config_data_str: string;
      configToString: () => void;
      applyStrConfig: () => void;
      onConfigSelect: (value: string) => Promise<void>;
    };
    vm.configToString();

    await vm.onConfigSelect('second');
    await flushPromises();
    vm.config_data_str = JSON.stringify({ provider: { model: 'stale' } });
    vm.applyStrConfig();

    expect((vm.config_data.provider as { model: string }).model).toBe('second');
    wrapper.unmount();
  });

  it('renders PlatformPage status and action surfaces without crashing', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const wrapper = mountWithVuetify(PlatformPage);

    await flushPromises();

    expect(wrapper.find('.bot-list-item__title').text()).toBe('wecom-main');

    const addPlatform = wrapper.findComponent({ name: 'AddNewPlatform' });
    expect(addPlatform.exists()).toBe(true);
    expect(typeof addPlatform.props('requestStepUp')).toBe('function');

    if (!wrapper.find('.platform-editor-stub').exists()) {
      await wrapper.find('.bot-list-item__main').trigger('click');
      await flushPromises();
    }

    const editor = wrapper.findComponent({ name: 'PlatformEditor' });
    expect(editor.exists()).toBe(true);
    expect(typeof editor.props('requestStepUp')).toBe('function');

    expect(hasCriticalRuntimeWarning(warnSpy.mock.calls)).toBe(false);
    expect(hasCriticalRuntimeWarning(errorSpy.mock.calls)).toBe(false);
  });
});
