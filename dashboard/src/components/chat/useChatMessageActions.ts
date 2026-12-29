import { computed, nextTick, reactive, ref, watch, type Ref } from 'vue';
import { isAxiosError } from 'axios';
import { chatApi } from '@/api/v1';
import type { RegenerateModelSelection } from '@/components/chat/RegenerateMenu.vue';
import { messageBlocks as buildMessageBlocks } from '@/composables/useMessages';
import type { ContinueEditedMessageOptions } from '@/composables/messagesTypes';
import type { ChatRecord, ChatThread, MessagePart } from '@/domain/chat';
import type { ConfirmDialogHandler } from '@/utils/confirmDialog';
import { askForConfirmation } from '@/utils/confirmDialog';
import { truncate } from '@/utils/text';
import type { useToast } from '@/utils/toast';

interface ChatMessageActionsOptions {
  currentSessionId: Ref<string>;
  activeMessages: Ref<ChatRecord[]>;
  messagesContainer: Ref<HTMLElement | null>;
  isUserMessage: (message: ChatRecord) => boolean;
  messageParts: (message: ChatRecord) => MessagePart[];
  editMessage: (
    sessionId: string,
    record: ChatRecord,
    editedText: string,
  ) => Promise<{ needsRegenerate: boolean; truncatedAfterMessage?: boolean }>;
  continueEditedMessage: (options: ContinueEditedMessageOptions) => void;
  regenerateMessage: (
    sessionId: string,
    botRecord: ChatRecord,
    selectedProvider?: string,
    selectedModel?: string,
    enableStreaming?: boolean,
    enableReasoning?: boolean,
  ) => Promise<void>;
  enableStreaming: Ref<boolean>;
  enableReasoning: Ref<boolean>;
  getSelectedProviderSelection: () => { providerId: string; modelName: string };
  writeSessionProviderSelection: (
    sessionId: string,
    selection: { providerId?: string; modelName?: string } | null,
  ) => void;
  scrollToBottom: () => void;
  toast: ReturnType<typeof useToast>;
  confirmDialog: ConfirmDialogHandler | undefined;
  tm: (key: string, params?: Record<string, string | number>) => string;
}

