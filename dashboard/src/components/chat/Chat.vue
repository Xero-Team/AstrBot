<template>
  <div
    v-if="props.active"
    class="chat-ui"
    :class="{ 'is-dark': isDark, 'sidebar-collapsed': isSidebarCollapsed }"
  >
    <ChatSidebar
      v-model:collapsed="sidebarCollapsed"
      v-model:transport-mode="transportMode"
      :is-sidebar-collapsed="isSidebarCollapsed"
      :show-back-to-navigation="sidebarNavigation && !pairedNavigation"
      :paired-navigation="pairedNavigation"
      :projects="projects"
      :selected-project-id="selectedProjectId"
      :sessions="sidebarSessions"
      :curr-session-id="currSessionId"
      :is-provider-workspace="isProviderWorkspace"
      :loading-sessions="loadingSessions"
      :sessions-pagination="sessionsPagination"
      :is-dark="isDark"
      :is-touch-device="isTouchDevice"
      :language-options="languageOptions"
      :current-language="currentLanguage"
      :locale="locale"
      :is-session-running="isSessionRunning"
      @select-session="selectSession"
      @new-chat="startNewChat"
      @open-provider-workspace="openProviderWorkspace"
      @share-session="openShareDialog"
      @edit-session-title="editSidebarSessionTitle"
      @delete-session="deleteSidebarSession"
      @create-project="openCreateProjectDialog"
      @edit-project="openEditProjectDialog"
      @delete-project="handleDeleteProject"
      @select-project="selectProject"
      @switch-language="switchLanguage"
      @toggle-theme="toggleTheme"
      @load-sessions="handleLoadSessions"
      @search-sessions="handleSessionSearch"
      @back-to-navigation="backToNavigation"
    />

    <main
      class="chat-main"
      :class="{
        'empty-chat':
          !isProviderWorkspace &&
          !selectedProject &&
          !loadingMessages &&
          !activeMessages.length,
        'has-side-panel':
          threadPanelOpen || reasoningPanelOpen || refsSidebarOpen,
      }"
      v-on="dragEvents"
    >
      <transition name="drop-fade">
        <div
          v-if="isDragging && !isProviderWorkspace"
          class="chat-drop-overlay"
        >
          <div class="chat-drop-overlay-content">
            <v-icon size="48" color="primary">mdi-cloud-upload</v-icon>
            <span class="chat-drop-text">{{ tm('input.dropToUpload') }}</span>
          </div>
        </div>
      </transition>
      <section v-if="isProviderWorkspace" class="provider-workspace-shell">
        <div class="provider-workspace-toolbar">
          <StyledMenu location="bottom start" :offset="8">
            <template #activator="{ props: activatorProps }">
              <button
                v-bind="activatorProps"
                type="button"
                class="provider-type-trigger"
                :aria-label="tm('providerWorkspace.selectType')"
              >
                <v-icon :icon="selectedProviderWorkspaceType.icon" size="16" />
                <span>{{ selectedProviderWorkspaceType.label }}</span>
                <v-icon icon="mdi-chevron-down" size="16" />
              </button>
            </template>
            <v-list-item
              v-for="type in providerWorkspaceTypes"
              :key="type.value"
              class="styled-menu-item"
              rounded="md"
              :active="selectedProviderWorkspaceType.value === type.value"
              @click="openProviderWorkspace(type.value)"
            >
              <template #prepend>
                <v-icon :icon="type.icon" size="small" />
              </template>
              <v-list-item-title>{{ type.label }}</v-list-item-title>
            </v-list-item>
          </StyledMenu>
        </div>
        <div class="provider-workspace-body">
          <ProviderChatCompletionPanel
            v-if="providerWorkspaceType === 'chat_completion'"
            class="provider-workspace-page"
            :show-border="false"
          />
          <ProviderPage
            v-else
            class="provider-workspace-page"
            :default-tab="providerWorkspaceType"
            embedded
          />
        </div>
      </section>

      <ProjectView
        v-else-if="selectedProject"
        :project="selectedProject"
        :sessions="projectSessions"
        @select-session="selectProjectSession"
        @edit-session-title="editProjectSessionTitle"
        @delete-session="deleteProjectSession"
      >
        <ChatComposer
          ref="inputRef"
          project
          :chat-input-props="chatInputProps"
          :chat-input-listeners="chatInputListeners"
          :placeholder="tm('input.projectPlaceholder')"
        />
      </ProjectView>

      <template v-else>
        <section
          ref="messagesContainer"
          class="messages-panel"
          @scroll="handleMessagesScroll"
        >
          <v-progress-linear
            v-if="activeSessionPagination?.loading"
            class="history-loading"
            color="primary"
            height="2"
            indeterminate
            :aria-label="tm('history.loading')"
          />
          <div v-if="loadingMessages" class="center-state">
            <v-progress-circular indeterminate size="32" width="3" />
          </div>

          <div
            v-else-if="!activeMessages.length && activeSessionPagination?.error"
            class="welcome-state"
          >
            <ChatLoadError
              :message="tm('history.loadFailed')"
              :loading="loadingMessages"
              @retry="retryCurrentSessionLoad"
            />
          </div>

          <div v-else-if="sessionProject" class="session-project-breadcrumb">
            <span>{{ sessionProject.title }}</span>
            <v-icon size="16">mdi-chevron-right</v-icon>
            <span>{{ currentSessionTitle }}</span>
          </div>

          <div v-else-if="!activeMessages.length" class="welcome-state">
            <div class="welcome-title">{{ tm('welcome.title') }}</div>
          </div>

          <div
            v-if="!loadingMessages && activeMessages.length"
            class="messages-list-shell"
          >
            <ChatLoadError
              v-if="activeSessionPagination?.error"
              class="history-load-error"
              :message="tm('history.loadEarlierFailed')"
              :loading="activeSessionPagination.loading"
              @retry="retryCurrentSessionLoad"
            />
            <ChatMessageList
              v-model:edit-draft="messageEditDraft"
              :messages="activeMessages"
              :branch-labels="branchLabels"
              :is-dark="isDark"
              :is-streaming="
                Boolean(currSessionId && isSessionRunning(currSessionId))
              "
              :enable-edit="
                !Boolean(currSessionId && isSessionRunning(currSessionId))
              "
              enable-regenerate
              enable-thread-selection
              :is-touch-device="isTouchDevice"
              :sidebar-reasoning-message-id="
                reasoningPanelOpen
                  ? (activeReasoningTarget?.message.id ?? null)
                  : null
              "
              :sidebar-reasoning-block-index="
                reasoningPanelOpen
                  ? (activeReasoningTarget?.blockIndex ?? null)
                  : null
              "
              :manage-refs-sidebar="false"
              :editing-message-id="editingMessage?.id || null"
              :saving-edit="savingMessageEdit"
              @open-edit="openMessageEdit"
              @cancel-edit="cancelMessageEdit"
              @save-edit="saveMessageEdit"
              @regenerate="handleRegenerateMessage"
              @regenerate-with-model="handleRegenerateMessage"
              @select-bot-text="handleBotTextSelection"
              @open-thread="openThreadPanel"
              @open-reasoning="openReasoningPanel"
              @open-refs="openRefsSidebar"
              @select-branch="setBranchSelection"
              @button-click="handleButtonClick"
              @configure-models="openProviderWorkspace()"
            />
          </div>
        </section>

        <ChatComposer
          ref="inputRef"
          :chat-input-props="chatInputProps"
          :chat-input-listeners="chatInputListeners"
          :show-scroll-to-bottom="showScrollToBottom"
          @scroll-to-bottom="scrollToBottom"
        />
      </template>
    </main>

    <div
      v-if="threadSelection.visible"
      class="thread-selection-action"
      :style="{
        left: `${threadSelection.left}px`,
        top: `${threadSelection.top}px`,
      }"
    >
      <button
        class="thread-selection-button"
        type="button"
        @click="createThreadFromSelection"
      >
        {{ tm('thread.askInThread') }}
      </button>
    </div>

    <ProjectDialog
      v-model="projectDialogOpen"
      :project="editingProject"
      :saving="savingProject"
      @save="saveProject"
    />
    <SessionTitleDialog
      v-model="sessionTitleDialogOpen"
      v-model:title="sessionTitleDraft"
      :saving="savingSessionTitle"
      @save="saveSessionTitleDialog"
    />
    <ThreadPanel
      v-model="threadPanelOpen"
      :thread="activeThread"
      :is-dark="isDark"
      :is-touch-device="isTouchDevice"
      :deleting="deletingThread"
      :web-chat-step-up-tokens="webChatStepUpTokens"
      :get-provider-selection="getSelectedProviderSelection"
      @delete="deleteThread"
      @consume-step-up="webChatStepUpTokens = null"
      @configure-models="openProviderWorkspace()"
    />
    <ReasoningSidebar
      v-model="reasoningPanelOpen"
      :parts="activeReasoningParts"
      :is-dark="isDark"
    />
    <RefsSidebar v-model="refsSidebarOpen" :refs="selectedRefs" />
    <DashboardStepUpDialog
      :model-value="stepUpDialogOpen"
      :loading="stepUpLoading"
      :error-message="stepUpError"
      @update:model-value="(value) => !value && cancelWebChatTools()"
      @confirm="submitStepUp"
      @cancel="cancelWebChatTools"
    />
    <ShareSessionDialog
      v-model="shareDialogOpen"
      :session-id="shareSessionId"
    />
  </div>
