import { computed, nextTick, ref, type Ref } from 'vue';
import type { HistoryPaginationState } from '@/composables/messagesTypes';
import type { ChatRecord } from '@/domain/chat';

interface ChatScrollOptions {
  currentSessionId: Ref<string>;
  activeMessages: Ref<ChatRecord[]>;
  loadingMessages: Ref<boolean>;
  paginationBySession: Map<string, HistoryPaginationState>;
  loadEarlierMessages: (sessionId: string) => Promise<void>;
  loadSessionMessages: (
    sessionId: string,
    resumeRuns?: boolean,
    showLoading?: boolean,
    preserveLoadedPages?: boolean,
  ) => Promise<boolean>;
  hideThreadSelection: () => void;
}

const LOAD_EARLIER_SCROLL_THRESHOLD = 120;

/** Manage message scroll anchoring, bottom sticky scroll, and history paging. */
export function useChatScroll(options: ChatScrollOptions) {
  const messagesContainer = ref<HTMLElement | null>(null);
  const shouldStickToBottom = ref(true);
  const suppressAutoScroll = ref(false);
  let autoScrollFrame: number | null = null;

  const activeSessionPagination = computed<HistoryPaginationState | undefined>(
    () =>
      options.currentSessionId.value
        ? options.paginationBySession.get(options.currentSessionId.value)
        : undefined,
  );

  const showScrollToBottom = computed(
    () =>
      !shouldStickToBottom.value &&
      options.activeMessages.value.length > 0 &&
      !options.loadingMessages.value,
  );

  function maybeLoadEarlierOnScroll(container: HTMLElement) {
    const sessionId = options.currentSessionId.value;
    const pagination = activeSessionPagination.value;
    if (!sessionId || !pagination) return;
    if (!pagination.has_more || pagination.loading || pagination.error) return;
    if (container.scrollHeight <= container.clientHeight) return;
    if (container.scrollTop > LOAD_EARLIER_SCROLL_THRESHOLD) return;
    void loadEarlierWithAnchor();
  }

  async function loadEarlierWithAnchor() {
    const sessionId = options.currentSessionId.value;
    if (!sessionId || activeSessionPagination.value?.loading) return;
    const container = messagesContainer.value;
    const firstMessage = options.activeMessages.value[0];
    const firstId =
      firstMessage?.id === undefined || firstMessage?.id === null
        ? ''
        : String(firstMessage.id);
    const beforeScrollTop = Math.max(0, container?.scrollTop || 0);
    const beforeTop = firstId
      ? container
          ?.querySelector<HTMLElement>(
            `[data-message-id="${CSS.escape(firstId)}"]`,
          )
          ?.getBoundingClientRect().top
      : undefined;
    suppressAutoScroll.value = true;
    try {
      await options.loadEarlierMessages(sessionId);
      if (options.currentSessionId.value !== sessionId) return;
      await nextTick();
      if (beforeTop === undefined || !container || !firstId) return;
      const row = container.querySelector<HTMLElement>(
        `[data-message-id="${CSS.escape(firstId)}"]`,
      );
      if (row) {
        const currentScrollTop = Math.max(0, container.scrollTop);
        const userScrollDelta = currentScrollTop - beforeScrollTop;
        container.scrollTop +=
          row.getBoundingClientRect().top - beforeTop + userScrollDelta;
      }
    } finally {
      suppressAutoScroll.value = false;
    }
  }

  async function retryCurrentSessionLoad() {
    const sessionId = options.currentSessionId.value;
    if (!sessionId || activeSessionPagination.value?.loading) return;
    if (
      options.activeMessages.value.length &&
      activeSessionPagination.value?.has_more
    ) {
      await loadEarlierWithAnchor();
      return;
    }
    await options.loadSessionMessages(sessionId, true, true);
  }

  function handleMessagesScroll() {
    options.hideThreadSelection();
    const container = messagesContainer.value;
    if (!container) return;
    const distance =
      container.scrollHeight - container.scrollTop - container.clientHeight;
    shouldStickToBottom.value = distance < 80;
    maybeLoadEarlierOnScroll(container);
  }

  function scrollToBottom() {
    // Coalesce stream, mutation, and resize notifications into one scroll per frame.
    if (autoScrollFrame !== null) return;
    autoScrollFrame = window.requestAnimationFrame(() => {
      autoScrollFrame = null;
      const container = messagesContainer.value;
      if (!container || suppressAutoScroll.value) return;
      container.scrollTop = container.scrollHeight;
      shouldStickToBottom.value = true;
    });
  }

  function autoScrollOnMessagesChanged() {
    if (!suppressAutoScroll.value && shouldStickToBottom.value) {
      scrollToBottom();
    }
  }

  function cleanupScroll() {
    if (autoScrollFrame !== null) {
      window.cancelAnimationFrame(autoScrollFrame);
      autoScrollFrame = null;
    }
  }

  return {
    messagesContainer,
    shouldStickToBottom,
    activeSessionPagination,
    showScrollToBottom,
    handleMessagesScroll,
    retryCurrentSessionLoad,
    scrollToBottom,
    autoScrollOnMessagesChanged,
    cleanupScroll,
  };
}
