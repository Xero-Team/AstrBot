import { ref, watch, type Ref } from 'vue';
import { readStoredValue } from '@/components/chat/chatHelpers';
import { readChatDraft, writeChatDraft } from '@/utils/chatDraftStorage';

const DRAFT_SAVE_DELAY_MS = 300;

interface UseChatDraftOptions {
  currentSessionId: Ref<string>;
}

/** Persist the composer draft for the active chat session. */
export function useChatDraft(options: UseChatDraftOptions) {
  const draftOwner = readStoredValue('user');
  const draft = ref(readChatDraft(draftOwner, options.currentSessionId.value));
  let activeDraftSessionId = options.currentSessionId.value;
  let draftSaveTimer: number | null = null;

  function flushDraft() {
    if (draftSaveTimer !== null) {
      window.clearTimeout(draftSaveTimer);
      draftSaveTimer = null;
    }
    writeChatDraft(draftOwner, activeDraftSessionId, draft.value);
  }

  function getDraftSessionId() {
    return activeDraftSessionId;
  }

  function clearDraftAfterSend(draftSessionId: string) {
    if (draftSaveTimer !== null) {
      window.clearTimeout(draftSaveTimer);
      draftSaveTimer = null;
    }
    writeChatDraft(draftOwner, draftSessionId, '');
    writeChatDraft(draftOwner, activeDraftSessionId, '');
    draft.value = '';
  }

  function clearSessionDraft(sessionId: string) {
    writeChatDraft(draftOwner, sessionId, '');
  }

  watch(draft, (value) => {
    if (draftSaveTimer !== null) window.clearTimeout(draftSaveTimer);
    const sessionId = activeDraftSessionId;
    draftSaveTimer = window.setTimeout(() => {
      writeChatDraft(draftOwner, sessionId, value);
      draftSaveTimer = null;
    }, DRAFT_SAVE_DELAY_MS);
  });

  watch(options.currentSessionId, (sessionId) => {
    flushDraft();
    activeDraftSessionId = sessionId;
    draft.value = readChatDraft(draftOwner, sessionId);
  });

  return {
    draft,
    flushDraft,
    getDraftSessionId,
    clearDraftAfterSend,
    clearSessionDraft,
  };
}