</template>

<script setup lang="ts">
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  provide,
  ref,
  watch,
} from 'vue';
import { useRoute } from 'vue-router';
import { useDisplay } from 'vuetify';
import ProjectDialog from '@/components/chat/ProjectDialog.vue';
import ProjectView from '@/components/chat/ProjectView.vue';
import ChatSidebar from '@/components/chat/ChatSidebar.vue';
import ChatComposer from '@/components/chat/ChatComposer.vue';
import SessionTitleDialog from '@/components/chat/SessionTitleDialog.vue';
import {
  readStoredValue,
  writeStoredValue,
} from '@/components/chat/chatHelpers';
import DashboardStepUpDialog from '@/components/shared/DashboardStepUpDialog.vue';
import StyledMenu from '@/components/shared/StyledMenu.vue';
import ChatMessageList from '@/components/chat/ChatMessageList.vue';
import ChatLoadError from '@/components/chat/ChatLoadError.vue';
import ShareSessionDialog from '@/components/chat/ShareSessionDialog.vue';
import ReasoningSidebar from '@/components/chat/ReasoningSidebar.vue';
import ThreadPanel from '@/components/chat/ThreadPanel.vue';
import RefsSidebar from '@/components/chat/message_list_comps/RefsSidebar.vue';
import { useSessions, type Session } from '@/composables/useSessions';
import type { MultiModelSelection } from '@/components/chat/MultiModelMenu.vue';
import { useMessages, type TransportMode } from '@/composables/useMessages';
import type { ChatRecord } from '@/domain/chat';
import { useMediaHandling } from '@/composables/useMediaHandling';
import { useChatVoice } from '@/composables/useChatVoice';
import { useProjects } from '@/composables/useProjects';
import { useDragUpload } from '@/composables/useDragUpload';
import { useTokenUsage } from '@/components/chat/useTokenUsage';
import { useCustomizerStore } from '@/stores/customizer';
import ProviderChatCompletionPanel from '@/components/provider/ProviderChatCompletionPanel.vue';
import ProviderPage from '@/views/ProviderPage.vue';
import { useLanguageSwitcher, useModuleI18n } from '@/i18n/composables';
import { useConfirmDialog } from '@/utils/confirmDialog';
import { useToast } from '@/utils/toast';
import { useDashboardStepUp } from '@/composables/useDashboardStepUp';
import { useChatDraft } from '@/components/chat/useChatDraft';
import { useChatMessageActions } from '@/components/chat/useChatMessageActions';
import { useChatModels } from '@/components/chat/useChatModels';
import { useChatScroll } from '@/components/chat/useChatScroll';
import { useChatSend } from '@/components/chat/useChatSend';
import { useChatSessions } from '@/components/chat/useChatSessions';
import { useChatWorkspace } from '@/components/chat/useChatWorkspace';

