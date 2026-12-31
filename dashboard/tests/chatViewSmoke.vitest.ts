import { defineComponent, nextTick, reactive, ref } from 'vue';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import Chat from '@/components/chat/Chat.vue';
import vuetify from '@/plugins/vuetify';
import { mountWithVuetify } from './utils/mountWithVuetify';

const defaultViewportWidth = window.innerWidth;

function setViewportWidth(width: number) {
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    writable: true,
    value: width,
  });
  vuetify.display.update();
}

const nextAnimationFrame = () =>
  new Promise<void>((resolve) => window.requestAnimationFrame(() => resolve()));

const testState = vi.hoisted(() => ({
  route: {
    path: '/chat',
    params: {} as Record<string, unknown>,
    query: {} as Record<string, unknown>,
  },
  customizer: {
    uiTheme: 'AstrBotLight',
    chatSidebarOpen: true,
    chatNavigationInSidebar: false,
    SET_CHAT_SIDEBAR(value: boolean) {
      testState.customizer.chatSidebarOpen = value;
    },
    SET_THEME_MODE(mode: 'light' | 'dark' | 'system') {
      testState.customizer.uiTheme =
        mode === 'dark' ? 'AstrBotDark' : 'AstrBotLight';
    },
  },
  sessions: [] as Array<Record<string, unknown>>,
  projects: [] as Array<Record<string, unknown>>,
  selectedProjectId: null as string | null,
  activeMessages: [] as Array<Record<string, unknown>>,
  loadedSessions: new Map<string, boolean>(),
  sessionProjects: new Map<string, unknown>(),
  paginationBySession: new Map<string, Record<string, unknown>>(),
  loadSessionMessagesMock: vi.fn(),
  loadEarlierMessagesMock: vi.fn(),
  currSessionId: '',
  currSessionIdRef: null as { value: string } | null,
  routerPushMock: vi.fn(),
  getSessionsMock: vi.fn(),
  newSessionMock: vi.fn(),
  deleteSessionMock: vi.fn(),
  getProjectsMock: vi.fn(),
  getProjectSessionsMock: vi.fn(),
  addSessionToProjectMock: vi.fn(),
  chatApiUpdateSessionMock: vi.fn(),
  askForConfirmationMock: vi.fn(),
  regenerateMessageMock: vi.fn(),
  inputSelection: {
    providerId: 'current-provider',
    modelName: 'current-model',
  },
}));

vi.mock('vue-router', async () => {
  const actual =
    await vi.importActual<typeof import('vue-router')>('vue-router');
  return {
    ...actual,
    useRoute: () => testState.route,
    useRouter: () => ({
      push: testState.routerPushMock,
      replace: vi.fn(),
    }),
  };
});

vi.mock('@/stores/customizer', () => ({
  useCustomizerStore: () => testState.customizer,
}));

vi.mock('@/api/v1', () => ({
  chatApi: {
    updateSession: testState.chatApiUpdateSessionMock,
    createThread: vi.fn(),
    deleteThread: vi.fn(),
  },
  providerApi: {
    listByProviderType: vi.fn().mockResolvedValue({
      data: { status: 'ok', model_metadata: {} },
    }),
  },
}));

vi.mock('@/composables/useSessions', () => ({
  useSessions: () => {
    const currSessionId = ref(testState.currSessionId);
    testState.currSessionIdRef = currSessionId;
    return {
      sessions: ref(testState.sessions),
      sessionsPagination: reactive({
        page: 1,
        hasMore: false,
        loading: false,
        error: false,
        append: false,
      }),
      sessionSearch: ref(''),
      currSessionId,
      getSessions: testState.getSessionsMock,
      setSessionSearch: vi.fn(),
      newSession: testState.newSessionMock,
      newChat: vi.fn(),
      deleteSession: testState.deleteSessionMock,
      updateSessionTitle: vi.fn(),
    };
  },
}));

vi.mock('@/composables/useProjects', () => ({
  useProjects: () => ({
    projects: ref(testState.projects),
    selectedProjectId: ref(testState.selectedProjectId),
    getProjects: testState.getProjectsMock,
    createProject: vi.fn(),
    updateProject: vi.fn(),
    deleteProject: vi.fn(),
    addSessionToProject: testState.addSessionToProjectMock,
    getProjectSessions: testState.getProjectSessionsMock,
  }),
}));

