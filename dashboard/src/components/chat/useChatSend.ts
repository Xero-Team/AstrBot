import { computed, nextTick, ref, type Ref } from 'vue';
import type { Project } from '@/components/chat/ProjectList.vue';
import type { StagedFileInfo } from '@/composables/useMediaHandling';
import type { Session } from '@/composables/useSessions';
import type {
  CreateLocalExchangeOptions,
  SendMessageStreamOptions,
  TransportMode,
} from '@/composables/messagesTypes';
import type {
  BranchGroup,
  ChatRecord,
  ChatSessionProject,
  MessagePart,
} from '@/domain/chat';
import type { MultiModelSelection } from '@/components/chat/MultiModelMenu.vue';
import type { ChatProviderSelection } from './useChatModels';

interface ChatSendOptions {
  canSend: Ref<boolean>;
  draft: Ref<string>;
  getDraftSessionId: () => string;
  clearDraftAfterSend: (draftSessionId: string) => void;
  sending: Ref<boolean>;
  currentSessionId: Ref<string>;
  selectedProjectId: Ref<string | null>;
  selectedProject: Ref<Project | null>;
  sessions: Ref<Session[]>;
  sessionProjects: Map<string, ChatSessionProject | null>;
  newSession: () => Promise<string>;
  addSessionToProject: (
    sessionId: string,
    projectId: string,
  ) => Promise<unknown>;
  loadProjectSessions: (projectId?: string | null) => Promise<void>;
  getSessions: () => Promise<void> | void;
  updateSessionTitle: (sessionId: string, title: string) => void;
  getSelectedProviderSelection: () => ChatProviderSelection;
  writeSessionProviderSelection: (
    sessionId: string,
    selection: { providerId?: string; modelName?: string } | null,
  ) => void;
  multiModelEnabled: Ref<boolean>;
  multiModelSelection: Ref<MultiModelSelection[]>;
  createLocalExchange: (options: CreateLocalExchangeOptions) => {
    userRecord: ChatRecord;
    botRecord: ChatRecord;
  };
  createLocalBranchRecord: (
    sessionId: string,
    messageId: string,
    branch: BranchGroup,
  ) => ChatRecord;
  branchLabels: Map<string, string[]>;
  sendMessageStream: (options: SendMessageStreamOptions) => void;
  stagedFiles: Ref<StagedFileInfo[]>;
  clearStaged: (options?: { revokeUrls?: boolean }) => void;
  replyTarget: Ref<ChatRecord | null>;
  transportMode: Ref<TransportMode>;
  enableStreaming: Ref<boolean>;
  enableReasoning: Ref<boolean>;
  scrollToBottom: () => void;
  focusChatInput: () => Promise<void>;
  webChatStepUpTokens: Ref<Record<string, string> | null>;
  requestWebChatStepUp: (
    sessionId: string,
  ) => Promise<Record<string, string> | null>;
  cancelStepUp: () => void;
}