const props = withDefaults(defineProps<{ active?: boolean }>(), {
  active: true,
});

const route = useRoute();
const { lgAndUp } = useDisplay();
const customizer = useCustomizerStore();
const { tm } = useModuleI18n('features/chat');
const confirmDialog = useConfirmDialog();
const toast = useToast();
const webChatStepUpTokens = ref<Record<string, string> | null>(null);
const { languageOptions, currentLanguage, switchLanguage, locale } =
  useLanguageSwitcher();

const {
  sessions,
  sessionsPagination,
  currSessionId,
  getSessions,
  setSessionSearch,
  newSession,
  newChat,
  deleteSession,
  updateSessionTitle,
} = useSessions();

const {
  projects,
  selectedProjectId,
  getProjects,
  createProject,
  updateProject,
  deleteProject: deleteProjectById,
  addSessionToProject,
  getProjectSessions,
} = useProjects();

const {
  stagedFiles,
  stagedImagesUrl,
  stagedAudioUrl,
  stagedNonImageFiles,
  processAndUploadImage,
  processAndUploadFile,
  handlePaste,
  removeImage,
  removeAudio,
  removeFile,
  failedUploadViews,
  activeUploadViews,
  retryFailedUpload,
  discardFailedUpload,
  cancelActiveUpload,
  clearStaged,
  cleanupMediaCache,
} = useMediaHandling();