vi.mock('@/composables/useMediaHandling', () => ({
  useMediaHandling: () => ({
    stagedFiles: ref([]),
    stagedImagesUrl: ref([]),
    stagedAudioUrl: ref(''),
    stagedNonImageFiles: [],
    processAndUploadImage: vi.fn(),
    processAndUploadFile: vi.fn(),
    handlePaste: vi.fn(),
    removeImage: vi.fn(),
    removeAudio: vi.fn(),
    removeFile: vi.fn(),
    failedUploadViews: ref([]),
    activeUploadViews: ref([]),
    retryFailedUpload: vi.fn(),
    discardFailedUpload: vi.fn(),
    cancelActiveUpload: vi.fn(),
    clearStaged: vi.fn(),
    cleanupMediaCache: vi.fn(),
  }),
}));

vi.mock('@/composables/useRecording', () => ({
  RECORDING_SAMPLE_INTERVAL_MS: 150,
  useRecording: () => ({
    isRecording: ref(false),
    isStarting: ref(false),
    levels: ref([]),
    error: ref(null),
    startRecording: vi.fn(),
    stopRecording: vi.fn(),
    cancelRecording: vi.fn(),
  }),
}));

vi.mock('@/composables/useMessages', () => ({
  messageBlocks: vi.fn(() => []),
  useMessages: () => ({
    loadingMessages: ref(false),
    sending: ref(false),
    loadedSessions: testState.loadedSessions,
    paginationBySession: testState.paginationBySession,
    sessionProjects: testState.sessionProjects,
    sessionDetails: new Map(),
    activeMessages: ref(testState.activeMessages),
    isSessionRunning: () => false,
    isUserMessage: (message: { content?: { type?: string } }) =>
      message.content?.type === 'user',
    messageParts: (message: { content?: { message?: unknown[] } }) =>
      message.content?.message || [],
    loadSessionMessages: testState.loadSessionMessagesMock,
    loadEarlierMessages: testState.loadEarlierMessagesMock,
    createLocalExchange: vi.fn(),
    sendMessageStream: vi.fn(),
    editMessage: vi.fn(),
    continueEditedMessage: vi.fn(),
    regenerateMessage: testState.regenerateMessageMock,
    stopSession: vi.fn(),
    cleanupConnections: vi.fn(),
    resumeSessionRun: vi.fn(),
  }),
}));

vi.mock('@/i18n/composables', () => ({
  useI18n: () => ({
    t: (key: string) => key,
  }),
  useModuleI18n: () => ({
    tm: (key: string, params?: Record<string, unknown>) => {
      if (key === 'welcome.title') return 'How can AstrBot help?';
      if (key === 'conversation.noHistory') return 'No history';
      if (key === 'conversation.newConversation') return 'New conversation';
      if (key === 'actions.providerConfig') return 'Provider Config';
      if (key === 'actions.newChat') return 'New Chat';
      if (key === 'transport.title') return 'Transport';
      if (key === 'modes.darkMode') return 'Dark Mode';
      if (key === 'modes.lightMode') return 'Light Mode';
      if (key === 'thread.askInThread') return 'Ask in thread';
      if (key === 'conversation.confirmDelete')
        return `Delete ${params?.name || ''}`.trim();
      return key;
    },
  }),
  useLanguageSwitcher: () => ({
    languageOptions: [{ value: 'en-US', label: 'English', flag: 'EN' }],
    currentLanguage: { label: 'English' },
    switchLanguage: vi.fn(),
    locale: 'en-US',
  }),
}));

vi.mock('@/utils/confirmDialog', () => ({
  askForConfirmation: testState.askForConfirmationMock,
  useConfirmDialog: () => undefined,
}));

vi.mock('@/utils/toast', () => ({
  useToast: () => ({
    error: vi.fn(),
    success: vi.fn(),
  }),
}));

vi.mock('@/components/shared/StyledMenu.vue', () => ({
  default: {
    template:
      '<div class="styled-menu-stub"><slot name="activator" :props="{}" /><slot /></div>',
  },
}));

vi.mock('@/components/chat/ProjectDialog.vue', () => ({
  default: {
    template: '<div class="project-dialog-stub"></div>',
  },
}));

