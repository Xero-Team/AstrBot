import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, ref } from 'vue';
import { flushPromises } from '@vue/test-utils';
import ProviderPage from '@/views/ProviderPage.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const testState = vi.hoisted(() => ({
  pushMock: vi.fn(),
  routeQuery: {} as Record<string, string>,
  providerSourcesOptions: null as { defaultTab?: string } | null,
  providerSourcesState: null as unknown,
  dialogState: null as unknown,
  astrBotConfigStub: {
    props: ['metadataKey'],
    template:
      '<div class="astrbot-config-stub">config:{{ metadataKey || "unknown" }}</div>',
  },
  providerSourcesPanelStub: {
    props: ['displayedProviderSources'],
    template:
      '<div class="provider-sources-panel-stub">sources:{{ displayedProviderSources.length }}</div>',
  },
  providerModelsPanelStub: {
    props: ['entries'],
    template:
      '<div class="provider-models-panel-stub">models:{{ entries.length }}</div>',
  },
}));

vi.mock('vue-router', () => ({
  useRoute: () => ({
    query: testState.routeQuery,
  }),
  useRouter: () => ({
    push: testState.pushMock,
  }),
}));

vi.mock('@/api/v1', () => ({
  providerApi: {
    create: vi.fn(),
    update: vi.fn(),
    setEnabled: vi.fn(),
    test: vi.fn(),
  },
}));

vi.mock('@/composables/useProviderSources', () => ({
  useProviderSources: (options: { defaultTab?: string }) => {
    testState.providerSourcesOptions = options;
    return testState.providerSourcesState;
  },
}));

vi.mock('@/composables/useProviderModelConfigDialog', () => ({
  useProviderModelConfigDialog: () => testState.dialogState,
}));

vi.mock('@/components/shared/AstrBotConfig.vue', () => ({
  default: testState.astrBotConfigStub,
}));

vi.mock('@/components/provider/ProviderSourcesPanel.vue', () => ({
  default: testState.providerSourcesPanelStub,
}));

vi.mock('@/components/provider/ProviderModelsPanel.vue', () => ({
  default: testState.providerModelsPanelStub,
}));

vi.mock('@/utils/providerUtils', () => ({
  getProviderIcon: (provider: string) => `/icons/${provider}.svg`,
  isMonochromeProviderIcon: () => false,
}));

function createProviderSourcesState(overrides: Record<string, unknown> = {}) {
  return {
    providers: ref([]),
    selectedProviderType: ref('chat_completion'),
    selectedProviderSource: ref({
      id: 'openai-main',
      provider: 'openai',
      api_base: 'https://api.openai.com/v1',
    }),
    availableModels: ref([{ id: 'openai-main/gpt-4.1-mini' }]),
    loadingModels: ref(false),
    loadingSources: ref(false),
    savingSource: ref(false),
    testingProviders: ref([]),
    isSourceModified: computed(() => false),
    configSchema: ref({
      provider: {
        config_template: {},
      },
    }),
    providerSourceSchema: ref({ provider: { items: {} } }),
    manualModelId: ref(''),
    modelSearch: ref(''),
    providerTypes: [
      { value: 'chat_completion', label: 'Chat Completion', icon: 'mdi-chat' },
      { value: 'speech_to_text', label: 'STT', icon: 'mdi-microphone' },
    ],
    availableSourceTypes: [{ value: 'openai', label: 'OpenAI' }],
    displayedProviderSources: computed(() => [
      {
        id: 'openai-main',
        provider: 'openai',
        api_base: 'https://api.openai.com/v1',
      },
    ]),
    filteredMergedModelEntries: computed(() => [
      { id: 'openai-main/gpt-4.1-mini' },
    ]),
    filteredProviders: computed(() => [
      {
        id: 'whisper-main',
        enable: true,
        provider: 'openai',
        type: 'openai_stt',
        provider_type: 'speech_to_text',
      },
    ]),
    basicSourceConfig: computed(() => ({ id: 'openai-main' })),
    advancedSourceConfig: computed(() => ({ proxy: 'http://localhost:7890' })),
    manualProviderId: computed(() => 'openai-main/'),
    resolveSourceIcon: () => '/icons/openai.svg',
    isMonochromeSourceIcon: () => false,
    getSourceDisplayName: (source: { id?: string; templateKey?: string }) =>
      source.id || source.templateKey || 'unknown',
    supportsImageInput: computed(() => true),
    supportsAudioInput: computed(() => false),
    supportsToolCall: computed(() => true),
    supportsReasoning: computed(() => true),
    formatContextLimit: () => '128k',
    updateDefaultTab: vi.fn(),
    selectProviderSource: vi.fn(),
    addProviderSource: vi.fn(),
    deleteProviderSource: vi.fn(),
    saveProviderSource: vi.fn(),
    fetchAvailableModels: vi.fn(),
    buildModelProviderConfig: vi.fn(),
    deleteProvider: vi.fn(),
    modelAlreadyConfigured: vi.fn(() => false),
    testProvider: vi.fn(),
    toggleProviderEnable: vi.fn(),
    loadConfig: vi.fn(),
    ...overrides,
  };
}

function createDialogState() {
  return {
    showProviderEditDialog: ref(false),
    providerEditData: ref(null),
    savingProviders: ref([]),
    providerModelConfigSchema: ref({ provider: { items: {} } }),
    providerEditDialogTitle: ref('Edit Provider'),
    openProviderEdit: vi.fn(),
    openModelAddDialog: vi.fn(),
    saveEditedProvider: vi.fn(),
  };
}