const sidebarCollapsed = ref(false);
const inputRef = ref<InstanceType<typeof ChatComposer> | null>(null);
const replyTarget = ref<ChatRecord | null>(null);
const enableStreaming = ref(true);
const enableReasoning = ref(true);
const sendShortcut = ref<'enter' | 'shift_enter'>('enter');
const transportMode = ref<TransportMode>(
  (readStoredValue('chat.transportMode') as TransportMode) === 'websocket'
    ? 'websocket'
    : 'sse',
);

const {
  draft,
  flushDraft,
  getDraftSessionId,
  clearDraftAfterSend,
  clearSessionDraft,
} = useChatDraft({ currentSessionId: currSessionId });

const {
  dialogOpen: stepUpDialogOpen,
  loading: stepUpLoading,
  errorMessage: stepUpError,
  webChatExpiresAt: webChatStepUpExpiresAt,
  requestWebChatStepUp,
  submitStepUp,
  cancelStepUp,
} = useDashboardStepUp();

const selectedProject = computed(
  () =>
    projects.value.find(
      (project) => project.project_id === selectedProjectId.value,
    ) || null,
);

const {
  loadingMessages,
  sending,
  loadedSessions,
  paginationBySession,
  sessionProjects,
  sessionDetails,
  activeMessages,
  isSessionRunning,
  isUserMessage,
  messageParts,
  loadSessionMessages,
  loadEarlierMessages,
  createLocalExchange,
  createLocalBranchRecord,
  branchLabels,
  setBranchSelection,
  sendMessageStream,
  sendButtonInteraction,
  editMessage,
  continueEditedMessage,
  regenerateMessage,
  stopSession,
  cleanupConnections,
  resumeSessionRun,
} = useMessages({
  currentSessionId: currSessionId,
  webchatStepUpTokens: webChatStepUpTokens,
  onSessionsChanged: getSessions,
  onStreamUpdate: (sessionId) => {
    if (sessionId === currSessionId.value && shouldStickToBottom.value) {
      scrollToBottom();
    }
  },
  onMcpInputRequest: (payload, respond) => {
    const server = String(payload.server_name || 'MCP server');
    const message = String(
      payload.message || 'This MCP server requests input.',
    );
    if (payload.mode === 'url') {
      const url = String(payload.url || '');
      if (
        window.confirm(
          tm('interaction.openUrl', {
            server,
            message,
            url: String(payload.url_display || url),
          }),
        )
      ) {
        window.open(url, '_blank', 'noopener,noreferrer');
        respond({ action: 'accept' });
      } else {
        respond({ action: 'cancel' });
      }
      return;
    }
    const schema = payload.schema as {
      properties?: Record<string, { type?: string; title?: string }>;
      required?: string[];
    };
    if (!schema?.properties) {
      respond({ action: 'cancel' });
      return;
    }
    if (!window.confirm(tm('interaction.formAccept', { server, message }))) {
      respond({ action: 'decline' });
      return;
    }
    const content: Record<string, unknown> = {};
    for (const [name, definition] of Object.entries(schema.properties)) {
      const value = window.prompt(
        tm('interaction.fieldPrompt', { field: definition.title || name }),
        '',
      );
      if (value === null) {
        respond({ action: 'cancel' });
        return;
      }
      if (definition.type === 'integer')
        content[name] = Number.parseInt(value, 10);
      else if (definition.type === 'number') content[name] = Number(value);
      else if (definition.type === 'boolean')
        content[name] = value.toLowerCase() === 'true';
      else content[name] = value;
    }
    if ((schema.required || []).some((name) => content[name] === '')) {
      window.alert(tm('interaction.invalidForm'));
      respond({ action: 'cancel' });
      return;
    }
    respond({ action: 'accept', content });
  },
});

function handleButtonClick(payload: {
  message: ChatRecord;
  callbackData: string;
}) {
  if (!currSessionId.value) return;
  sendButtonInteraction({
    sessionId: currSessionId.value,
    sourceMessageId: payload.message.id,
    callbackData: payload.callbackData,
  });
}

