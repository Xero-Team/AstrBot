import { computed, onBeforeUnmount, provide, reactive, ref } from 'vue';
import { chatApi, fileApi } from '@/api/v1';
import { fetchWithAuth } from '@/api/http';
import { useI18n } from '@/i18n/composables';
import type { Session } from '@/composables/useSessions';
import type {
  BranchGroup,
  ChatContent,
  ChatRecord,
  ChatSessionProject,
  HistoryRecord,
  MessagePart,
} from '@/domain/chat';
import { webchatProtocols } from '@/utils/webchatProtocol';
import { streamViewAction, viewActionKey } from '@/utils/chatViews';
import { buildChatRequestFlags } from './chatRequestFlags';
import { createStreamPayloadHandlers } from './chatStreamPayload';
import { readSseStream } from './chatStreamReader';
import {
  cloneContentWithEditedText,
  extractReasoningText,
  isUserMessage,
  messageContent,
  messageParts,
  normalizeMessageParts,
  normalizeSessionProject,
  partToPayload,
  stripUploadOnlyFields,
} from './messageContent';
import {
  attachThreads,
  mergeHistoryRecords,
  normalizeBranchGroup,
} from './messageHistory';
import { appendError, isRecord } from './messageRecordMutations';
import type {
  ActiveChatRun,
  ActiveConnection,
  ContinueEditedMessageOptions,
  CreateLocalExchangeOptions,
  HistoryPaginationState,
  ResumeStreamOptions,
  SendButtonInteractionOptions,
  SendMessageStreamOptions,
  UseMessagesOptions,
} from './messagesTypes';

export type { HistoryPaginationState, TransportMode } from './messagesTypes';
export {
  displayParts,
  extractReasoningText,
  messageBlocks,
  normalizeMessageParts,
  reasoningActivityCounts,
  reasoningActivityTitle,
  thinkingParts,
} from './messageContent';
export { mergeHistoryRecords } from './messageHistory';
export {
  appendCompletePlainSuffix,
  appendError,
  appendPlain,
  appendReasoningPart,
  endPlainSegment,
  finishToolCall,
  hasPlainText,
  markMessageStarted,
  parseJsonSafe,
  payloadText,
  upsertToolCall,
} from './messageRecordMutations';

class ChatStreamRejectedError extends Error {}

/**
 * Local placeholder exchange whose connection ended before the server reply
 * could be confirmed. Reconciliation only drops a placeholder once a persisted
 * record is bound to the same turn checkpoint or run.
 */
interface PendingLocalTurn {
  runId?: string;
  userRecord?: ChatRecord;
  botRecord?: ChatRecord;
  /** Persisted record ids that already existed when the turn was tracked. */
  baselineRecordIds?: Set<string>;
  /** Regenerated row and the fingerprint of the exact row it replaced. */
  replacedRecordId?: string;
  replacedRecordFingerprint?: string;
}

const WEBSOCKET_RECOVERY_DELAYS_MS = [250, 500, 1000];