describe('ProviderPage', () => {
  beforeEach(() => {
    testState.pushMock.mockReset();
    testState.routeQuery = {};
    testState.providerSourcesOptions = null;
    testState.providerSourcesState = createProviderSourcesState();
    testState.dialogState = createDialogState();
  });

  it('renders the chat completion workbench without crashing', async () => {
    const wrapper = mountWithVuetify(ProviderPage, {
      props: {
        defaultTab: 'chat_completion',
      },
    });

    await flushPromises();

    expect(wrapper.find('.provider-config-title').text()).toBe('openai-main');
    expect(wrapper.find('.provider-config-subtitle').text()).toBe(
      'https://api.openai.com/v1',
    );
    expect(wrapper.findAll('.astrbot-config-stub')).toHaveLength(2);
    expect(wrapper.find('.provider-models-panel-stub').text()).toContain(
      'models:1',
    );
  });

  it('shows the empty provider-source state when no source is selected', async () => {
    testState.providerSourcesState = createProviderSourcesState({
      selectedProviderSource: ref(null),
      basicSourceConfig: computed(() => null),
      advancedSourceConfig: computed(() => null),
    });

    const wrapper = mountWithVuetify(ProviderPage, {});

    await flushPromises();

    expect(wrapper.find('.provider-empty-state').exists()).toBe(true);
  });

  it('renders the non-chat workbench on alternate tabs', async () => {
    testState.providerSourcesState = createProviderSourcesState({
      selectedProviderType: ref('speech_to_text'),
    });

    const wrapper = mountWithVuetify(ProviderPage, {
      props: {
        defaultTab: 'speech_to_text',
      },
    });

    await flushPromises();

    expect(wrapper.find('.item-card-stub').exists()).toBe(false);
    expect(wrapper.find('.provider-empty-state').exists()).toBe(true);
    expect(wrapper.find('.provider-tabs').exists()).toBe(true);
  });

  it('renders the legacy provider header with the shared layout and icon', async () => {
    const legacyProvider = {
      id: 'mimo_stt',
      provider: 'mimo',
      type: 'mimo_stt_api',
      provider_type: 'speech_to_text',
      enable: true,
      api_base: 'https://api.xiaomimimo.com/v1',
    };
    const resolveSourceIcon = vi.fn((source?: { provider?: string } | null) =>
      source?.provider ? `/icons/${source.provider}.svg` : '',
    );
    testState.providerSourcesState = createProviderSourcesState({
      selectedProviderType: ref('speech_to_text'),
      filteredProviders: computed(() => [legacyProvider]),
      resolveSourceIcon,
      isMonochromeSourceIcon: (source?: { provider?: string } | null) =>
        source?.provider === 'mimo',
    });

    const wrapper = mountWithVuetify(ProviderPage, {
      props: {
        defaultTab: 'speech_to_text',
      },
    });

    await flushPromises();
    wrapper
      .findComponent(testState.providerSourcesPanelStub)
      .vm.$emit('select-provider-source', legacyProvider);
    await flushPromises();

    expect(wrapper.find('.provider-config-header').exists()).toBe(true);
    const avatar = wrapper.find(
      '.provider-config-identity .provider-config-avatar',
    );
    expect(avatar.exists()).toBe(true);
    expect(resolveSourceIcon).toHaveBeenCalledWith(legacyProvider);
    expect(avatar.findComponent({ name: 'v-img' }).props('src')).toBe(
      '/icons/mimo.svg',
    );
    expect(avatar.find('.v-img').classes()).toContain(
      'provider-icon--monochrome',
    );
    expect(wrapper.find('.provider-config-title').text()).toBe('mimo_stt');
    expect(wrapper.find('.provider-config-subtitle').text()).toBe(
      'https://api.xiaomimimo.com/v1',
    );
    expect(
      wrapper.find('.provider-config-body .provider-section').exists(),
    ).toBe(true);
  });

  it('uses the query provider type and hides tabs when embedded', async () => {
    testState.routeQuery = { type: 'speech_to_text' };
    testState.providerSourcesState = createProviderSourcesState({
      selectedProviderType: ref('speech_to_text'),
    });

    const wrapper = mountWithVuetify(ProviderPage, {
      props: { embedded: true },
    });

    await flushPromises();

    expect(testState.providerSourcesOptions?.defaultTab).toBe('speech_to_text');
    expect(wrapper.find('.provider-tabs').exists()).toBe(false);
    expect(wrapper.classes()).toContain('provider-page--embedded');
  });

  it('keeps the configured-model edit dialog in a scrollable card layout', async () => {
    testState.dialogState = {
      ...createDialogState(),
      showProviderEditDialog: ref(true),
      providerEditData: ref({
        id: 'openai-main/gpt-4.1-mini',
        provider: 'openai',
      }),
    };

    const wrapper = mountWithVuetify(ProviderPage, {
      props: {
        defaultTab: 'chat_completion',
      },
    });

    await flushPromises();

    expect(
      document.body.querySelector('.provider-form-dialog__card'),
    ).not.toBeNull();
    expect(
      document.body.querySelector('.provider-form-dialog__content'),
    ).not.toBeNull();
    expect(
      document.body.querySelector(
        '.provider-form-dialog__content .astrbot-config-stub',
      ),
    ).not.toBeNull();

    wrapper.unmount();
  });
});