const { selectedTokenProviderId, tokenUsageIndicator, loadTokenProviders } =
  useTokenUsage({ tm, activeMessages, isUserMessage });

const {
  getSelectedProviderSelection,
  restoreSessionProviderSelection,
  writeSessionProviderSelection,
  multiModelEnabled,
  multiModelMax,
  multiModelSelection,
  loadChatFeatures,
} = useChatModels({
  currentSessionId: currSessionId,
  selectedTokenProviderId,
  getInputSelection: () => inputRef.value?.getCurrentSelection() ?? null,
});

const canSend = computed(
  () =>
    Boolean(draft.value.trim() || stagedFiles.value.length) && !sending.value,
);

const scroll = useChatScroll({
  currentSessionId: currSessionId,
  activeMessages,
  loadingMessages,
  paginationBySession,
  loadEarlierMessages,
  loadSessionMessages,
  hideThreadSelection: () => {
    actions.hideThreadSelection();
  },
});
const {
  messagesContainer,
  shouldStickToBottom,
  activeSessionPagination,
  showScrollToBottom,
  handleMessagesScroll,
  retryCurrentSessionLoad,
  scrollToBottom,
  autoScrollOnMessagesChanged,
  cleanupScroll,
} = scroll;

const actions = useChatMessageActions({
  currentSessionId: currSessionId,
  activeMessages,
  messagesContainer,
  isUserMessage,
  messageParts,
  editMessage,
  continueEditedMessage,
  regenerateMessage,
  enableStreaming,
  enableReasoning,
  getSelectedProviderSelection,
  writeSessionProviderSelection,
  scrollToBottom,
  toast,
  confirmDialog,
  tm,
});
const {
  messageEditDraft,
  editingMessage,
  savingMessageEdit,
  threadPanelOpen,
  activeThread,
  reasoningPanelOpen,
  activeReasoningTarget,
  deletingThread,
  refsSidebarOpen,
  selectedRefs,
  threadSelection,
  activeReasoningParts,
  openMessageEdit,
  cancelMessageEdit,
  saveMessageEdit,
  handleRegenerateMessage,
  handleBotTextSelection,
  createThreadFromSelection,
  openThreadPanel,
  openRefsSidebar,
  openReasoningPanel,
  deleteThread,
  replyPreview,
  closeSecondaryPanels,
} = actions;

const {
  activeWorkspace,
  isProviderWorkspace,
  providerWorkspaceType,
  providerWorkspaceTypes,
  selectedProviderWorkspaceType,
  showChatWorkspace,
  openProviderWorkspace,
  backToNavigation,
} = useChatWorkspace({
  closeSecondaryPanels,
  closeMobileSidebar,
  tm,
});

const {
  projectDialogOpen,
  editingProject,
  savingProject,
  sessionTitleDialogOpen,
  sessionTitleDraft,
  savingSessionTitle,
  projectSessions,
  loadingSessions,
  handleSessionSearch,
  handleLoadSessions,
  sessionTitle,
  startNewChat,
  openCreateProjectDialog,
  openEditProjectDialog,
  selectProject,
  loadProjectSessions,
  handleDeleteProject,
  saveSessionTitleDialog,
  editSidebarSessionTitle,
  deleteSidebarSession,
  selectProjectSession,
  editProjectSessionTitle,
  deleteProjectSession,
  saveProject,
  selectSession,
} = useChatSessions({
  sessions,
  currentSessionId: currSessionId,
  loadedSessions,
  sessionDetails,
  getSessions,
  setSessionSearch,
  newChat,
  deleteSession,
  updateSessionTitle,
  projects,
  selectedProjectId,
  createProject,
  updateProject,
  deleteProject: deleteProjectById,
  getProjectSessions,
  loadSessionMessages,
  restoreSessionRun: resumeSessionRun,
  restoreSessionProviderSelection,
  clearSessionDraft,
  replyTarget,
  showChatWorkspace,
  closeMobileSidebar,
  focusChatInput,
  scrollToBottom,
  tm,
  confirmDialog,
});