vi.mock('@/components/chat/ProjectList.vue', () => ({
  default: {
    template: '<div class="project-list-stub"></div>',
  },
}));

vi.mock('@/components/chat/ProjectView.vue', () => ({
  default: {
    template: '<div class="project-view-stub"><slot /></div>',
  },
}));

vi.mock('@/components/chat/ChatInput.vue', () => ({
  default: {
    props: ['placeholder', 'prompt'],
    template:
      '<div class="chat-input-stub" :data-placeholder="placeholder"><input class="chat-input-draft" :value="prompt" @input="$emit(\'update:prompt\', $event.target.value)" /><button class="chat-input-send" @click="$emit(\'send\')">send</button></div>',
    setup(_props: unknown, { expose }: { expose: (value: unknown) => void }) {
      expose({
        getCurrentSelection: () => testState.inputSelection,
        focus: vi.fn(),
        focusInput: vi.fn(),
      });
      return {};
    },
  },
}));

vi.mock('@/components/chat/ChatMessageList.vue', () => ({
  default: {
    props: ['messages'],
    emits: ['open-refs', 'regenerate'],
    template:
      '<div class="chat-message-list-stub"><button class="open-refs-trigger" @click="$emit(\'open-refs\', { used: [{ title: \'Doc\', url: \'https://example.com\' }] })">open refs</button><button class="regenerate-trigger" @click="$emit(\'regenerate\', messages[0])">regenerate</button></div>',
  },
}));

vi.mock('@/components/chat/ReasoningSidebar.vue', () => ({
  default: {
    props: ['modelValue'],
    template:
      '<div v-if="modelValue" class="reasoning-sidebar-stub">reasoning sidebar</div>',
  },
}));

vi.mock('@/components/chat/ThreadPanel.vue', () => ({
  default: {
    props: ['modelValue'],
    template:
      '<div v-if="modelValue" class="thread-panel-stub">thread panel</div>',
  },
}));

vi.mock('@/components/chat/message_list_comps/RefsSidebar.vue', () => ({
  default: {
    props: ['modelValue', 'refs'],
    template:
      '<div v-if="modelValue" class="refs-sidebar-stub">{{ refs?.used?.length || 0 }}</div>',
  },
}));

vi.mock('@/components/provider/ProviderChatCompletionPanel.vue', () => ({
  default: {
    template: '<div class="provider-workspace-stub">provider workspace</div>',
  },
}));

vi.mock('@/views/ProviderPage.vue', () => ({
  default: {
    props: { defaultTab: String, embedded: Boolean },
    template:
      '<div class="provider-page-stub" :data-default-tab="defaultTab" :data-embedded="embedded ? \'true\' : \'false\'"></div>',
  },
}));

function mountChat() {
  const Host = defineComponent({
    components: { Chat },
    template:
      '<v-app><v-layout style="height: 100vh"><Chat /></v-layout></v-app>',
  });

  return mountWithVuetify(Host);
}

