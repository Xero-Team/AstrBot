import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import LogsPage from '@/views/LogsPage.vue';
import ConversationWorkspacePage from '@/views/conversation/ConversationWorkspacePage.vue';
import WelcomePage from '@/views/WelcomePage.vue';
import KBList from '@/views/knowledge-base/KBList.vue';
import TavilyKeyDialog from '@/views/knowledge-base/components/TavilyKeyDialog.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const testState = vi.hoisted(() => ({
  routerPushMock: vi.fn(),
  knowledgeListMock: vi.fn(),
  providerListByTypeMock: vi.fn(),
  configProfileGetMock: vi.fn(),
  configProfileUpdateMock: vi.fn(),
  providerSchemaMock: vi.fn(),
  systemConfigRuntimeMock: vi.fn(),
  updatesInstallPipMock: vi.fn(),
  conversationListMock: vi.fn(),
  statsGetMock: vi.fn(),
  botStatsMock: vi.fn(),
  axiosGetMock: vi.fn(),
  toastSuccessMock: vi.fn(),
  toastErrorMock: vi.fn(),
}));

vi.mock('vue-router', async () => {
  const actual =
    await vi.importActual<typeof import('vue-router')>('vue-router');
  return {
    ...actual,
    useRouter: () => ({
      push: testState.routerPushMock,
      replace: vi.fn(),
    }),
    useRoute: () => ({
      query: {},
    }),
  };
});

vi.mock('axios', () => ({
  default: {
    get: testState.axiosGetMock,
    create: vi.fn(() => ({ defaults: {} })),
    defaults: {},
  },
  isCancel: () => false,
}));

vi.mock('@/api/v1', () => ({
  knowledgeApi: {
    list: testState.knowledgeListMock,
    create: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
  },
  providerApi: {
    listByProviderType: testState.providerListByTypeMock,
    schema: testState.providerSchemaMock,
  },
  configProfileApi: {
    get: testState.configProfileGetMock,
    update: testState.configProfileUpdateMock,
  },
  systemConfigApi: {
    runtime: testState.systemConfigRuntimeMock,
  },
  statsApi: {
    get: testState.statsGetMock,
  },
  botApi: {
    stats: testState.botStatsMock,
  },
  updatesApi: {
    installPip: testState.updatesInstallPipMock,
  },
  conversationApi: {
    list: testState.conversationListMock,
    filterOptions: vi.fn().mockResolvedValue({
      data: { status: 'ok', data: { bots: [] } },
    }),
    get: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
    batchDelete: vi.fn(),
    replaceMessages: vi.fn(),
    export: vi.fn(),
  },
}));

vi.mock('@/utils/toast', () => ({
  useToast: () => ({
    success: testState.toastSuccessMock,
    error: testState.toastErrorMock,
  }),
}));

vi.mock('markstream-vue', () => ({
  MarkdownRender: {
    props: ['content'],
    template: '<div class="markdown-render-stub">{{ content }}</div>',
  },
}));

vi.mock('@guolao/vue-monaco-editor', () => ({
  VueMonacoEditor: {
    props: ['value'],
    template: '<div class="monaco-editor-stub"></div>',
  },
}));

vi.mock('@/utils/monacoLoader', () => ({}));

vi.mock('@/stores/common', () => ({
  useCommonStore: () => ({}),
}));

vi.mock('@/stores/customizer', () => ({
  useCustomizerStore: () => ({
    uiTheme: 'AstrBotDark',
  }),
}));

vi.mock('@/components/platform/AddNewPlatform.vue', () => ({
  default: {
    name: 'AddNewPlatform',
    props: ['show', 'metadata', 'configData', 'requestStepUp'],
    template: '<div class="add-platform-stub"></div>',
  },
}));

vi.mock('@/components/chat/ProviderConfigDialog.vue', () => ({
  default: {
    props: ['modelValue'],
    template: '<div class="provider-config-dialog-stub">{{ modelValue }}</div>',
  },
}));

vi.mock('@/components/shared/ConsoleDisplayer.vue', () => ({
  default: {
    props: ['autoScroll'],
    template: '<div class="console-displayer-stub">{{ autoScroll }}</div>',
  },
}));