const {
  webChatToolsEnabled,
  sendCurrentMessage,
  toggleWebChatTools,
  cancelWebChatTools,
  handleChatConfigChange,
} = useChatSend({
  canSend,
  draft,
  getDraftSessionId,
  clearDraftAfterSend,
  sending,
  currentSessionId: currSessionId,
  selectedProjectId,
  selectedProject,
  sessions,
  sessionProjects,
  newSession,
  addSessionToProject,
  loadProjectSessions,
  getSessions,
  updateSessionTitle,
  getSelectedProviderSelection,
  writeSessionProviderSelection,
  multiModelEnabled,
  multiModelSelection,
  createLocalExchange,
  createLocalBranchRecord,
  branchLabels,
  sendMessageStream,
  stagedFiles,
  clearStaged,
  replyTarget,
  transportMode,
  enableStreaming,
  enableReasoning,
  scrollToBottom,
  focusChatInput,
  webChatStepUpTokens,
  requestWebChatStepUp,
  cancelStepUp,
});

const {
  mode: recordingMode,
  busy: voiceBusy,
  levels: audioLevels,
  isRecording,
  sttProviders,
  selectedSttProvider,
  loadProviders: loadSttProviders,
  start: startRecording,
  finish: stopRecording,
  cancel: cancelRecording,
} = useChatVoice({
  draft,
  stagedFiles,
  contextKey: () =>
    `${currSessionId.value}:${selectedProjectId.value}:${activeWorkspace.value}:${props.active}`,
  send: sendCurrentMessage,
  configureStt: () => {
    void openProviderWorkspace('speech_to_text');
  },
});

const { isDragging, dragEvents } = useDragUpload((files) => {
  if (isProviderWorkspace.value) return;
  void handleFilesSelected(files);
});

watch(isProviderWorkspace, (open) => {
  if (!open) void loadSttProviders();
});

watch(webChatStepUpExpiresAt, (expiresAt) => {
  if (expiresAt === null) webChatStepUpTokens.value = null;
});

const shareDialogOpen = ref(false);
const shareSessionId = ref('');
function openShareDialog(session: Session) {
  shareSessionId.value = session.session_id;
  shareDialogOpen.value = true;
}

watch(currSessionId, (sessionId, previousSessionId) => {
  if (!previousSessionId || sessionId === previousSessionId) return;
  cancelStepUp();
  webChatStepUpTokens.value = null;
  cleanupConnections(previousSessionId);
});

const pointerMediaQuery = window.matchMedia('(pointer: coarse)');
const isTouchDevice = ref<boolean>(pointerMediaQuery.matches);
const handlePointerChange = (event: MediaQueryListEvent) => {
  isTouchDevice.value = event.matches;
};
pointerMediaQuery.addEventListener('change', handlePointerChange);

watch(transportMode, (mode) => {
  writeStoredValue('chat.transportMode', mode);
});

const isSidebarCollapsed = computed(() =>
  lgAndUp.value ? sidebarCollapsed.value : !customizer.chatSidebarOpen,
);
const sidebarNavigation = computed(() => customizer.chatNavigationInSidebar);
const pairedNavigation = computed(
  () => sidebarNavigation.value && lgAndUp.value,
);
const isDark = computed(() => customizer.uiTheme === 'AstrBotDark');
const currentSession = computed(
  () =>
    sessions.value.find(
      (session) => session.session_id === currSessionId.value,
    ) ||
    projectSessions.value.find(
      (session) => session.session_id === currSessionId.value,
    ) ||
    sessionDetails.get(currSessionId.value) ||
    null,
);
const sessionProject = computed(() =>
  currSessionId.value
    ? (sessionProjects.get(currSessionId.value) ?? null)
    : null,
);
const sidebarSessions = computed<Session[]>(() => {
  const current = currentSession.value;
  if (
    current &&
    !sessionProject.value &&
    !sessions.value.some((session) => session.session_id === current.session_id)
  ) {
    return [current, ...sessions.value];
  }
  return sessions.value;
});
const currentSessionTitle = computed(() =>
  currentSession.value ? sessionTitle(currentSession.value) : '',
);
const chatInputReplyTarget = computed(() =>
  replyTarget.value?.id === null || replyTarget.value?.id === undefined
    ? null
    : {
        messageId: replyTarget.value.id,
        selectedText: replyPreview(replyTarget.value.id, ''),
      },
);