/** Manage outgoing chat turns, reply context, and WebChat tool step-up state. */
export function useChatSend(options: ChatSendOptions) {
  const activeConfigId = ref<string | null>(null);
  const webChatToolsEnabled = computed(
    () => options.webChatStepUpTokens.value !== null,
  );

  function buildOutgoingParts(text: string): MessagePart[] {
    const parts: MessagePart[] = [];
    if (
      options.replyTarget.value?.id !== null &&
      options.replyTarget.value?.id !== undefined
    ) {
      parts.push({
        type: 'reply',
        message_id: options.replyTarget.value.id,
        selected_text: '',
      });
    }
    if (text) {
      parts.push({ type: 'plain', text });
    }
    options.stagedFiles.value.forEach((file) => {
      parts.push({
        type: file.type,
        attachment_id: file.attachment_id,
        filename: file.filename,
        embedded_url: file.url,
      });
    });
    return parts;
  }

  function updateTitleFromText(sessionId: string, text: string) {
    const session = options.sessions.value.find(
      (item) => item.session_id === sessionId,
    );
    if (!session || session.display_name || !text) return;
    options.updateSessionTitle(sessionId, text.slice(0, 40));
  }

  /** Create the target session if needed, then start one chat request. */
  async function sendCurrentMessage() {
    if (!options.canSend.value) return;

    const draftSessionId = options.getDraftSessionId();
    const draftText = options.draft.value;
    const text = draftText.trim();
    const outgoingParts = buildOutgoingParts(text);
    options.sending.value = true;
    try {
      let sessionId = options.currentSessionId.value;
      const targetProjectId = options.selectedProjectId.value;
      const targetProject = options.selectedProject.value;
      if (!sessionId) {
        sessionId = await options.newSession();
        await nextTick();
        options.draft.value = draftText;
        if (targetProjectId) {
          await options.addSessionToProject(sessionId, targetProjectId);
          options.sessionProjects.set(
            sessionId,
            targetProject
              ? {
                  project_id: targetProject.project_id,
                  title: targetProject.title,
                  emoji: targetProject.emoji,
                }
              : null,
          );
          await options.loadProjectSessions(targetProjectId);
          options.selectedProjectId.value = null;
        }
        // Refresh only after the project association completes. Otherwise the
        // newly created project session briefly appears in the ordinary list.
        await options.getSessions();
      }

      const messageId =
        crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;
      const selection = options.getSelectedProviderSelection();
      const branchModels =
        options.multiModelEnabled.value &&
        options.multiModelSelection.value.length > 1
          ? options.multiModelSelection.value
          : [];
      const primaryModel = branchModels[0];
      if (primaryModel) {
        options.writeSessionProviderSelection(sessionId, {
          providerId: primaryModel.provider,
          modelName: primaryModel.model,
        });
      } else {
        options.writeSessionProviderSelection(sessionId, selection);
      }
      const { userRecord, botRecord } = options.createLocalExchange({
        sessionId,
        messageId,
        parts: outgoingParts,
      });
      updateTitleFromText(sessionId, text);

      options.clearDraftAfterSend(draftSessionId);
      options.replyTarget.value = null;
      options.clearStaged({ revokeUrls: false });
      options.scrollToBottom();

      if (branchModels.length > 1) {
        const groupId = messageId;
        const total = branchModels.length;
        const primaryBranch = {
          group_id: groupId,
          index: 0,
          total,
          provider: primaryModel.provider,
          model: primaryModel.model,
        };
        botRecord.branchGroup = primaryBranch;
        const labels = options.branchLabels.get(groupId) || [];
        labels[0] = primaryModel.model || primaryModel.provider;
        options.branchLabels.set(groupId, labels);

        options.sendMessageStream({
          sessionId,
          messageId,
          parts: outgoingParts,
          transport: 'sse',
          enableStreaming: options.enableStreaming.value,
          enableReasoning: options.enableReasoning.value,
          selectedProvider: primaryModel.provider,
          selectedModel: primaryModel.model,
          userRecord,
          botRecord,
          branch: primaryBranch,
        });

        branchModels.slice(1).forEach((model, offset) => {
          const index = offset + 1;
          const branchId = `${messageId}-branch-${index}`;
          const branch = {
            group_id: groupId,
            index,
            total,
            provider: model.provider,
            model: model.model,
          };
          const branchRecord = options.createLocalBranchRecord(
            sessionId,
            branchId,
            branch,
          );
          options.sendMessageStream({
            sessionId,
            messageId: branchId,
            parts: outgoingParts,
            transport: 'sse',
            enableStreaming: options.enableStreaming.value,
            enableReasoning: options.enableReasoning.value,
            selectedProvider: model.provider,
            selectedModel: model.model,
            botRecord: branchRecord,
            skipUserHistory: true,
            branch,
          });
        });
      } else {
        options.sendMessageStream({
          sessionId,
          messageId,
          parts: outgoingParts,
          transport: options.transportMode.value,
          enableStreaming: options.enableStreaming.value,
          enableReasoning: options.enableReasoning.value,
          selectedProvider: selection?.providerId || '',
          selectedModel: selection?.modelName || '',
          userRecord,
          botRecord,
        });
      }
    } catch (error) {
      console.error('Failed to send message:', error);
    } finally {
      options.sending.value = false;
      await options.focusChatInput();
    }
  }

  async function toggleWebChatTools() {
    if (webChatToolsEnabled.value) {
      cancelWebChatTools();
      return;
    }
    const sessionId =
      options.currentSessionId.value || (await options.newSession());
    const tokens = await options.requestWebChatStepUp(sessionId);
    if (tokens) options.webChatStepUpTokens.value = tokens;
  }

  function cancelWebChatTools() {
    options.cancelStepUp();
    options.webChatStepUpTokens.value = null;
  }

  function handleChatConfigChange(payload: {
    configId: string;
    agentRunnerType: string;
  }) {
    const configId = payload.configId || 'default';
    const previousConfigId = activeConfigId.value;
    activeConfigId.value = configId;
    if (!previousConfigId || previousConfigId === configId) return;
    // A proof is bound to the config route as well as the WebChat session.
    // Clear it immediately when the user changes the selected profile instead
    // of relying on a later authorization failure.
    cancelWebChatTools();
  }

  return {
    webChatToolsEnabled,
    sendCurrentMessage,
    toggleWebChatTools,
    cancelWebChatTools,
    handleChatConfigChange,
  };
}