describe('Chat view smoke', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    setViewportWidth(defaultViewportWidth);
    localStorage.setItem('user', 'alice');
    testState.route.path = '/chat';
    testState.route.params = {};
    testState.route.query = {};
    testState.customizer.uiTheme = 'AstrBotLight';
    testState.customizer.chatSidebarOpen = true;
    testState.customizer.chatNavigationInSidebar = false;
    testState.sessions = [];
    testState.projects = [];
    testState.selectedProjectId = null;
    testState.activeMessages = [];
    testState.loadedSessions = new Map();
    testState.sessionProjects = new Map();
    testState.paginationBySession = new Map();
    testState.currSessionIdRef = null;
    testState.loadSessionMessagesMock.mockResolvedValue(undefined);
    testState.currSessionId = '';
    testState.getSessionsMock.mockResolvedValue(undefined);
    testState.newSessionMock.mockResolvedValue('session-new');
    testState.deleteSessionMock.mockResolvedValue(true);
    testState.routerPushMock.mockResolvedValue(undefined);
    testState.getProjectsMock.mockResolvedValue(undefined);
    testState.getProjectSessionsMock.mockResolvedValue([]);
    testState.addSessionToProjectMock.mockResolvedValue(undefined);
    testState.chatApiUpdateSessionMock.mockResolvedValue(undefined);
    testState.regenerateMessageMock.mockResolvedValue(undefined);
    testState.askForConfirmationMock.mockResolvedValue(true);
    testState.inputSelection = {
      providerId: 'current-provider',
      modelName: 'current-model',
    };
  });

  afterEach(() => {
    setViewportWidth(defaultViewportWidth);
  });

  it('renders the welcome chat state without crashing', async () => {
    const wrapper = mountChat();
    await flushPromises();

    expect(wrapper.find('.welcome-title').text()).toBe('How can AstrBot help?');
    expect(wrapper.find('.chat-input-stub').exists()).toBe(true);
  });

  it('returns to the last bot route from the sidebar chat navigation', async () => {
    testState.customizer.chatNavigationInSidebar = true;
    sessionStorage.setItem('astrbot:last_bot_route', '/platforms');

    const wrapper = mountChat();
    await flushPromises();

    const backButton = wrapper.get('.sidebar-back-btn');
    expect(backButton.text()).toContain('core.navigation.backToNavigation');
    await backButton.trigger('click');
    await flushPromises();

    expect(testState.routerPushMock).toHaveBeenCalledWith('/platforms');
  });

  it('falls back to the dashboard root for a stale chat route', async () => {
    testState.customizer.chatNavigationInSidebar = true;
    sessionStorage.setItem('astrbot:last_bot_route', '/chat/session-old');

    const wrapper = mountChat();
    await flushPromises();

    await wrapper.get('.sidebar-back-btn').trigger('click');
    await flushPromises();

    expect(testState.routerPushMock).toHaveBeenCalledWith('/');
  });

  it('pairs the chat sidebar beside the navigation rail on desktop', async () => {
    setViewportWidth(1440);
    testState.customizer.chatNavigationInSidebar = true;

    const wrapper = mountChat();
    await flushPromises();

    const sidebar = wrapper.get('.chat-sidebar');
    expect(sidebar.classes()).toContain('chat-sidebar--paired');
    expect(sidebar.classes()).toContain('sidebar-page-navigation');
    expect(wrapper.find('.sidebar-back-btn').exists()).toBe(false);
    expect(
      wrapper.findComponent({ name: 'VNavigationDrawer' }).props('order'),
    ).toBe(1);

    const toggle = wrapper.get('.session-section-toggle');
    expect(toggle.attributes('aria-expanded')).toBe('true');
    expect(wrapper.get('.session-list').isVisible()).toBe(true);

    await toggle.trigger('click');
    await flushPromises();

    expect(
      wrapper.get('.session-section-toggle').attributes('aria-expanded'),
    ).toBe('false');
    expect(wrapper.get('.session-list').isVisible()).toBe(false);
    expect(localStorage.getItem('chatSessionsExpanded')).toBe('false');

    const sidebarSource = readFileSync(
      resolve(process.cwd(), 'src/components/chat/ChatSidebar.vue'),
      'utf8',
    );
    const headerRule = sidebarSource.slice(
      sidebarSource.indexOf('.session-section-header {'),
      sidebarSource.indexOf(
        '}',
        sidebarSource.indexOf('.session-section-header {'),
      ),
    );
    expect(headerRule).toContain('color: var(--chat-muted);');
    expect(headerRule).not.toContain('--chat-section-label');

    wrapper.unmount();

    const remounted = mountChat();
    await flushPromises();
    expect(
      remounted.get('.session-section-toggle').attributes('aria-expanded'),
    ).toBe('false');
    expect(remounted.get('.session-list').isVisible()).toBe(false);
    remounted.unmount();
  });

  it('mounts when browser storage is unavailable', async () => {
    const getItem = vi
      .spyOn(Storage.prototype, 'getItem')
      .mockImplementation(() => {
        throw new Error('blocked');
      });
    const setItem = vi
      .spyOn(Storage.prototype, 'setItem')
      .mockImplementation(() => {
        throw new Error('blocked');
      });

    try {
      const wrapper = mountChat();
      await flushPromises();

      expect(wrapper.find('.chat-input-stub').exists()).toBe(true);
    } finally {
      getItem.mockRestore();
      setItem.mockRestore();
    }
  });

  it('restores a session provider before waiting for message loading', async () => {
    let resolveLoad!: () => void;
    testState.sessions = [
      {
        session_id: 'session-1',
        display_name: 'Session 1',
      },
    ];
    testState.loadSessionMessagesMock.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolveLoad = resolve;
        }),
    );
    localStorage.setItem(
      'chat.sessionProvider.session-1',
      JSON.stringify({
        providerId: 'session-provider',
        modelName: 'session-model',
      }),
    );

    const wrapper = mountChat();
    await flushPromises();

    await wrapper.get('.session-item').trigger('click');
    await nextTick();

    expect(localStorage.getItem('selectedProvider')).toBe('session-provider');
    expect(localStorage.getItem('selectedProviderModel')).toBe('session-model');
    expect(testState.loadSessionMessagesMock).toHaveBeenCalledWith('session-1');

    resolveLoad();
    await flushPromises();
  });

  it('starts loading the selected session before route navigation completes', async () => {
    let resolvePush!: () => void;
    testState.sessions = [
      {
        session_id: 'session-1',
        display_name: 'Session 1',
      },
    ];
    testState.routerPushMock.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolvePush = resolve;
        }),
    );

    const wrapper = mountChat();
    await flushPromises();

    await wrapper.get('.session-item').trigger('click');
    await nextTick();

    expect(testState.routerPushMock).toHaveBeenCalledWith('/chat/session-1');
    expect(testState.loadSessionMessagesMock).toHaveBeenCalledWith('session-1');

    resolvePush();
    await flushPromises();
  });

  it('does not navigate away after another session wins a deletion race', async () => {
    let resolveDelete!: (deleted: boolean) => void;
    testState.currSessionId = 'session-a';
    testState.sessions = [
      { session_id: 'session-a', display_name: 'Session A' },
      { session_id: 'session-b', display_name: 'Session B' },
    ];
    testState.deleteSessionMock.mockImplementation(
      () =>
        new Promise<boolean>((resolve) => {
          resolveDelete = resolve;
        }),
    );

    const wrapper = mountChat();
    await flushPromises();
    const sessionItems = wrapper.findAll('.session-item');

    await sessionItems[0].findAll('.session-action-btn')[2].trigger('click');
    await flushPromises();
    expect(testState.deleteSessionMock).toHaveBeenCalledWith('session-a');

    await sessionItems[1].trigger('click');
    await flushPromises();
    expect(testState.currSessionIdRef?.value).toBe('session-b');

    resolveDelete(true);
    await flushPromises();

    expect(testState.routerPushMock).toHaveBeenCalledWith('/chat/session-b');
    expect(testState.routerPushMock).not.toHaveBeenCalledWith('/chat');
  });

  it('renders the provider workspace route without mounting the welcome state', async () => {
    testState.route.path = '/chat/models';
    testState.route.params = { conversationId: 'models' };

    const wrapper = mountChat();
    await flushPromises();

    expect(wrapper.find('.provider-workspace-stub').exists()).toBe(true);
    expect(wrapper.find('.welcome-title').exists()).toBe(false);
  });

  it('switches provider workspace types from the embedded selector', async () => {
    testState.route.path = '/chat/models';
    testState.route.params = { conversationId: 'models' };
    testState.route.query = {};

    const wrapper = mountChat();
    await flushPromises();

    const trigger = wrapper.get('.provider-type-trigger');
    expect(trigger.attributes('aria-label')).toBe(
      'providerWorkspace.selectType',
    );
    expect(trigger.text()).toContain('providerWorkspace.chatCompletion');

    const speechItem = wrapper
      .findAll('.provider-workspace-toolbar .v-list-item')
      .find((item) => item.text().includes('providerWorkspace.speechToText'));
    expect(speechItem).toBeDefined();
    await speechItem!.trigger('click');
    await flushPromises();
    expect(testState.routerPushMock).toHaveBeenCalledWith({
      path: '/chat/models',
      query: { type: 'speech_to_text' },
    });

    const ttsItem = wrapper
      .findAll('.provider-workspace-toolbar .v-list-item')
      .find((item) => item.text().includes('providerWorkspace.textToSpeech'));
    expect(ttsItem).toBeDefined();
    await ttsItem!.trigger('click');
    await flushPromises();
    expect(testState.routerPushMock).toHaveBeenCalledWith({
      path: '/chat/models',
      query: { type: 'text_to_speech' },
    });
  });

  it('renders the embedded provider page for the selected workspace type', async () => {
    testState.route.path = '/chat/models';
    testState.route.params = { conversationId: 'models' };
    testState.route.query = { type: 'speech_to_text' };

    const wrapper = mountChat();
    await flushPromises();

    const page = wrapper.get('.provider-page-stub');
    expect(page.attributes('data-default-tab')).toBe('speech_to_text');
    expect(page.attributes('data-embedded')).toBe('true');
    expect(wrapper.find('.provider-workspace-stub').exists()).toBe(false);
    expect(wrapper.get('.provider-type-trigger').text()).toContain(
      'providerWorkspace.speechToText',
    );
  });

  it('passes the project placeholder only to the project composer', async () => {
    testState.projects = [
      {
        project_id: 'project-1',
        title: 'Planning',
        emoji: 'P',
      },
    ];
    testState.selectedProjectId = 'project-1';

    const wrapper = mountChat();
    await flushPromises();

    expect(
      wrapper
        .get('.project-view-stub .chat-input-stub')
        .attributes('data-placeholder'),
    ).toBe('input.projectPlaceholder');
    expect(wrapper.find('.composer-shell .chat-input-stub').exists()).toBe(
      false,
    );
  });

  it('refreshes sessions only after associating a new project session', async () => {
    const calls: string[] = [];
    testState.projects = [
      { project_id: 'project-1', title: 'Planning', emoji: 'P' },
    ];
    testState.selectedProjectId = 'project-1';
    testState.newSessionMock.mockImplementation(async () => {
      calls.push('new-session');
      return 'session-new';
    });
    testState.addSessionToProjectMock.mockImplementation(async () => {
      calls.push('associate-project');
    });
    testState.getProjectSessionsMock.mockImplementation(async () => {
      calls.push('refresh-project');
      return [];
    });
    testState.getSessionsMock.mockImplementation(async () => {
      calls.push('refresh-ordinary');
    });

    const wrapper = mountChat();
    await flushPromises();
    calls.length = 0;

    await wrapper
      .find('.project-view-stub .chat-input-draft')
      .setValue('Project task');
    await wrapper.find('.project-view-stub .chat-input-send').trigger('click');
    await flushPromises();

    expect(calls).toEqual([
      'new-session',
      'associate-project',
      'refresh-project',
      'refresh-ordinary',
    ]);
  });

  it('refreshes ordinary sessions after creating a non-project session', async () => {
    const calls: string[] = [];
    testState.newSessionMock.mockImplementation(async () => {
      calls.push('new-session');
      return 'session-new';
    });
    testState.getSessionsMock.mockImplementation(async () => {
      calls.push('refresh-ordinary');
    });

    const wrapper = mountChat();
    await flushPromises();
    calls.length = 0;

    await wrapper.find('.composer-shell .chat-input-draft').setValue('Hello');
    await wrapper.find('.composer-shell .chat-input-send').trigger('click');
    await flushPromises();

    expect(calls).toEqual(['new-session', 'refresh-ordinary']);
  });

  it('opens the refs sidebar from the message list interaction path', async () => {
    testState.currSessionId = 'session-1';
    testState.sessions = [
      {
        session_id: 'session-1',
        display_name: 'Session 1',
      },
    ];
    testState.activeMessages = [
      {
        id: 'msg-1',
        content: {
          type: 'bot',
          message: [{ type: 'plain', text: 'hello' }],
        },
      },
    ];

    const wrapper = mountChat();
    await flushPromises();

    await wrapper.find('.open-refs-trigger').trigger('click');

    expect(wrapper.find('.refs-sidebar-stub').text()).toBe('1');
    expect(wrapper.get('.chat-main').classes()).toContain('has-side-panel');
  });

  it('falls back to the default model when the session has no saved selection', async () => {
    testState.currSessionId = 'session-1';
    testState.sessions = [
      {
        session_id: 'session-1',
        display_name: 'Session 1',
      },
    ];
    testState.activeMessages = [
      {
        id: 'msg-1',
        content: {
          type: 'bot',
          message: [{ type: 'plain', text: 'hello' }],
        },
      },
    ];
    localStorage.setItem('selectedProvider', 'stale-provider');
    localStorage.setItem('selectedProviderModel', 'stale-model');

    const wrapper = mountChat();
    await flushPromises();
    await wrapper.get('.session-item').trigger('click');
    await flushPromises();
    expect(localStorage.getItem('selectedProvider')).toBeNull();
    expect(localStorage.getItem('selectedProviderModel')).toBeNull();
    await wrapper.find('.regenerate-trigger').trigger('click');
    await flushPromises();

    expect(testState.regenerateMessageMock).toHaveBeenCalledWith(
      'session-1',
      expect.objectContaining({ id: 'msg-1' }),
      '',
      '',
      true,
      true,
    );
  });

  it('shows a scroll-to-bottom control after leaving the latest messages', async () => {
    testState.currSessionId = 'session-1';
    testState.sessions = [
      {
        session_id: 'session-1',
        display_name: 'Session 1',
      },
    ];
    testState.activeMessages = [
      {
        id: 'msg-1',
        content: {
          type: 'bot',
          message: [{ type: 'plain', text: 'hello' }],
        },
      },
    ];

    const wrapper = mountChat();
    await flushPromises();

    expect(wrapper.find('.scroll-to-bottom-btn').exists()).toBe(false);

    const panel = wrapper.get('.messages-panel').element as HTMLElement;
    Object.defineProperty(panel, 'scrollHeight', {
      configurable: true,
      value: 1200,
    });
    Object.defineProperty(panel, 'clientHeight', {
      configurable: true,
      value: 400,
    });
    Object.defineProperty(panel, 'scrollTop', {
      configurable: true,
      writable: true,
      value: 0,
    });

    await wrapper.get('.messages-panel').trigger('scroll');
    await flushPromises();

    const button = wrapper.get('.scroll-to-bottom-btn');
    expect(button.attributes('aria-label')).toBe('input.scrollToBottom');

    await button.trigger('click');
    await flushPromises();
    await nextAnimationFrame();
    await nextTick();

    expect(wrapper.find('.scroll-to-bottom-btn').exists()).toBe(false);
  });

  it('preserves user scrolling while earlier history loads', async () => {
    testState.currSessionId = 'session-1';
    testState.sessions = [
      {
        session_id: 'session-1',
        display_name: 'Session 1',
      },
    ];
    testState.activeMessages = [
      {
        id: 'msg-2',
        content: {
          type: 'bot',
          message: [{ type: 'plain', text: 'hello' }],
        },
      },
    ];
    testState.paginationBySession.set('session-1', {
      has_more: true,
      loading: false,
      error: undefined,
    });

    let resolveLoad: (() => void) | undefined;
    testState.loadEarlierMessagesMock.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolveLoad = resolve;
        }),
    );

    const wrapper = mountChat();
    await flushPromises();

    const panel = wrapper.get('.messages-panel').element as HTMLElement;
    Object.defineProperty(panel, 'scrollHeight', {
      configurable: true,
      value: 1000,
    });
    Object.defineProperty(panel, 'clientHeight', {
      configurable: true,
      value: 400,
    });
    Object.defineProperty(panel, 'scrollTop', {
      configurable: true,
      writable: true,
      value: 100,
    });

    const anchor = document.createElement('div');
    anchor.setAttribute('data-message-id', 'msg-2');
    let anchorTop = 200;
    anchor.getBoundingClientRect = () =>
      ({
        top: anchorTop,
        bottom: 0,
        left: 0,
        right: 0,
        width: 0,
        height: 0,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      }) as DOMRect;
    panel.appendChild(anchor);

    await wrapper.get('.messages-panel').trigger('scroll');
    await nextTick();

    // The browser may auto-adjust scrollTop while earlier messages are
    // inserted. overflow-anchor is disabled so this is a genuine user scroll.
    panel.scrollTop = 130;
    anchorTop = 300;
    resolveLoad?.();
    await flushPromises();
    await nextTick();

    expect(panel.scrollTop).toBe(260);
  });

  it('opens nested settings menus on click for coarse pointers', async () => {
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query.includes('pointer: coarse'),
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));

    try {
      const wrapper = mountChat();
      await flushPromises();

      const nestedMenus = wrapper
        .findAllComponents({ name: 'VMenu' })
        .filter(
          (menu) =>
            menu.props('openOnHover') === false &&
            menu.props('openOnClick') === true,
        );

      expect(nestedMenus.length).toBeGreaterThanOrEqual(2);
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });
});