const chatInputProps = computed(() => ({
  prompt: draft.value,
  stagedImagesUrl: stagedImagesUrl.value,
  stagedAudioUrl: stagedAudioUrl.value,
  stagedFiles: stagedNonImageFiles.value,
  failedUploads: failedUploadViews.value,
  activeUploads: activeUploadViews.value,
  disabled: sending.value,
  enableStreaming: enableStreaming.value,
  enableReasoning: enableReasoning.value,
  isRecording: isRecording.value,
  recordingMode: recordingMode.value,
  voiceBusy: voiceBusy.value,
  audioLevels: audioLevels.value,
  sttProviders: sttProviders.value,
  sttProvider: selectedSttProvider.value,
  isRunning: Boolean(
    currSessionId.value && isSessionRunning(currSessionId.value),
  ),
  tokenUsage: tokenUsageIndicator.value,
  webChatToolsEnabled: webChatToolsEnabled.value,
  sessionId: currSessionId.value || null,
  currentSession: currentSession.value,
  replyTo: chatInputReplyTarget.value,
  sendShortcut: sendShortcut.value,
  multiModelEnabled: multiModelEnabled.value,
  multiModelMax: multiModelMax.value,
  multiModelSelection: multiModelSelection.value,
}));

const chatInputListeners = {
  send: sendCurrentMessage,
  stop: stopCurrentSession,
  toggleStreaming,
  toggleReasoning: () => {
    enableReasoning.value = !enableReasoning.value;
  },
  removeImage,
  removeAudio,
  removeFile,
  retryFailedUpload,
  discardFailedUpload,
  cancelActiveUpload,
  startRecording,
  stopRecording,
  cancelRecording,
  pasteImage: handlePaste,
  fileSelect: handleFilesSelected,
  clearReply: () => {
    replyTarget.value = null;
  },
  configChanged: handleChatConfigChange,
  configureStt: () => {
    void openProviderWorkspace('speech_to_text');
  },
  toggleWebChatTools,
  'update:sttProvider': (value: string) => {
    selectedSttProvider.value = value;
  },
  'update:prompt': (value: string) => {
    draft.value = value;
  },
  'update:multiModelSelection': (value: MultiModelSelection[]) => {
    multiModelSelection.value = value;
  },
};

provide('isDark', isDark);

onMounted(async () => {
  window.addEventListener('beforeunload', flushDraft);
  loadingSessions.value = true;
  try {
    await Promise.all([
      getSessions(),
      getProjects(),
      loadTokenProviders(),
      loadChatFeatures(),
    ]);
    const routeSessionId = getRouteSessionId();
    if (routeSessionId === 'models') {
      activeWorkspace.value = 'providers';
    } else if (routeSessionId) {
      await selectSession(routeSessionId, false);
    }
  } finally {
    loadingSessions.value = false;
  }
});

onBeforeUnmount(() => {
  flushDraft();
  window.removeEventListener('beforeunload', flushDraft);
  cleanupScroll();
  pointerMediaQuery.removeEventListener('change', handlePointerChange);
  cleanupMediaCache();
});

watch(
  () => route.params.conversationId,
  async () => {
    const routeSessionId = getRouteSessionId();
    if (routeSessionId === 'models') {
      activeWorkspace.value = 'providers';
      return;
    }
    if (routeSessionId && routeSessionId !== currSessionId.value) {
      showChatWorkspace();
      selectedProjectId.value = null;
      await selectSession(routeSessionId, false);
    } else if (!routeSessionId && currSessionId.value) {
      showChatWorkspace();
      currSessionId.value = '';
    }
  },
);

watch(activeMessages, () => {
  autoScrollOnMessagesChanged();
});

function getRouteSessionId() {
  const raw = route.params.conversationId;
  return Array.isArray(raw) ? raw[0] : raw || '';
}

function closeMobileSidebar() {
  if (!lgAndUp.value) {
    customizer.SET_CHAT_SIDEBAR(false);
  }
}

async function focusChatInput() {
  await nextTick();
  window.requestAnimationFrame(() => {
    inputRef.value?.focusInput();
  });
}

async function handleFilesSelected(files: FileList) {
  const selectedFiles = Array.from(files || []);
  for (const file of selectedFiles) {
    if (file.type.startsWith('image/')) {
      await processAndUploadImage(file);
    } else {
      await processAndUploadFile(file);
    }
  }
}

function toggleStreaming() {
  enableStreaming.value = !enableStreaming.value;
}

async function stopCurrentSession() {
  if (!currSessionId.value) return;
  try {
    await stopSession(currSessionId.value);
  } catch (error) {
    console.error('Failed to stop session:', error);
  }
}

function toggleTheme() {
  customizer.SET_THEME_MODE(isDark.value ? 'light' : 'dark');
}
</script>