/** Manage request-scoped chat messages, history pages, and live transports. */
export function useMessages(options: UseMessagesOptions) {
  const { locale } = useI18n();
  const loadingMessagesState = ref(false);
  const sending = ref(false);
  const messagesBySession = reactive(new Map<string, ChatRecord[]>());
  const loadedSessions = reactive(new Map<string, boolean>());
  const paginationBySession = reactive(
    new Map<string, HistoryPaginationState>(),
  );
  const activeConnections = reactive<Record<string, ActiveConnection>>({});
  const chatWebSockets = new Map<string, WebSocket>();
  const closingChatWebSockets = new WeakSet<WebSocket>();
  const disconnectedSessions = new Set<string>();
  const pendingTurns = new Map<string, PendingLocalTurn[]>();
  const resumeRunsInFlight = new Map<string, Promise<void>>();
  const pendingRecoveryTimers = new Set<() => void>();
  let disposed = false;
  const deferredBotAnchors = new WeakMap<ChatRecord, ChatRecord>();
  const attachmentBlobCache = new Map<string, Promise<string>>();
  const sessionLoadEpochs = reactive(new Map<string, number>());
  const loadingSessionId = ref<string | null>(null);
  const sessionProjects = reactive(
    new Map<string, ChatSessionProject | null>(),
  );
  // Session metadata returned with a session load, used to keep an opened
  // session visible in the sidebar before its paginated page is fetched.
  const sessionDetails = reactive(new Map<string, Session>());

  const branchSelection = reactive(new Map<string, number>());
  const branchLabels = reactive(new Map<string, string[]>());

  const activeMessages = computed(() => {
    const sessionId = options.currentSessionId.value;
    if (!sessionId) return [];
    const records = messagesBySession.get(sessionId) || [];
    return records.filter((record) => {
      const group = record.branchGroup;
      if (!group) return true;
      const selected = branchSelection.get(group.group_id) ?? 0;
      return group.index === selected;
    });
  });
  const loadingMessages = computed(
    () =>
      loadingMessagesState.value &&
      loadingSessionId.value === options.currentSessionId.value,
  );

  const { processStreamPayload, ensureBotRecordVisible } =
    createStreamPayloadHandlers({
      activeConnections,
      getRecords: (sessionId) => messagesBySession.get(sessionId) || [],
      resolvePartMedia,
      resolveRecordMedia,
      normalizeHistoryRecord,
      clearWebChatStepUpTokens,
    });

  provide(viewActionKey, (viewId, input, signal) => {
    const sessionId = options.currentSessionId.value;
    if (!sessionId) {
      return Promise.reject(new Error('No active chat session.'));
    }
    if (!messagesBySession.get(sessionId)) {
      messagesBySession.set(sessionId, []);
    }
    const messageId = input.interaction_id;
    const botRecord = reactive<ChatRecord>({
      id: `local-view-${messageId}`,
      created_at: new Date().toISOString(),
      content: { type: 'bot', message: [], reasoning: '', isLoading: true },
    });
    const connection: ActiveConnection = {
      sessionId,
      messageId,
      transport: 'sse',
      botRecord,
      botVisible: false,
    };
    let messageSaved = false;
    return streamViewAction(
      viewId,
      input,
      (payload) => {
        if (payload.type === 'run_started') {
          const data = isRecord(payload.data) ? payload.data : {};
          connection.runId =
            typeof data.run_id === 'string'
              ? data.run_id
              : connection.messageId;
          return;
        }
        if (payload.type === 'message_saved') messageSaved = true;
        processStreamPayload(botRecord, payload, undefined, connection);
        if (connection.botVisible) {
          activeConnections[messageId] = connection;
          options.onStreamUpdate?.(sessionId);
        }
      },
      () => {
        delete activeConnections[messageId];
        if (messageSaved) void options.onSessionsChanged?.();
      },
      signal,
    );
  });

  onBeforeUnmount(() => {
    disposed = true;
    for (const cancel of [...pendingRecoveryTimers]) cancel();
    cleanupConnections();
    for (const promise of attachmentBlobCache.values()) {
      promise
        .then((url) => void URL.revokeObjectURL(url))
        .catch(() => undefined);
    }
    attachmentBlobCache.clear();
  });

  function isSessionRunning(sessionId: string) {
    return Object.values(activeConnections).some(
      (connection) => connection.sessionId === sessionId,
    );
  }

  function isMessageStreaming(msg: ChatRecord, _msgIndex: number) {
    const sessionId = options.currentSessionId.value;
    if (!sessionId || isUserMessage(msg)) return false;
    return Object.values(activeConnections).some(
      (connection) =>
        connection.sessionId === sessionId &&
        connection.botVisible !== false &&
        (connection.botRecord === msg ||
          (connection.botRecord?.id !== null &&
            connection.botRecord?.id !== undefined &&
            String(connection.botRecord.id) === String(msg.id))),
    );
  }

  async function resolvePartMedia(part: MessagePart): Promise<void> {
    if (part.embedded_url) return;
    let url: string;
    let cacheKey: string;
    const storedFilename =
      typeof part.stored_filename === 'string' ? part.stored_filename : '';
    const lookupFilename = storedFilename || part.filename || '';
    if (part.attachment_id) {
      cacheKey = `att:${part.attachment_id}`;
      url = fileApi.contentUrl(part.attachment_id);
    } else if (lookupFilename) {
      cacheKey = `file:${lookupFilename}`;
      url = '';
    } else {
      return;
    }
    let promise = attachmentBlobCache.get(cacheKey);
    if (!promise) {
      if (!part.attachment_id && lookupFilename) {
        promise = fileApi
          .getByName(lookupFilename)
          .then((resp) => URL.createObjectURL(resp.data));
      } else {
        promise = fetchWithAuth(url).then(async (resp) => {
          if (!resp.ok) throw new Error(`Media request failed: ${resp.status}`);
          return URL.createObjectURL(await resp.blob());
        });
      }
      attachmentBlobCache.set(cacheKey, promise);
    }
    try {
      part.embedded_url = await promise;
    } catch (e) {
      attachmentBlobCache.delete(cacheKey);
      console.error('Failed to resolve media:', cacheKey, e);
    }
  }

  async function resolveRecordMedia(records: ChatRecord[]) {
    const mediaTypes = ['image', 'record', 'video'];
    const tasks: Promise<void>[] = [];
    for (const record of records) {
      for (const part of record.content?.message || []) {
        if (
          mediaTypes.includes(part.type) &&
          !part.embedded_url &&
          (part.attachment_id || part.stored_filename || part.filename)
        ) {
          tasks.push(resolvePartMedia(part));
        }
      }
    }
    await Promise.all(tasks);
  }

  function commitLoadedSession(
    sessionId: string,
    records: ChatRecord[],
    payload: Record<string, unknown>,
    preserveLoadedPages: boolean,
  ) {
    const previousPagination = paginationBySession.get(sessionId);
    const existing = messagesBySession.get(sessionId) || [];
    if (preserveLoadedPages && existing.length) {
      const merged = mergeHistoryRecords(existing, records);
      messagesBySession.set(sessionId, merged);
      const total =
        Number(payload.total) || previousPagination?.total || merged.length;
      const pageSize =
        Number(payload.page_size) || previousPagination?.page_size || 50;
      paginationBySession.set(sessionId, {
        page: Math.max(1, previousPagination?.page || 1),
        page_size: pageSize,
        total,
        has_more: merged.length < total,
        loading: false,
        error: undefined,
      });
      return;
    }
    messagesBySession.set(sessionId, records);
    paginationBySession.set(sessionId, {
      page: Number(payload.page) || 1,
      page_size: Number(payload.page_size) || 50,
      total: Number(payload.total) || records.length,
      has_more: Boolean(payload.has_more),
      loading: false,
    });
  }

  function recordSessionLoadError(sessionId: string, error: unknown) {
    console.error('Failed to load session messages:', error);
    const existing = messagesBySession.get(sessionId) || [];
    messagesBySession.set(sessionId, existing);
    const previousPagination = paginationBySession.get(sessionId);
    paginationBySession.set(sessionId, {
      page: previousPagination?.page || 1,
      page_size: previousPagination?.page_size || 50,
      total: previousPagination?.total || existing.length,
      has_more: previousPagination?.has_more || false,
      loading: false,
      error: String((error as Error)?.message || error),
    });
  }

  async function loadSessionMessages(
    sessionId: string,
    resumeRuns = true,
    showLoading = true,
    preserveLoadedPages = false,
  ): Promise<boolean> {
    if (!sessionId || disposed) return false;
    if (showLoading) {
      loadingMessagesState.value = true;
      loadingSessionId.value = sessionId;
    }
    const epoch = (sessionLoadEpochs.get(sessionId) || 0) + 1;
    sessionLoadEpochs.set(sessionId, epoch);
    try {
      const response = await chatApi.getSession(sessionId, {
        page: 1,
        page_size: 50,
      });
      const status = response.data?.status;
      if (status && status !== 'ok') {
        throw new Error(
          response.data?.message || 'Failed to load session messages',
        );
      }
      const payload = response.data?.data || {};
      const history = payload.history || [];
      const records: ChatRecord[] = history.map((record) =>
        normalizeHistoryRecord(record),
      );
      attachThreads(records, payload.threads || []);
      await resolveRecordMedia(records);
      if (sessionLoadEpochs.get(sessionId) !== epoch) return false;
      commitLoadedSession(sessionId, records, payload, preserveLoadedPages);
      sessionProjects.set(sessionId, normalizeSessionProject(payload.project));
      const sessionMeta = payload.session;
      if (sessionMeta?.session_id === sessionId) {
        sessionDetails.set(sessionId, sessionMeta);
      }
      loadedSessions.set(sessionId, true);
      if (resumeRuns && Array.isArray(payload.active_runs)) {
        await restoreNextActiveRun(sessionId, payload.active_runs);
      }
      return true;
    } catch (error) {
      if (sessionLoadEpochs.get(sessionId) !== epoch) return false;
      recordSessionLoadError(sessionId, error);
      return false;
    } finally {
      if (
        showLoading &&
        sessionLoadEpochs.get(sessionId) === epoch &&
        loadingSessionId.value === sessionId
      ) {
        loadingMessagesState.value = false;
        loadingSessionId.value = null;
      }
    }
  }

  async function loadEarlierMessages(sessionId: string) {
    if (!sessionId) return;
    const state = paginationBySession.get(sessionId);
    if (!state || !state.has_more || state.loading) return;
    const epoch = sessionLoadEpochs.get(sessionId) || 0;
    const nextPage = state.page + 1;
    state.loading = true;
    state.error = undefined;
    try {
      const response = await chatApi.getSession(sessionId, {
        page: nextPage,
        page_size: state.page_size,
      });
      if (sessionLoadEpochs.get(sessionId) !== epoch) return;
      const status = response.data?.status;
      if (status && status !== 'ok') {
        throw new Error(
          response.data?.message || 'Failed to load earlier messages',
        );
      }
      const payload = response.data?.data || {};
      const records = (payload.history || []).map(normalizeHistoryRecord);
      attachThreads(records, payload.threads || []);
      await resolveRecordMedia(records);
      if (sessionLoadEpochs.get(sessionId) !== epoch) return;
      const existing = messagesBySession.get(sessionId) || [];
      const merged = mergeHistoryRecords(existing, records);
      messagesBySession.set(sessionId, merged);
      state.page = Number(payload.page) || nextPage;
      state.total = Number(payload.total) || state.total;
      state.has_more = merged.length < state.total && records.length > 0;
    } catch (error) {
      if (sessionLoadEpochs.get(sessionId) !== epoch) return;
      state.error = String((error as Error)?.message || error);
      console.error('Failed to load earlier session messages:', error);
    } finally {
      if (sessionLoadEpochs.get(sessionId) === epoch) state.loading = false;
    }
  }

  async function restoreNextActiveRun(
    sessionId: string,
    activeRuns: ActiveChatRun[],
  ) {
    const run = activeRuns[0];
    if (!run?.run_id || isSessionRunning(sessionId)) return;

    // Only the first active run is restored below, so keep placeholders that
    // belong to the other concurrent runs pending.
    const pendingTurn = (pendingTurns.get(sessionId) || []).find(
      (turn) => turn.runId === run.run_id,
    );
    const pendingBranch =
      pendingTurn?.botRecord?.branchGroup ||
      pendingTurn?.userRecord?.branchGroup;
    reconcilePendingTurns(sessionId, new Set([run.run_id]));
    const remainingTurn = (pendingTurns.get(sessionId) || []).find(
      (turn) => turn.runId === run.run_id,
    );

    const checkpointId = run.llm_checkpoint_id || null;
    const records = (messagesBySession.get(sessionId) || []).filter(
      (record) => {
        return !(
          messageContent(record).type === 'bot' &&
          ((checkpointId && record.llm_checkpoint_id === checkpointId) ||
            String(record.id) === `active-run-${run.run_id}`)
        );
      },
    );
    const botRecord = normalizeHistoryRecord({
      id: `active-run-${run.run_id}`,
      content: run.content || { type: 'bot', message: [] },
      llm_checkpoint_id: checkpointId,
      created_at: new Date().toISOString(),
    });
    if (!botRecord.branchGroup && pendingBranch) {
      botRecord.branchGroup = pendingBranch;
      registerBranchLabel(pendingBranch);
    }
    botRecord.content.isLoading = botRecord.content.message.length === 0;
    records.push(botRecord);
    messagesBySession.set(sessionId, records);
    const restoredRecords = messagesBySession.get(sessionId) || records;
    const reactiveBotRecord = restoredRecords[restoredRecords.length - 1];
    await resolveRecordMedia([reactiveBotRecord]);
    startResumeStream(sessionId, run.run_id, reactiveBotRecord, {
      userRecord: remainingTurn?.userRecord,
    });
  }

  function createLocalExchange({
    sessionId,
    messageId,
    parts,
  }: CreateLocalExchangeOptions) {
    loadedSessions.set(sessionId, true);
    if (!messagesBySession.get(sessionId)) {
      messagesBySession.set(sessionId, []);
    }

    const userRecord = reactive<ChatRecord>({
      id: `local-user-${messageId}`,
      created_at: new Date().toISOString(),
      content: {
        type: 'user',
        message: parts.map(stripUploadOnlyFields),
      },
    });

    const botRecord = reactive<ChatRecord>({
      id: `local-bot-${messageId}`,
      created_at: new Date().toISOString(),
      content: {
        type: 'bot',
        message: [],
        reasoning: '',
        isLoading: true,
      },
    });

    const sessionMessages = messagesBySession.get(sessionId) || [];
    if (isSessionRunning(sessionId)) {
      const activeBotConnections = Object.values(activeConnections).filter(
        (connection) =>
          connection.sessionId === sessionId &&
          connection.botVisible !== false &&
          connection.botRecord &&
          sessionMessages.includes(connection.botRecord),
      );
      const activeBotRecord =
        activeBotConnections[activeBotConnections.length - 1]?.botRecord;
      if (activeBotRecord) {
        const activeBotIndex = sessionMessages.indexOf(activeBotRecord);
        sessionMessages.splice(activeBotIndex, 0, userRecord);
        deferredBotAnchors.set(botRecord, activeBotRecord);
      } else {
        sessionMessages.push(userRecord);
      }
    } else {
      sessionMessages.push(userRecord, botRecord);
    }

    return {
      userRecord,
      botRecord,
    };
  }

  /** Create and append a branch bot record for one model of a parallel turn. */
  function createLocalBranchRecord(
    sessionId: string,
    messageId: string,
    branch: BranchGroup,
  ): ChatRecord {
    const botRecord = reactive<ChatRecord>({
      id: `local-bot-${messageId}`,
      created_at: new Date().toISOString(),
      content: {
        type: 'bot',
        message: [],
        reasoning: '',
        isLoading: true,
      },
      branchGroup: branch,
    });
    const sessionMessages = messagesBySession.get(sessionId) || [];
    sessionMessages.push(botRecord);
    messagesBySession.set(sessionId, sessionMessages);
    registerBranchLabel(branch);
    return botRecord;
  }

  function setBranchSelection(groupId: string, index: number) {
    branchSelection.set(groupId, index);
  }

  function sendMessageStream({
    sessionId,
    messageId,
    parts,
    transport,
    enableStreaming = true,
    enableReasoning = true,
    selectedProvider = '',
    selectedModel = '',
    botRecord,
    userRecord,
    skipUserHistory = false,
    llmCheckpointId = null,
    branch,
  }: SendMessageStreamOptions) {
    // Step-up credentials are one-time per action.  Take the in-memory bundle
    // at run creation so a later chat cannot replay an already consumed proof.
    const stepUpTokens = takeWebChatStepUpTokens();
    if (transport === 'websocket' && !branch) {
      startWebSocketStream(
        sessionId,
        messageId,
        parts,
        botRecord,
        userRecord,
        enableStreaming,
        enableReasoning,
        selectedProvider,
        selectedModel,
        stepUpTokens,
      );
      return;
    }
    startSseStream(
      sessionId,
      messageId,
      parts,
      botRecord,
      userRecord,
      enableStreaming,
      enableReasoning,
      selectedProvider,
      selectedModel,
      skipUserHistory,
      llmCheckpointId,
      stepUpTokens,
      branch,
    );
  }

  function takeWebChatStepUpTokens(): Record<string, string> | undefined {
    const tokens = options.webchatStepUpTokens?.value || undefined;
    if (tokens && options.webchatStepUpTokens) {
      options.webchatStepUpTokens.value = null;
    }
    return tokens;
  }

  function sendButtonInteraction({
    sessionId,
    sourceMessageId,
    callbackData,
  }: SendButtonInteractionOptions) {
    if (!sessionId || !callbackData) return;
    const messageId = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;
    if (!messagesBySession.get(sessionId)) {
      messagesBySession.set(sessionId, []);
    }
    const botRecord = reactive<ChatRecord>({
      id: `local-button-bot-${messageId}`,
      created_at: new Date().toISOString(),
      content: {
        type: 'bot',
        message: [],
        reasoning: '',
        isLoading: true,
      },
    });
    startSseStream(
      sessionId,
      messageId,
      [
        {
          type: 'button_interaction',
          callback_data: callbackData,
          source_message_id: sourceMessageId,
        },
      ],
      botRecord,
      undefined,
      true,
      true,
      '',
      '',
      true,
    );
  }

  function clearWebChatStepUpTokens() {
    if (options.webchatStepUpTokens) {
      options.webchatStepUpTokens.value = null;
    }
  }

  async function editMessage(
    sessionId: string,
    record: ChatRecord,
    editedText: string,
  ) {
    if (!sessionId || record.id === undefined || record.id === null) {
      return { needsRegenerate: false };
    }
    const content = cloneContentWithEditedText(record, editedText);
    const response = await chatApi.updateMessage(sessionId, record.id, {
      content: { ...content },
    });
    const payload = response.data?.data || {};
    const updated = payload.message
      ? normalizeHistoryRecord(payload.message)
      : null;
    if (updated) {
      Object.assign(record, updated);
      await resolveRecordMedia([record]);
    }
    if (payload.truncated_after_message) {
      truncateMessagesAfter(sessionId, record);
      const pagination = paginationBySession.get(sessionId);
      if (pagination) {
        pagination.page = 0;
        pagination.error = undefined;
      }
      await loadSessionMessages(sessionId, false, false, true);
    }
    return {
      needsRegenerate: Boolean(payload.needs_regenerate),
      truncatedAfterMessage: Boolean(payload.truncated_after_message),
    };
  }

  function truncateMessagesAfter(sessionId: string, record: ChatRecord) {
    const records = messagesBySession.get(sessionId);
    if (!records?.length || record.id === undefined || record.id === null) {
      return;
    }
    const index = records.findIndex(
      (message) => String(message.id) === String(record.id),
    );
    if (index < 0) return;
    messagesBySession.set(sessionId, records.slice(0, index + 1));
  }

  function continueEditedMessage({
    sessionId,
    sourceRecord,
    enableStreaming = true,
    enableReasoning = true,
    selectedProvider = '',
    selectedModel = '',
  }: ContinueEditedMessageOptions) {
    if (!sessionId) return;
    const parts = messageParts(sourceRecord).map(stripUploadOnlyFields);
    const messageId = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;
    if (!messagesBySession.get(sessionId)) {
      messagesBySession.set(sessionId, []);
    }

    const botRecord: ChatRecord = {
      id: `local-edited-bot-${messageId}`,
      created_at: new Date().toISOString(),
      content: {
        type: 'bot',
        message: [],
        reasoning: '',
        isLoading: true,
      },
    };
    messagesBySession.get(sessionId)?.push(botRecord);

    const stepUpTokens = takeWebChatStepUpTokens();
    startSseStream(
      sessionId,
      messageId,
      parts,
      botRecord,
      undefined,
      enableStreaming,
      enableReasoning,
      selectedProvider,
      selectedModel,
      true,
      sourceRecord.llm_checkpoint_id || null,
      stepUpTokens,
    );
  }

  async function regenerateMessage(
    sessionId: string,
    botRecord: ChatRecord,
    selectedProvider = '',
    selectedModel = '',
    enableStreaming = true,
    enableReasoning = true,
  ) {
    if (!sessionId || botRecord.id === undefined || botRecord.id === null) {
      return;
    }
    const targetMessageId = botRecord.id;
    const replacedRecordFingerprint = persistedRecordFingerprint(botRecord);
    const requestId = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;

    botRecord.id = `local-regenerate-${requestId}`;
    botRecord.created_at = new Date().toISOString();
    botRecord.llm_checkpoint_id = null;
    botRecord.content = {
      type: 'bot',
      message: [],
      reasoning: '',
      isLoading: true,
    };

    const abort = new AbortController();
    const connection: ActiveConnection = {
      sessionId,
      messageId: requestId,
      runId: requestId,
      transport: 'sse',
      abort,
      botRecord,
      botVisible: true,
      replacedRecordId: String(targetMessageId),
      replacedRecordFingerprint,
    };
    activeConnections[connection.messageId] = connection;
    const stepUpTokens = takeWebChatStepUpTokens();

    try {
      const responsePromise = fetchWithAuth(
        chatApi.regenerateMessageUrl(sessionId, targetMessageId),
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({
            request_id: requestId,
            selected_provider: selectedProvider,
            selected_model: selectedModel,
            flags: buildChatRequestFlags(enableStreaming, enableReasoning),
            locale: locale.value,
            _webchat_step_up_tokens: stepUpTokens,
          }),
          signal: abort.signal,
        },
      );
      await consumeSseConnection(sessionId, connection, abort, responsePromise);
    } finally {
      if (activeConnections[connection.messageId]?.abort === abort) {
        delete activeConnections[connection.messageId];
        await options.onSessionsChanged?.();
        // Completing a regenerate can settle another pending turn in the
        // same session, matching the SSE and WebSocket stream completion
        // paths, but only while this connection still owns the session.
        await resumeSessionRun(sessionId);
      }
    }
  }

  async function stopSession(sessionId: string) {
    if (!sessionId) return;
    await chatApi.stopSession(sessionId);
  }

  function cleanupConnections(sessionId?: string) {
    if (sessionId) {
      let disconnected = false;
      Object.values(activeConnections).forEach((connection) => {
        if (connection.sessionId !== sessionId) return;
        // WebSocket runs are bound to their socket: closing it makes the
        // backend cancel the run. Keep the socket alive while the user is
        // away so the reply keeps streaming into its reactive record.
        if (connection.transport === 'websocket') return;
        disconnected = true;
        if (!connection.completed) trackPendingTurn(sessionId, connection);
        connection.abort?.abort();
        delete activeConnections[connection.messageId];
      });
      if (disconnected) disconnectedSessions.add(sessionId);
      return;
    }
    Object.values(activeConnections).forEach((connection) => {
      connection.abort?.abort();
    });
    chatWebSockets.forEach(closeTrackedWebSocket);
    Object.keys(activeConnections).forEach((messageId) => {
      delete activeConnections[messageId];
    });
    chatWebSockets.clear();
    if (options.webchatStepUpTokens) {
      options.webchatStepUpTokens.value = null;
    }
  }

  function normalizeHistoryRecord(record: HistoryRecord): ChatRecord {
    const content = record.content || {};
    const normalizedMessage = normalizeMessageParts(
      content.message || [],
      content.reasoning || '',
    );
    const normalizedContent: ChatContent = {
      type: content.type || (record.sender_id === 'bot' ? 'bot' : 'user'),
      message: normalizedMessage,
      reasoning: extractReasoningText(
        normalizedMessage,
        content.reasoning || '',
      ),
      agentStats: content.agentStats || content.agent_stats,
      refs: content.refs,
    };

    const branchGroup = normalizeBranchGroup(content.branch);
    if (branchGroup) {
      registerBranchLabel(branchGroup);
    }
    return {
      ...record,
      content: normalizedContent,
      ...(branchGroup ? { branchGroup } : {}),
    };
  }

  function registerBranchLabel(group: BranchGroup) {
    const labels = branchLabels.get(group.group_id) || [];
    labels[group.index] =
      group.model || group.provider || `#${group.index + 1}`;
    branchLabels.set(group.group_id, labels);
  }

  async function readSseRejectionMessage(
    response: Response,
    fallback = `SSE connection failed: ${response.status}`,
  ) {
    const contentType = response.headers.get('content-type') || '';
    if (!contentType.includes('application/json')) return fallback;
    const payload = (await response.json().catch(() => null)) as {
      message?: unknown;
    } | null;
    return typeof payload?.message === 'string' && payload.message
      ? payload.message
      : fallback;
  }

  async function consumeSseConnection(
    sessionId: string,
    connection: ActiveConnection,
    abort: AbortController,
    responsePromise: Promise<Response>,
  ) {
    const botRecord = connection.botRecord;
    if (!botRecord) return;
    let receivedEnd = false;
    try {
      const response = await responsePromise;
      if (!response.ok || !response.body) {
        throw new ChatStreamRejectedError(
          await readSseRejectionMessage(response),
        );
      }
      const contentType = response.headers.get('content-type') || '';
      if (!contentType.includes('text/event-stream')) {
        throw new ChatStreamRejectedError(
          await readSseRejectionMessage(response),
        );
      }
      clearWebChatStepUpTokens();
      await readSseStream(response.body, (payload) => {
        if (payload?.type === 'end' || payload?.t === 'end') {
          receivedEnd = true;
        }
        processStreamPayload(
          botRecord,
          payload,
          connection.userRecord,
          connection,
        );
        options.onStreamUpdate?.(sessionId);
      });
      if (!receivedEnd && !abort.signal.aborted) {
        console.error('SSE chat stream closed before completion:', sessionId);
      }
    } catch (error) {
      if (abort.signal.aborted) return;
      if (error instanceof ChatStreamRejectedError) {
        ensureBotRecordVisible(connection);
        appendError(botRecord, error, 'connection_error');
        console.error('SSE chat failed:', error);
        return;
      }
      console.error('SSE chat stream interrupted:', error);
    }
    if (abort.signal.aborted || receivedEnd) return;
    ensureBotRecordVisible(connection);
    startResumeStream(
      sessionId,
      connection.runId || connection.messageId,
      botRecord,
      {
        replacingAbort: abort,
        replacingMessageId: connection.messageId,
        userRecord: connection.userRecord,
        deferredBeforeBot: connection.deferredBeforeBot,
        replacedRecordId: connection.replacedRecordId,
        replacedRecordFingerprint: connection.replacedRecordFingerprint,
      },
    );
  }

  function startSseStream(
    sessionId: string,
    messageId: string,
    parts: MessagePart[],
    botRecord: ChatRecord,
    userRecord: ChatRecord | undefined,
    enableStreaming: boolean,
    enableReasoning: boolean,
    selectedProvider: string,
    selectedModel: string,
    skipUserHistory = false,
    llmCheckpointId: string | null = null,
    stepUpTokens?: Record<string, string>,
    branch?: BranchGroup,
  ) {
    if (llmCheckpointId && !botRecord.llm_checkpoint_id) {
      botRecord.llm_checkpoint_id = llmCheckpointId;
    }
    const abort = new AbortController();
    const connection: ActiveConnection = {
      sessionId,
      messageId,
      transport: 'sse',
      abort,
      botRecord,
      userRecord,
      botVisible:
        messagesBySession.get(sessionId)?.includes(botRecord) ?? false,
      deferredBeforeBot: deferredBotAnchors.get(botRecord),
    };
    activeConnections[messageId] = connection;

    const responsePromise = fetchWithAuth(chatApi.sendStreamUrl(), {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        session_id: sessionId,
        message_id: messageId,
        message: parts.map(partToPayload),
        flags: buildChatRequestFlags(enableStreaming, enableReasoning),
        selected_provider: selectedProvider,
        selected_model: selectedModel,
        locale: locale.value,
        _skip_user_history: skipUserHistory,
        _llm_checkpoint_id: llmCheckpointId || undefined,
        _webchat_step_up_tokens: stepUpTokens,
        _branch: branch || undefined,
      }),
      signal: abort.signal,
    });

    void consumeSseConnection(sessionId, connection, abort, responsePromise)
      .catch((error) => {
        console.error('SSE chat recovery failed:', error);
      })
      .finally(async () => {
        if (activeConnections[messageId]?.abort === abort) {
          delete activeConnections[messageId];
          await options.onSessionsChanged?.();
          // A completed SSE run can leave another turn pending in the same
          // session, so settle it once this connection is no longer active.
          await resumeSessionRun(sessionId);
        }
      });
  }

  function delayWithAbort(ms: number, signal: AbortSignal): Promise<void> {
    return new Promise<void>((resolve) => {
      const timeout = window.setTimeout(resolve, ms);
      signal.addEventListener(
        'abort',
        () => {
          window.clearTimeout(timeout);
          resolve();
        },
        { once: true },
      );
    });
  }

  function isLocalPlaceholderRecord(record: ChatRecord) {
    if (record.id === undefined || record.id === null) return true;
    const id = String(record.id);
    return id.startsWith('local-') || id.startsWith('active-run-');
  }

  function persistedRecordFingerprint(record: ChatRecord) {
    return `${String(record.id ?? '')}:${record.llm_checkpoint_id || ''}:${record.created_at || ''}`;
  }

  function branchKey(group?: BranchGroup) {
    return group ? `${group.group_id}:${group.index}` : '';
  }

  function trackPendingTurn(sessionId: string, connection: ActiveConnection) {
    const { userRecord, botRecord } = connection;
    if (!userRecord && !botRecord) return;
    const turns = pendingTurns.get(sessionId) || [];
    if (
      turns.some(
        (turn) =>
          turn.userRecord === userRecord && turn.botRecord === botRecord,
      )
    ) {
      return;
    }
    const baselineRecordIds = new Set<string>();
    for (const record of messagesBySession.get(sessionId) || []) {
      if (isLocalPlaceholderRecord(record)) continue;
      if (record.id === undefined || record.id === null) continue;
      baselineRecordIds.add(String(record.id));
    }
    // messageId is the server request/run id for send requests, so it still
    // matches active_runs when the connection drops before run_started.
    turns.push({
      runId: connection.runId || connection.messageId,
      userRecord,
      botRecord,
      baselineRecordIds,
      replacedRecordId: connection.replacedRecordId,
      replacedRecordFingerprint: connection.replacedRecordFingerprint,
    });
    pendingTurns.set(sessionId, turns);
  }

  function clearPendingTurn(
    sessionId: string,
    runId: string,
    connection?: ActiveConnection,
  ) {
    const turns = pendingTurns.get(sessionId);
    if (!turns?.length) return;
    const remaining = turns.filter((turn) => {
      const matchesRecord =
        (connection?.botRecord && turn.botRecord === connection.botRecord) ||
        (connection?.userRecord && turn.userRecord === connection.userRecord);
      return !matchesRecord && !(runId && turn.runId === runId);
    });
    if (remaining.length) pendingTurns.set(sessionId, remaining);
    else pendingTurns.delete(sessionId);
  }

  function markPendingTurnErrorShown(
    sessionId: string,
    botRecord?: ChatRecord,
  ) {
    if (!botRecord) return;
    const turns = pendingTurns.get(sessionId);
    if (!turns?.length) return;
    // A terminal connection error settles the turn. Dropping it prevents a
    // later turn's checkpoint from being bound to this failed placeholder.
    const remaining = turns.filter((turn) => turn.botRecord !== botRecord);
    if (remaining.length) pendingTurns.set(sessionId, remaining);
    else pendingTurns.delete(sessionId);
  }

  /**
   * Insert a deferred bot placeholder at its anchor once it must be visible.
   *
   * Follow-ups sent while another run is active keep their bot placeholder out
   * of the message list until the run starts. Recovery must materialize it
   * before reporting a connection error, otherwise the error lands on an
   * off-list record and the user never sees it.
   */
  function materializeDeferredBotRecord(
    records: ChatRecord[],
    botRecord: ChatRecord,
    userRecord?: ChatRecord,
  ) {
    const anchor = deferredBotAnchors.get(botRecord);
    deferredBotAnchors.delete(botRecord);
    if (records.includes(botRecord)) return;
    const anchorIndex = anchor ? records.indexOf(anchor) : -1;
    if (anchorIndex >= 0) {
      records.splice(anchorIndex + 1, 0, botRecord);
      return;
    }
    const userIndex = userRecord ? records.indexOf(userRecord) : -1;
    if (userIndex >= 0) {
      records.splice(userIndex + 1, 0, botRecord);
      return;
    }
    records.push(botRecord);
  }

  /**
   * Drop local placeholders that a persisted record now represents.
   *
   * A placeholder is only superseded when the server row belongs to the same
   * turn: either both records share the turn checkpoint, or the restored
   * active run is the placeholder's own run. Matching by message text is not
   * safe because an older identical exchange would swallow a pending request.
   */
  function reconcilePendingTurns(
    sessionId: string,
    activeRunIds: Set<string> = new Set(),
  ): boolean {
    const turns = pendingTurns.get(sessionId);
    if (!turns?.length) return true;
    const records = messagesBySession.get(sessionId) || [];
    const serverCheckpoints = new Set<string>();
    for (const record of records) {
      if (isLocalPlaceholderRecord(record) || !record.llm_checkpoint_id) {
        continue;
      }
      serverCheckpoints.add(
        `${messageContent(record).type}:${record.llm_checkpoint_id}`,
      );
    }
    const claimedCheckpoints = new Set<string>();
    for (const turn of turns) {
      const known =
        turn.userRecord?.llm_checkpoint_id || turn.botRecord?.llm_checkpoint_id;
      if (known) claimedCheckpoints.add(known);
    }
    // A stream that drops before any checkpoint-bearing frame leaves the
    // placeholders without a checkpoint. Bind them to the newest persisted
    // checkpoint group that appeared after the turn was tracked so the local
    // rows reconcile to the saved reply instead of duplicating it.
    const unboundTurns: Array<{
      turn: PendingLocalTurn;
      userIsPlaceholder: boolean;
      botIsPlaceholder: boolean;
      candidates: Array<{
        checkpoint: string;
        hasUser: boolean;
        hasBot: boolean;
        newestId: number;
      }>;
    }> = [];
    for (let index = turns.length - 1; index >= 0; index -= 1) {
      const turn = turns[index];
      if (
        turn.userRecord?.llm_checkpoint_id ||
        turn.botRecord?.llm_checkpoint_id
      ) {
        continue;
      }
      const userIsPlaceholder = Boolean(
        turn.userRecord &&
        isLocalPlaceholderRecord(turn.userRecord) &&
        records.includes(turn.userRecord),
      );
      const botIsPlaceholder = Boolean(
        turn.botRecord &&
        isLocalPlaceholderRecord(turn.botRecord) &&
        (records.includes(turn.botRecord) ||
          deferredBotAnchors.has(turn.botRecord)),
      );
      if (!userIsPlaceholder && !botIsPlaceholder) continue;
      const turnBranchKey = branchKey(
        turn.botRecord?.branchGroup || turn.userRecord?.branchGroup,
      );
      const baseline = turn.baselineRecordIds || new Set<string>();
      const candidates: Array<{
        checkpoint: string;
        hasUser: boolean;
        hasBot: boolean;
        newestId: number;
      }> = [];
      const candidateByCheckpoint = new Map<
        string,
        {
          hasUser: boolean;
          hasBot: boolean;
          newestId: number;
          branchKeys: Set<string>;
        }
      >();
      for (const record of records) {
        if (isLocalPlaceholderRecord(record) || !record.llm_checkpoint_id) {
          continue;
        }
        if (record.id === undefined || record.id === null) continue;
        const recordId = String(record.id);
        if (baseline.has(recordId)) {
          // A regenerated row may reuse the deleted row's SQLite id; only the
          // exact row the placeholder replaced is stale.
          const isReplacedRow =
            recordId === turn.replacedRecordId &&
            persistedRecordFingerprint(record) ===
              turn.replacedRecordFingerprint;
          if (!isReplacedRow) continue;
        } else if (
          recordId === turn.replacedRecordId &&
          persistedRecordFingerprint(record) === turn.replacedRecordFingerprint
        ) {
          continue;
        }
        const checkpoint = record.llm_checkpoint_id;
        if (claimedCheckpoints.has(checkpoint)) continue;
        const numericId = Number(recordId);
        const newestId = Number.isFinite(numericId) ? numericId : 0;
        const entry = candidateByCheckpoint.get(checkpoint) || {
          hasUser: false,
          hasBot: false,
          newestId: 0,
          branchKeys: new Set<string>(),
        };
        if (messageContent(record).type === 'user') entry.hasUser = true;
        else entry.hasBot = true;
        const recordBranchKey = branchKey(record.branchGroup);
        if (recordBranchKey) entry.branchKeys.add(recordBranchKey);
        entry.newestId = Math.max(entry.newestId, newestId);
        candidateByCheckpoint.set(checkpoint, entry);
      }
      for (const [checkpoint, entry] of candidateByCheckpoint) {
        const resolvesUser = userIsPlaceholder && entry.hasUser;
        const resolvesBot = botIsPlaceholder && entry.hasBot;
        if (!resolvesUser && !resolvesBot) continue;
        // Branch metadata must match in both directions so a primary turn
        // never claims a tagged branch row and vice versa.
        if (
          turnBranchKey
            ? !entry.branchKeys.has(turnBranchKey)
            : entry.branchKeys.size > 0
        ) {
          continue;
        }
        candidates.push({
          checkpoint,
          hasUser: entry.hasUser,
          hasBot: entry.hasBot,
          newestId: entry.newestId,
        });
      }
      candidates.sort((left, right) => right.newestId - left.newestId);
      const fullMatches = candidates.filter(
        (candidate) =>
          (!userIsPlaceholder || candidate.hasUser) &&
          (!botIsPlaceholder || candidate.hasBot),
      );
      if (fullMatches.length) {
        const candidate = fullMatches[0];
        claimedCheckpoints.add(candidate.checkpoint);
        if (turn.userRecord && !turn.userRecord.llm_checkpoint_id) {
          turn.userRecord.llm_checkpoint_id = candidate.checkpoint;
        }
        if (turn.botRecord && !turn.botRecord.llm_checkpoint_id) {
          turn.botRecord.llm_checkpoint_id = candidate.checkpoint;
        }
        continue;
      }
      unboundTurns.push({
        turn,
        userIsPlaceholder,
        botIsPlaceholder,
        candidates,
      });
    }
    // Partial groups only resolve the placeholder side they actually contain,
    // and only when no other candidate could belong to the same turn.
    for (const entry of unboundTurns) {
      const remaining = entry.candidates.filter(
        (candidate) => !claimedCheckpoints.has(candidate.checkpoint),
      );
      if (remaining.length !== 1) continue;
      const candidate = remaining[0];
      claimedCheckpoints.add(candidate.checkpoint);
      if (
        entry.userIsPlaceholder &&
        candidate.hasUser &&
        entry.turn.userRecord &&
        !entry.turn.userRecord.llm_checkpoint_id
      ) {
        entry.turn.userRecord.llm_checkpoint_id = candidate.checkpoint;
      }
      if (
        entry.botIsPlaceholder &&
        candidate.hasBot &&
        entry.turn.botRecord &&
        !entry.turn.botRecord.llm_checkpoint_id
      ) {
        entry.turn.botRecord.llm_checkpoint_id = candidate.checkpoint;
      }
    }
    const removable = new Set<ChatRecord>();
    const remaining: PendingLocalTurn[] = [];
    for (const turn of turns) {
      const checkpoint =
        turn.userRecord?.llm_checkpoint_id ||
        turn.botRecord?.llm_checkpoint_id ||
        null;
      const userIsPlaceholder = Boolean(
        turn.userRecord &&
        isLocalPlaceholderRecord(turn.userRecord) &&
        records.includes(turn.userRecord),
      );
      const botIsDeferred = Boolean(
        turn.botRecord && deferredBotAnchors.has(turn.botRecord),
      );
      const botIsPlaceholder = Boolean(
        turn.botRecord &&
        isLocalPlaceholderRecord(turn.botRecord) &&
        (records.includes(turn.botRecord) || botIsDeferred),
      );
      const userResolved =
        !userIsPlaceholder ||
        Boolean(checkpoint && serverCheckpoints.has(`user:${checkpoint}`));
      const botResolved =
        !botIsPlaceholder ||
        Boolean(checkpoint && serverCheckpoints.has(`bot:${checkpoint}`)) ||
        Boolean(turn.runId && activeRunIds.has(turn.runId));
      if (userIsPlaceholder && userResolved) removable.add(turn.userRecord!);
      if (botIsPlaceholder && botResolved) {
        if (records.includes(turn.botRecord!)) removable.add(turn.botRecord!);
        else deferredBotAnchors.delete(turn.botRecord!);
      }
      if (!userResolved || !botResolved) {
        if (botIsDeferred && !botResolved && turn.botRecord) {
          materializeDeferredBotRecord(
            records,
            turn.botRecord,
            turn.userRecord,
          );
        }
        remaining.push(turn);
      }
    }
    if (removable.size) {
      const reconciled = records.filter((record) => !removable.has(record));
      for (const turn of remaining) {
        const botRecord = turn.botRecord;
        const checkpoint =
          turn.userRecord?.llm_checkpoint_id || botRecord?.llm_checkpoint_id;
        if (
          !botRecord ||
          !checkpoint ||
          !isLocalPlaceholderRecord(botRecord) ||
          !reconciled.includes(botRecord)
        ) {
          continue;
        }
        const persistedUserIndex = reconciled.findIndex(
          (record) =>
            !isLocalPlaceholderRecord(record) &&
            record.llm_checkpoint_id === checkpoint &&
            messageContent(record).type === 'user',
        );
        const botIndex = reconciled.indexOf(botRecord);
        if (persistedUserIndex >= 0 && botIndex < persistedUserIndex) {
          reconciled.splice(botIndex, 1);
          const userIndex = reconciled.findIndex(
            (record) =>
              !isLocalPlaceholderRecord(record) &&
              record.llm_checkpoint_id === checkpoint &&
              messageContent(record).type === 'user',
          );
          reconciled.splice(userIndex + 1, 0, botRecord);
        }
      }
      messagesBySession.set(sessionId, reconciled);
    }
    if (remaining.length) pendingTurns.set(sessionId, remaining);
    else pendingTurns.delete(sessionId);
    return remaining.length === 0;
  }

  function placeholderBotStillPending(
    sessionId: string,
    botRecord?: ChatRecord,
  ) {
    if (!botRecord) return false;
    const records = messagesBySession.get(sessionId) || [];
    return (
      isLocalPlaceholderRecord(botRecord) &&
      (records.includes(botRecord) || deferredBotAnchors.has(botRecord))
    );
  }

  async function finalizeResumeConnection(
    runId: string,
    abort: AbortController,
    sessionId: string,
    connection: ActiveConnection,
    completed: boolean,
  ): Promise<{ resolved: boolean; authoritative: boolean }> {
    const ownsConnection = activeConnections[runId]?.abort === abort;
    if (ownsConnection) delete activeConnections[runId];
    if (abort.signal.aborted || !ownsConnection) {
      return { resolved: false, authoritative: false };
    }
    trackPendingTurn(sessionId, connection);
    let reloaded = false;
    if (!isSessionRunning(sessionId)) {
      reloaded = await loadSessionMessages(sessionId, true, false, true);
    }
    const reconciled = reconcilePendingTurns(sessionId);
    if (completed && (reconciled || reloaded)) {
      clearPendingTurn(sessionId, runId, connection);
    }
    await options.onSessionsChanged?.();
    return {
      resolved: !placeholderBotStillPending(sessionId, connection.botRecord),
      authoritative: reloaded,
    };
  }

  function startResumeStream(
    sessionId: string,
    runId: string,
    botRecord: ChatRecord,
    resumeOptions?: ResumeStreamOptions,
  ) {
    if (!runId) return;
    const existing = activeConnections[runId];
    if (existing && existing.abort !== resumeOptions?.replacingAbort) return;

    const replacedAbort = resumeOptions?.replacingAbort;
    if (replacedAbort) {
      for (const [key, value] of Object.entries(activeConnections)) {
        if (value.abort === replacedAbort) delete activeConnections[key];
      }
    }
    if (resumeOptions?.replacingMessageId) {
      delete activeConnections[resumeOptions.replacingMessageId];
    }

    const abort = new AbortController();
    const connection: ActiveConnection = {
      sessionId,
      messageId: runId,
      runId,
      transport: 'sse',
      abort,
      botRecord,
      userRecord: resumeOptions?.userRecord,
      botVisible: true,
      deferredBeforeBot: resumeOptions?.deferredBeforeBot,
      replacedRecordId: resumeOptions?.replacedRecordId,
      replacedRecordFingerprint: resumeOptions?.replacedRecordFingerprint,
    };
    activeConnections[runId] = connection;

    void (async () => {
      let receivedEnd = false;
      let unavailable = false;
      let lastError: unknown = null;

      for (
        let attempt = 0;
        attempt < 5 && !abort.signal.aborted;
        attempt += 1
      ) {
        let retryable = true;
        try {
          const response = await fetchWithAuth(
            chatApi.resumeRunStreamUrl(runId),
            {
              headers: { Accept: 'text/event-stream' },
              signal: abort.signal,
            },
          );
          const contentType = response.headers.get('content-type') || '';
          if (
            !response.ok ||
            !response.body ||
            !contentType.includes('text/event-stream')
          ) {
            retryable = response.status >= 500;
            if (!retryable) unavailable = true;
            lastError = new Error(
              await readSseRejectionMessage(
                response,
                `Resume stream failed: ${response.status}`,
              ),
            );
            throw lastError;
          }

          await readSseStream(response.body, (payload) => {
            processStreamPayload(
              botRecord,
              payload,
              connection.userRecord,
              connection,
            );
            options.onStreamUpdate?.(sessionId);
            const payloadType = payload?.type || payload?.t;
            if (payloadType === 'end') receivedEnd = true;
          });
          if (receivedEnd) break;
          lastError = new Error('Resume stream closed before completion.');
        } catch (error) {
          if (abort.signal.aborted) break;
          lastError = error;
        }

        if (!retryable || attempt === 4 || abort.signal.aborted) break;
        await delayWithAbort(250 * 2 ** attempt, abort.signal);
      }

      const { resolved, authoritative } = await finalizeResumeConnection(
        runId,
        abort,
        sessionId,
        connection,
        receivedEnd,
      );
      if (receivedEnd || abort.signal.aborted) {
        if (receivedEnd) await resumeSessionRun(sessionId);
        return;
      }
      console.error('Resume chat stream failed:', lastError);
      if (unavailable && resolved) return;
      if (resolved) {
        // Reconciliation already replaced the placeholder; attach the failure
        // to the persisted row instead of re-inserting a stale duplicate.
        const records = messagesBySession.get(sessionId) || [];
        const checkpoint =
          botRecord.llm_checkpoint_id ||
          connection.userRecord?.llm_checkpoint_id ||
          null;
        const target = records.includes(botRecord)
          ? botRecord
          : records.find(
              (record) =>
                !isLocalPlaceholderRecord(record) &&
                messageContent(record).type === 'bot' &&
                Boolean(checkpoint) &&
                record.llm_checkpoint_id === checkpoint,
            );
        if (target) {
          appendError(
            target,
            lastError || new Error('Resume stream failed.'),
            'connection_error',
          );
        }
        return;
      }
      if (!authoritative) {
        // The history reload failed or another run still owns the session.
        // Keep the pending turn and disconnected marker so resumeSessionRun
        // can retry instead of settling it with a terminal error.
        return;
      }
      ensureBotRecordVisible(connection);
      markPendingTurnErrorShown(sessionId, botRecord);
      appendError(
        botRecord,
        lastError || new Error('Resume stream failed.'),
        'connection_error',
      );
      disconnectedSessions.delete(sessionId);
    })();
  }

  function startWebSocketStream(
    sessionId: string,
    messageId: string,
    parts: MessagePart[],
    botRecord: ChatRecord,
    userRecord: ChatRecord | undefined,
    enableStreaming: boolean,
    enableReasoning: boolean,
    selectedProvider: string,
    selectedModel: string,
    stepUpTokens?: Record<string, string>,
  ) {
    const ws = getOrCreateChatWebSocket(sessionId);

    const connection: ActiveConnection = {
      sessionId,
      messageId,
      transport: 'websocket',
      ws,
      botRecord,
      userRecord,
      completed: false,
      errorShown: false,
      botVisible:
        messagesBySession.get(sessionId)?.includes(botRecord) ?? false,
      deferredBeforeBot: deferredBotAnchors.get(botRecord),
    };
    activeConnections[messageId] = connection;

    sendWebSocketPayload(sessionId, messageId, {
      ct: 'chat',
      t: 'send',
      session_id: sessionId,
      message_id: messageId,
      message: parts.map(partToPayload),
      flags: buildChatRequestFlags(enableStreaming, enableReasoning),
      selected_provider: selectedProvider,
      selected_model: selectedModel,
      locale: locale.value,
      webchat_step_up_tokens: stepUpTokens,
    });
  }

  function getWebSocketConnections(sessionId: string, ws?: WebSocket) {
    return Object.values(activeConnections).filter(
      (connection) =>
        connection.sessionId === sessionId &&
        connection.transport === 'websocket' &&
        (!ws || connection.ws === ws),
    );
  }

  function getOrCreateChatWebSocket(sessionId: string) {
    const existing = chatWebSockets.get(sessionId);
    if (
      existing &&
      (existing.readyState === WebSocket.OPEN ||
        existing.readyState === WebSocket.CONNECTING)
    ) {
      return existing;
    }

    const token = localStorage.getItem('token') || '';
    const ws = new WebSocket(
      chatApi.unifiedWebSocketUrl(),
      webchatProtocols(token),
    );
    chatWebSockets.set(sessionId, ws);

    ws.onmessage = (event) => {
      handleWebSocketMessage(sessionId, event);
    };
    ws.onerror = () => {
      console.error('Chat WebSocket error:', sessionId);
    };
    ws.onclose = async () => {
      if (chatWebSockets.get(sessionId) === ws) {
        chatWebSockets.delete(sessionId);
      }

      const connections = getWebSocketConnections(sessionId, ws);
      const intentionallyClosed = closingChatWebSockets.has(ws);
      for (const connection of connections) {
        delete activeConnections[connection.messageId];
      }
      if (!intentionallyClosed) {
        let pending = false;
        for (const connection of connections) {
          if (connection.completed || !connection.botRecord) continue;
          trackPendingTurn(sessionId, connection);
          pending = true;
        }
        if (pending) {
          // WebChatService owns WebSocket runs and finalizes them when the
          // socket drops, so recovery reloads the persisted reply instead of
          // reattaching to an SSE run that no longer exists.
          disconnectedSessions.add(sessionId);
          void recoverWebSocketSession(sessionId);
        }
      }
      if (connections.length) await options.onSessionsChanged?.();
    };
    return ws;
  }

  function sendWebSocketPayload(
    sessionId: string,
    messageId: string,
    payload: Record<string, unknown>,
  ) {
    const ws = getOrCreateChatWebSocket(sessionId);
    const send = () => {
      const connection = activeConnections[messageId];
      if (
        connection?.transport !== 'websocket' ||
        connection.messageId !== messageId ||
        connection.ws !== ws
      ) {
        return;
      }
      try {
        ws.send(JSON.stringify(payload));
      } catch (error) {
        connection.errorShown = true;
        if (connection.botRecord) {
          ensureBotRecordVisible(connection);
          appendError(
            connection.botRecord,
            'WebSocket connection failed.',
            'connection_error',
          );
        }
        console.error('Failed to send WebSocket payload:', error);
        void finishWebSocketStream(sessionId, messageId);
      }
    };

    if (ws.readyState === WebSocket.OPEN) {
      send();
      return;
    }
    if (ws.readyState === WebSocket.CONNECTING) {
      ws.addEventListener('open', send, { once: true });
      return;
    }
    void finishWebSocketStream(sessionId, messageId);
  }

  function handleWebSocketMessage(sessionId: string, event: MessageEvent) {
    try {
      const payload = JSON.parse(event.data);
      const payloadMessageId =
        payload?.message_id === null || payload?.message_id === undefined
          ? ''
          : String(payload.message_id);
      let connection = payloadMessageId
        ? activeConnections[payloadMessageId]
        : undefined;
      if (!connection) {
        connection = getWebSocketConnections(sessionId)[0];
      }
      if (connection?.transport !== 'websocket' || !connection.botRecord) {
        return;
      }
      const messageType = payload?.type || payload?.t;
      if (messageType === 'mcp_input_request') {
        options.onMcpInputRequest?.(payload, (response) => {
          sendWebSocketPayload(sessionId, connection.messageId, {
            t: 'mcp_input_response',
            ...response,
            request_id: payload.request_id || payload.message_id,
            message_id: payload.message_id,
            run_id: payload.run_id,
            server_name: payload.server_name,
            unified_msg_origin: payload.unified_msg_origin,
          });
        });
        return;
      }
      processStreamPayload(
        connection.botRecord,
        payload,
        connection.userRecord,
        connection,
      );
      options.onStreamUpdate?.(sessionId);
      if (payload.type === 'end' || payload.t === 'end') {
        void finishWebSocketStream(sessionId, connection.messageId);
      }
    } catch (error) {
      console.error('Failed to parse WebSocket payload:', error);
    }
  }

  async function finishWebSocketStream(sessionId: string, messageId: string) {
    const connection = activeConnections[messageId];
    if (
      connection?.transport !== 'websocket' ||
      connection.messageId !== messageId
    ) {
      return;
    }
    connection.completed = true;
    delete activeConnections[messageId];
    await options.onSessionsChanged?.();
    // A session can hold pending turns from an aborted SSE connection while a
    // WebSocket run stays active, so reconcile once the socket stream ends.
    await resumeSessionRun(sessionId);
  }

  function closeTrackedWebSocket(ws: WebSocket) {
    closingChatWebSockets.add(ws);
    if (
      ws.readyState === WebSocket.OPEN ||
      ws.readyState === WebSocket.CONNECTING
    ) {
      ws.close();
    }
  }

  function delayUntilDisposed(ms: number): Promise<void> {
    return new Promise<void>((resolve) => {
      if (disposed) {
        resolve();
        return;
      }
      let timeout = 0;
      const cancel = () => {
        window.clearTimeout(timeout);
        pendingRecoveryTimers.delete(cancel);
        resolve();
      };
      timeout = window.setTimeout(() => {
        pendingRecoveryTimers.delete(cancel);
        resolve();
      }, ms);
      pendingRecoveryTimers.add(cancel);
    });
  }

  async function recoverWebSocketSession(sessionId: string) {
    let reloadedOnce = false;
    for (const delay of WEBSOCKET_RECOVERY_DELAYS_MS) {
      await delayUntilDisposed(delay);
      if (disposed) return;
      if (options.currentSessionId.value !== sessionId) {
        // Leave the pending turn for resumeSessionRun when the user returns
        // instead of failing it with a background error they cannot see.
        return;
      }
      if (!pendingTurns.has(sessionId)) return;
      const reloaded = await loadSessionMessages(sessionId, true, false, true);
      if (disposed) return;
      if (!reloaded) continue;
      reloadedOnce = true;
      if (reconcilePendingTurns(sessionId)) {
        disconnectedSessions.delete(sessionId);
        await options.onSessionsChanged?.();
        return;
      }
    }
    if (disposed || !reloadedOnce || isSessionRunning(sessionId)) return;
    if (options.currentSessionId.value !== sessionId) {
      // The last reload resumed a session the user already left; keep the
      // pending turn for resumeSessionRun instead of settling it unseen.
      return;
    }
    const pending = [...(pendingTurns.get(sessionId) || [])];
    for (const turn of pending) {
      if (!turn.botRecord) continue;
      appendError(
        turn.botRecord,
        'WebSocket connection closed.',
        'connection_error',
      );
    }
    pendingTurns.delete(sessionId);
    disconnectedSessions.delete(sessionId);
    await options.onSessionsChanged?.();
  }

  function resumeSessionRun(sessionId: string): Promise<void> {
    if (!sessionId || disposed) return Promise.resolve();
    // Concurrent triggers (stream completion, session switch, WebSocket
    // recovery) must share one reload: a second load bumps the session load
    // epoch and discards the first, leaving callers to settle stale state.
    const inFlight = resumeRunsInFlight.get(sessionId);
    if (inFlight) return inFlight;
    if (isSessionRunning(sessionId)) return Promise.resolve();
    if (!disconnectedSessions.has(sessionId) && !pendingTurns.has(sessionId)) {
      return Promise.resolve();
    }
    let run: Promise<void> | undefined = undefined;
    run = (async () => {
      try {
        const reloaded = await loadSessionMessages(
          sessionId,
          true,
          false,
          true,
        );
        if (!reloaded || disposed) return;
        disconnectedSessions.delete(sessionId);
        if (reconcilePendingTurns(sessionId) || isSessionRunning(sessionId)) {
          await options.onSessionsChanged?.();
          return;
        }
        const pending = [...(pendingTurns.get(sessionId) || [])];
        for (const turn of pending) {
          if (!turn.botRecord) continue;
          appendError(
            turn.botRecord,
            'Connection closed before the reply was saved.',
            'connection_error',
          );
        }
        pendingTurns.delete(sessionId);
        await options.onSessionsChanged?.();
      } finally {
        if (resumeRunsInFlight.get(sessionId) === run) {
          resumeRunsInFlight.delete(sessionId);
        }
      }
    })();
    resumeRunsInFlight.set(sessionId, run);
    return run;
  }

  return {
    loadingMessages,
    sending,
    messagesBySession,
    loadedSessions,
    paginationBySession,
    sessionProjects,
    sessionDetails,
    activeMessages,
    isSessionRunning,
    isUserMessage,
    isMessageStreaming,
    messageContent,
    messageParts,
    loadSessionMessages,
    loadEarlierMessages,
    createLocalExchange,
    createLocalBranchRecord,
    branchSelection,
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
  };
}