/** Manage message editing, regeneration, threads, reasoning, refs, and panels. */
export function useChatMessageActions(options: ChatMessageActionsOptions) {
  const messageEditDraft = ref('');
  const editingMessage = ref<ChatRecord | null>(null);
  const savingMessageEdit = ref(false);
  const threadPanelOpen = ref(false);
  const activeThread = ref<ChatThread | null>(null);
  const reasoningPanelOpen = ref(false);
  const activeReasoningTarget = ref<{
    message: ChatRecord;
    blockIndex: number;
  } | null>(null);
  const deletingThread = ref(false);
  const refsSidebarOpen = ref(false);
  const selectedRefs = ref<Record<string, unknown> | undefined>(undefined);
  const threadSelection = reactive<{
    visible: boolean;
    left: number;
    top: number;
    message: ChatRecord | null;
    selectedText: string;
  }>({
    visible: false,
    left: 0,
    top: 0,
    message: null,
    selectedText: '',
  });

  const activeReasoningParts = computed<MessagePart[]>(() => {
    if (!activeReasoningTarget.value) return [];
    const blocks = buildMessageBlocks(
      activeReasoningTarget.value.message.content || {
        type: 'bot',
        message: [],
      },
    );
    const block = blocks[activeReasoningTarget.value.blockIndex];
    return block?.kind === 'thinking' ? block.parts : [];
  });

  watch(reasoningPanelOpen, (open) => {
    if (!open) {
      activeReasoningTarget.value = null;
    }
  });

  function plainTextFromMessage(message: ChatRecord) {
    return options
      .messageParts(message)
      .filter((part) => part.type === 'plain' && part.text)
      .map((part) => part.text)
      .join('\n');
  }

  function replyPreview(messageId?: string | number, fallback?: string) {
    if (fallback) return truncate(fallback, 80);
    const found = options.activeMessages.value.find(
      (message) => String(message.id) === String(messageId),
    );
    const text = found ? plainTextFromMessage(found) : '';
    return text ? truncate(text, 80) : options.tm('reply.replyTo');
  }

  function scrollToMessage(messageId?: string | number | null) {
    if (!messageId) return;
    const index = options.activeMessages.value.findIndex(
      (message) => String(message.id) === String(messageId),
    );
    if (index < 0) return;
    const rows =
      options.messagesContainer.value?.querySelectorAll('.message-row');
    rows?.[index]?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }

  function openMessageEdit(message: ChatRecord) {
    messageEditDraft.value = plainTextFromMessage(message);
    editingMessage.value = message;
    void nextTick(() => {
      scrollToMessage(message.id);
    });
  }

  function cancelMessageEdit() {
    editingMessage.value = null;
    messageEditDraft.value = '';
  }

  async function saveMessageEdit() {
    if (!options.currentSessionId.value || !editingMessage.value) return;
    const sessionId = options.currentSessionId.value;
    const target = editingMessage.value;
    savingMessageEdit.value = true;
    try {
      const result = await options.editMessage(
        sessionId,
        target,
        messageEditDraft.value,
      );
      if (
        options.currentSessionId.value !== sessionId ||
        !options.activeMessages.value.includes(target)
      ) {
        cancelMessageEdit();
        return;
      }
      cancelMessageEdit();

      if (result.needsRegenerate && result.truncatedAfterMessage) {
        const selection = options.getSelectedProviderSelection();
        options.continueEditedMessage({
          sessionId,
          sourceRecord: target,
          enableStreaming: options.enableStreaming.value,
          enableReasoning: options.enableReasoning.value,
          selectedProvider: selection?.providerId || '',
          selectedModel: selection?.modelName || '',
        });
        options.scrollToBottom();
      } else if (result.needsRegenerate) {
        const index = options.activeMessages.value.findIndex(
          (message) => String(message.id) === String(target.id),
        );
        const nextBot = options.activeMessages.value
          .slice(index + 1)
          .find((message) => !options.isUserMessage(message));
        if (nextBot) {
          await handleRegenerateMessage(nextBot);
        }
      }
    } catch (error) {
      console.error('Failed to edit message:', error);
    } finally {
      savingMessageEdit.value = false;
    }
  }

  /** Regenerate a bot message with the selected or restored provider. */
  async function handleRegenerateMessage(
    message: ChatRecord,
    selection?: RegenerateModelSelection,
  ) {
    if (!options.currentSessionId.value || options.isUserMessage(message))
      return;
    const resolvedSelection =
      selection ?? options.getSelectedProviderSelection();
    options.writeSessionProviderSelection(
      options.currentSessionId.value,
      resolvedSelection,
    );
    message.threads = [];
    await options.regenerateMessage(
      options.currentSessionId.value,
      message,
      resolvedSelection?.providerId || '',
      resolvedSelection?.modelName || '',
      options.enableStreaming.value,
      options.enableReasoning.value,
    );
  }

  function handleBotTextSelection(event: MouseEvent, message: ChatRecord) {
    if (
      message.id === null ||
      message.id === undefined ||
      String(message.id).startsWith('local-')
    )
      return;
    const container = event.currentTarget as HTMLElement | null;
    window.setTimeout(() => {
      const selection = window.getSelection();
      const selectedText = selection?.toString().trim() || '';
      if (!selection || !selectedText) {
        threadSelection.visible = false;
        return;
      }
      if (
        !container ||
        !container.contains(selection.anchorNode) ||
        !container.contains(selection.focusNode)
      ) {
        threadSelection.visible = false;
        return;
      }
      const range = selection.getRangeAt(0);
      const rect = range.getBoundingClientRect();
      threadSelection.message = message;
      threadSelection.selectedText = selectedText;
      threadSelection.left = Math.min(
        window.innerWidth - 180,
        Math.max(12, rect.left + rect.width / 2 - 70),
      );
      threadSelection.top = Math.max(12, rect.top - 42);
      threadSelection.visible = true;
    }, 0);
  }

  async function createThreadFromSelection() {
    const message = threadSelection.message;
    if (
      !options.currentSessionId.value ||
      !message?.id ||
      !threadSelection.selectedText
    )
      return;
    try {
      const response = await chatApi.createThread({
        session_id: options.currentSessionId.value,
        parent_message_id: message.id,
        selected_text: threadSelection.selectedText,
      });
      if (response.data?.status !== 'ok') {
        options.toast.error(
          response.data?.message || options.tm('thread.createFailed'),
        );
        return;
      }
      const thread = response.data?.data as ChatThread | undefined;
      if (!thread) {
        options.toast.error(options.tm('thread.createFailed'));
        return;
      }
      message.threads = message.threads || [];
      if (
        !message.threads.some((item) => item.thread_id === thread.thread_id)
      ) {
        message.threads.push(thread);
      }
      openThreadPanel(thread);
      window.getSelection()?.removeAllRanges();
    } catch (error) {
      options.toast.error(
        isAxiosError(error)
          ? error.response?.data?.message || error.message
          : options.tm('thread.createFailed'),
      );
      console.error('Failed to create thread:', error);
    } finally {
      threadSelection.visible = false;
    }
  }

  function openThreadPanel(thread: ChatThread) {
    reasoningPanelOpen.value = false;
    activeReasoningTarget.value = null;
    refsSidebarOpen.value = false;
    activeThread.value = thread;
    threadPanelOpen.value = true;
  }

  function openRefsSidebar(refs: unknown) {
    threadPanelOpen.value = false;
    activeThread.value = null;
    reasoningPanelOpen.value = false;
    activeReasoningTarget.value = null;
    selectedRefs.value =
      refs && typeof refs === 'object'
        ? (refs as Record<string, unknown>)
        : undefined;
    refsSidebarOpen.value = true;
  }

  function openReasoningPanel(payload: {
    message: ChatRecord;
    blockIndex: number;
  }) {
    threadPanelOpen.value = false;
    activeThread.value = null;
    refsSidebarOpen.value = false;
    selectedRefs.value = undefined;
    activeReasoningTarget.value = payload;
    reasoningPanelOpen.value = true;
  }

  async function deleteThread(thread: ChatThread) {
    if (deletingThread.value) return;
    if (
      !(await askForConfirmation(
        options.tm('thread.confirmDelete'),
        options.confirmDialog,
      ))
    )
      return;
    deletingThread.value = true;
    try {
      await chatApi.deleteThread(thread.thread_id);
      removeThreadFromMessages(thread.thread_id);
      if (activeThread.value?.thread_id === thread.thread_id) {
        threadPanelOpen.value = false;
        activeThread.value = null;
      }
    } catch (error) {
      console.error('Failed to delete thread:', error);
    } finally {
      deletingThread.value = false;
    }
  }

  function removeThreadFromMessages(threadId: string) {
    for (const message of options.activeMessages.value) {
      if (!message.threads?.length) continue;
      message.threads = message.threads.filter(
        (thread) => thread.thread_id !== threadId,
      );
    }
  }

  function closeSecondaryPanels() {
    threadSelection.visible = false;
    threadPanelOpen.value = false;
    activeThread.value = null;
    reasoningPanelOpen.value = false;
    activeReasoningTarget.value = null;
    refsSidebarOpen.value = false;
    selectedRefs.value = undefined;
  }

  function hideThreadSelection() {
    threadSelection.visible = false;
  }

  return {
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
    hideThreadSelection,
  };
}