<style scoped>
.chat-ui {
  --chat-sidebar-bg: rgb(var(--v-theme-surface));
  --chat-session-active-bg: rgb(var(--v-theme-surface-variant));
  --chat-page-bg: rgb(var(--v-theme-background));
  --chat-border: rgb(var(--v-theme-outline-variant));
  --chat-muted: rgb(var(--v-theme-on-surface-variant));
  position: relative;
  display: flex;
  flex: 1 1 0%;
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  background: var(--chat-page-bg);
  color: rgb(var(--v-theme-on-surface));
  font-family: var(--astrbot-font-ui);
}

:global(.dashboard-appearance-active .chat-ui) {
  --chat-page-bg: transparent;
  --chat-sidebar-bg: var(--dashboard-wallpaper-surface);
}

.chat-main {
  flex: 1 1 0%;
  min-width: 0;
  min-height: 0;
  height: 100%;
  max-height: 100%;
  display: flex;
  flex-direction: column;
  position: relative;
  overflow: hidden;
  align-self: stretch;
}

.chat-drop-overlay {
  position: absolute;
  z-index: 100;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  pointer-events: none;
  border: 2px dashed rgba(var(--v-theme-primary), 0.45);
  border-radius: 16px;
  background-color: rgba(var(--v-theme-primary), 0.12);
}

.chat-drop-overlay-content {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
}

.chat-drop-text {
  color: rgb(var(--v-theme-primary));
  font-size: 16px;
  font-weight: 500;
}

.drop-fade-enter-active,
.drop-fade-leave-active {
  transition: opacity 0.2s ease;
}

.drop-fade-enter-from,
.drop-fade-leave-to {
  opacity: 0;
}

.chat-main.empty-chat {
  justify-content: center;
}

.provider-workspace-shell {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
  overflow: hidden;
}

.provider-workspace-toolbar {
  align-items: center;
  display: flex;
  flex: 0 0 auto;
  padding: 10px 16px 6px;
}

.provider-type-trigger {
  align-items: center;
  background: transparent;
  border: 0;
  border-radius: 8px;
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
  display: inline-flex;
  font: inherit;
  font-size: 0.8125rem;
  font-weight: 600;
  gap: 8px;
  padding: 4px 8px;
  white-space: nowrap;
}

.provider-type-trigger:hover,
.provider-type-trigger:focus-visible {
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.provider-workspace-body {
  display: flex;
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.provider-workspace-page {
  flex: 1;
  height: 100%;
  min-height: 0;
  width: 100%;
}

.messages-panel {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-anchor: none;
  padding: 24px max(24px, calc((100% - 980px) / 2)) 18px;
}

.history-loading {
  position: sticky;
  top: 0;
  z-index: 2;
  pointer-events: none;
}

.history-load-error {
  margin: 0 auto 12px;
}

.empty-chat .messages-panel {
  flex: 0 0 auto;
  min-height: auto;
  overflow: visible;
  padding: 0 max(24px, calc((100% - 980px) / 2)) 20px;
}

.center-state,
.welcome-state {
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
}

.empty-chat .welcome-state {
  height: auto;
}

.welcome-title {
  font-size: 28px;
  font-weight: 800;
}

.welcome-subtitle {
  margin-top: 8px;
  color: var(--chat-muted);
  font-size: 16px;
}

.session-project-breadcrumb {
  display: flex;
  align-items: center;
  gap: 6px;
  max-width: min(760px, 82%);
  margin-bottom: 18px;
  color: var(--chat-muted);
  font-size: 13px;
  font-weight: 500;
}

.session-project-breadcrumb span {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.thread-selection-action {
  position: fixed;
  z-index: 1200;
  pointer-events: auto;
}

.thread-selection-button {
  min-height: 34px;
  padding: 0 14px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.14);
  border-radius: 999px;
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-on-surface));
  box-shadow: 0 10px 28px rgba(0, 0, 0, 0.14);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
}

kbd {
  padding: 1px 5px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.08);
  font: inherit;
}

:deep(.hr-node) {
  margin-top: 1.25rem;
  margin-bottom: 1.25rem;
  opacity: 0.5;
  border-top-width: 0.3px;
}

:deep(.paragraph-node) {
  margin: 0.5rem 0;
  line-height: 1.7;
}

:deep(.list-node) {
  margin-top: 0.5rem;
  margin-bottom: 0.5rem;
}

@media (max-width: 760px) {
  .messages-panel {
    padding: 18px 14px;
  }
}
</style>