vi.mock('@/components/shared/OutlinedActionListItem.vue', () => ({
  default: {
    props: ['title', 'clickable'],
    template: `
      <div class="outlined-action-list-item-stub">
        <slot name="title-prepend" />
        <div class="outlined-action-list-item-title">{{ title }}</div>
        <slot />
        <slot name="actions" />
      </div>
    `,
  },
}));

vi.mock('@/components/shared/UmoDisplay.vue', () => ({
  default: {
    template: '<div class="umo-display-stub"></div>',
  },
}));

function warningText(arg: unknown): string {
  if (typeof arg === 'string') return arg;
  try {
    return JSON.stringify(arg) ?? '';
  } catch {
    return '';
  }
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
      blockedWarnings.some((warning) => warningText(arg).includes(warning)),
    ),
  );
}

type KBListVm = {
  showCreateDialog: boolean;
  showEmojiPicker: boolean;
  showDeleteDialog: boolean;
};

type WelcomePageVm = {
  showComputerAccessHelpDialog: boolean;
};

type LogsPageVm = {
  pipDialog: boolean;
};

type ConversationWorkspaceVm = {
  editDialog: boolean;
  rawDataDialog: boolean;
  rawHistoryText: string;
};

describe('view dialog layouts', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  beforeEach(() => {
    vi.clearAllMocks();

    testState.knowledgeListMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          items: [],
        },
      },
    });
    testState.providerListByTypeMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: [
          {
            id: 'embed-1',
            provider_type: 'embedding',
            embedding_model: 'text-embedding-3-small',
          },
          {
            id: 'rerank-1',
            provider_type: 'rerank',
            rerank_model: 'rerank-v1',
          },
        ],
      },
    });
    testState.configProfileGetMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          revision: 'r1',
          config: {
            provider_settings: {
              computer_use_runtime: 'none',
            },
          },
        },
      },
    });
    testState.configProfileUpdateMock.mockResolvedValue({
      data: {
        status: 'ok',
      },
    });
    testState.providerSchemaMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          providers: [
            {
              id: 'openai-main',
              provider_type: 'chat_completion',
              enable: true,
            },
          ],
        },
      },
    });
    testState.systemConfigRuntimeMock.mockResolvedValue({
      data: {
        data: {
          config: {
            platform: [],
          },
          metadata: {},
        },
      },
    });
    testState.updatesInstallPipMock.mockResolvedValue({
      data: {
        status: 'ok',
      },
    });
    testState.conversationListMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          conversations: [
            {
              cid: 'conv-1',
              user_id: 'discord:group:session-1',
              title: 'Conversation One',
              created_at: '2026-06-30T00:00:00Z',
              updated_at: '2026-06-30T00:00:00Z',
            },
          ],
          pagination: {
            total: 1,
            page: 1,
            page_size: 10,
            total_pages: 1,
          },
        },
      },
    });
    testState.statsGetMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          daily_usage: {
            today: { tokens: 10, messages: 2, active_sessions: 1 },
            yesterday: { tokens: 5, messages: 1, active_sessions: 1 },
          },
          system: {
            uptime_seconds: 3660,
            cpu_percent: 12.5,
            memory: { used: 1024, total: 2048, percent: 50 },
            disk: { used: 2048, total: 4096, percent: 50 },
          },
        },
      },
    });
    testState.botStatsMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { platforms: [] },
      },
    });
    testState.axiosGetMock.mockResolvedValue({
      data: {
        data: {
          notice: {
            welcome_page: 'Welcome',
          },
        },
      },
    });
  });

  it('renders KBList dialogs inside bounded scroll containers', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const wrapper = mountWithVuetify(KBList);
    const vm = wrapper.vm as unknown as KBListVm;

    await flushPromises();

    vm.showCreateDialog = true;
    vm.showEmojiPicker = true;
    vm.showDeleteDialog = true;
    await flushPromises();

    expect(document.body.querySelector('.kb-dialog-card')).not.toBeNull();
    expect(document.body.querySelector('.kb-dialog-body')).not.toBeNull();
    expect(document.body.querySelector('.kb-emoji-dialog-card')).not.toBeNull();
    expect(document.body.querySelector('.kb-emoji-dialog-body')).not.toBeNull();
    expect(
      document.body.querySelector('.kb-delete-dialog-card'),
    ).not.toBeNull();
    expect(
      document.body.querySelector('.kb-delete-dialog-body'),
    ).not.toBeNull();
    expect(hasCriticalRuntimeWarning(warnSpy.mock.calls)).toBe(false);
    expect(hasCriticalRuntimeWarning(errorSpy.mock.calls)).toBe(false);

    wrapper.unmount();
  });

  it('retains the Tavily draft on conflict and reads a fresh revision for retry', async () => {
    testState.configProfileUpdateMock.mockResolvedValueOnce({
      status: 409,
      data: { status: 'error', data: { revision_conflict: true } },
    });
    const wrapper = mountWithVuetify(TavilyKeyDialog, {
      props: { modelValue: true },
      global: { stubs: { VDialog: { template: '<div><slot /></div>' } } },
    });
    const input = wrapper.get('input');
    await input.setValue('example');
    const save = wrapper.get('.v-card-actions button:last-child');
    await save.trigger('click');
    await flushPromises();
    expect(wrapper.text()).toContain('This profile changed elsewhere');
    expect(wrapper.emitted('success')).toBeUndefined();
    expect((input.element as HTMLInputElement).value).toBe('example');
    testState.configProfileGetMock.mockResolvedValueOnce({
      data: {
        status: 'ok',
        data: { revision: 'r2', config: { timezone: 'UTC' } },
      },
    });
    await save.trigger('click');
    await flushPromises();
    expect(testState.configProfileUpdateMock).toHaveBeenLastCalledWith(
      'default',
      expect.objectContaining({ timezone: 'UTC' }),
      expect.objectContaining({ headers: { 'X-Config-Revision': 'r2' } }),
    );
    expect(wrapper.emitted('success')).toHaveLength(1);
    wrapper.unmount();
  });

  it('renders the welcome help dialog inside a bounded scroll container', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const wrapper = mountWithVuetify(WelcomePage);
    const vm = wrapper.vm as unknown as WelcomePageVm;

    await flushPromises();

    vm.showComputerAccessHelpDialog = true;
    await flushPromises();

    expect(
      document.body.querySelector('.computer-access-help-dialog'),
    ).not.toBeNull();
    expect(
      document.body.querySelector('.computer-access-help-dialog__content'),
    ).not.toBeNull();

    const addPlatform = wrapper.findComponent({ name: 'AddNewPlatform' });
    expect(addPlatform.exists()).toBe(true);
    expect(typeof addPlatform.props('requestStepUp')).toBe('function');
    expect(
      wrapper.findComponent({ name: 'DashboardStepUpDialog' }).exists(),
    ).toBe(true);

    expect(hasCriticalRuntimeWarning(warnSpy.mock.calls)).toBe(false);
    expect(hasCriticalRuntimeWarning(errorSpy.mock.calls)).toBe(false);

    wrapper.unmount();
  });

  it('renders the logs pip dialog inside a bounded scroll container', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const wrapper = mountWithVuetify(LogsPage);
    const vm = wrapper.vm as unknown as LogsPageVm;

    await flushPromises();

    vm.pipDialog = true;
    await flushPromises();

    expect(document.body.querySelector('.console-pip-dialog')).not.toBeNull();
    expect(
      document.body.querySelector('.console-pip-dialog__content'),
    ).not.toBeNull();
    expect(hasCriticalRuntimeWarning(warnSpy.mock.calls)).toBe(false);
    expect(hasCriticalRuntimeWarning(errorSpy.mock.calls)).toBe(false);

    wrapper.unmount();
  });

  it('renders conversation workspace dialogs without stacking extra scrollers', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const wrapper = mountWithVuetify(ConversationWorkspacePage);
    const vm = wrapper.vm as unknown as ConversationWorkspaceVm;

    await flushPromises();

    vm.editDialog = true;
    vm.rawHistoryText = '[]';
    vm.rawDataDialog = true;
    await flushPromises();

    expect(document.body.querySelector('.raw-data-card')).not.toBeNull();
    expect(document.body.querySelector('.raw-data-editor')).not.toBeNull();
    expect(hasCriticalRuntimeWarning(warnSpy.mock.calls)).toBe(false);
    expect(hasCriticalRuntimeWarning(errorSpy.mock.calls)).toBe(false);

    wrapper.unmount();
  });
});
