<template>
  <transition name="chat-panel">
    <aside v-if="modelValue && thread" class="thread-panel chat-side-panel">
      <div class="thread-panel-header">
        <div class="thread-panel-title">{{ tm('thread.title') }}</div>
        <div class="thread-panel-actions">
          <v-btn
            icon="mdi-delete-outline"
            class="thread-delete-button"
            size="small"
            variant="text"
            :title="tm('thread.delete')"
            :loading="deleting"
            :disabled="sending || deleting"
            @click="emit('delete', thread)"
          />
          <v-btn
            icon="mdi-close"
            size="small"
            variant="text"
            :aria-label="tm('commandSuggestion.close')"
            @click="close"
          />
        </div>
      </div>

      <blockquote class="thread-selected-text">
        {{ thread.selected_text }}
      </blockquote>

      <div ref="messagesEl" class="thread-messages">
        <ChatMessageList
          :messages="messages"
          :is-dark="isDark"
          :is-streaming="sending"
          :is-touch-device="isTouchDevice"
          variant="thread"
          @configure-models="emit('configureModels')"
          @button-click="handleButtonClick"
        />
      </div>

      <form class="thread-composer" @submit.prevent="send">
        <textarea
          v-model="draft"
          class="thread-input"
          :placeholder="tm('thread.placeholder')"
          rows="1"
          :disabled="sending"
          @keydown.enter.exact.prevent="send"
        ></textarea>
        <v-btn
          class="thread-send-button"
          variant="text"
          :loading="sending"
          :disabled="!draft.trim()"
          type="submit"
        >
          {{ tm('input.send') }}
        </v-btn>
      </form>
    </aside>
  </transition>
</template>

<script setup lang="ts">
import '@/components/chat/chatPanelTransition.css';
import { computed, nextTick, onBeforeUnmount, provide, ref, watch } from 'vue';
import { chatApi } from '@/api/v1';
import { fetchWithAuth } from '@/api/http';
import {
  appendCompletePlainSuffix,
  appendError,
  appendPlain,
  appendReasoningPart,
  endPlainSegment,
  extractReasoningText,
  finishToolCall,
  markMessageStarted,
  normalizeMessageParts,
  parseJsonSafe,
  payloadText,
  upsertToolCall,
} from '@/composables/useMessages';
import type {
  ChatRecord,
  ChatThread,
  HistoryRecord,
  MessagePart,
  StreamPayload,
} from '@/domain/chat';
import { useI18n, useModuleI18n } from '@/i18n/composables';
import { streamViewAction, viewActionKey } from '@/utils/chatViews';
import ChatMessageList from '@/components/chat/ChatMessageList.vue';

const props = defineProps<{
  modelValue: boolean;
  thread: ChatThread | null;
  isDark: boolean;
  isTouchDevice?: boolean;
  deleting?: boolean;
  webChatStepUpTokens?: Record<string, string> | null;
  getProviderSelection?: () => { providerId: string; modelName: string };
}>();

const emit = defineEmits<{
  configureModels: [];
  'update:modelValue': [value: boolean];
  delete: [thread: ChatThread];
  'consume-step-up': [];
}>();

const { tm } = useModuleI18n('features/chat');
const { locale } = useI18n();
const isTouchDevice = computed(
  () =>
    props.isTouchDevice ??
    (typeof window !== 'undefined' &&
      window.matchMedia('(pointer: coarse)').matches),
);
const messages = ref<ChatRecord[]>([]);
const draft = ref('');
const sending = ref(false);
const messagesEl = ref<HTMLElement | null>(null);
let activeAbort: AbortController | null = null;

provide(viewActionKey, (viewId, input, signal) => {
  if (sending.value) {
    return Promise.reject(new Error('Wait for the current reply to finish.'));
  }
  const botRecord: ChatRecord = {
    id: `local-view-${input.interaction_id}`,
    created_at: new Date().toISOString(),
    content: { type: 'bot', message: [], reasoning: '', isLoading: true },
  };
  let visible = false;
  sending.value = true;
  return streamViewAction(
    viewId,
    input,
    (payload) => {
      if (payload.type === 'run_started') return;
      if (
        !visible &&
        payload.type !== 'end' &&
        payload.type !== 'user_message_saved'
      ) {
        messages.value.push(botRecord);
        visible = true;
      }
      processPayload(botRecord, undefined, payload);
      if (visible) scrollToBottom();
    },
    () => {
      sending.value = false;
    },
    signal,
  );
});

watch(
  [() => props.modelValue, () => props.thread?.thread_id] as const,
  ([isOpen, threadId], previous) => {
    activeAbort?.abort();
    activeAbort = null;
    sending.value = false;
    if (!threadId) {
      messages.value = [];
      return;
    }
    if (!isOpen) return;
    const reopened = previous?.[0] === false;
    if (!reopened && previous?.[1] === threadId) return;
    void loadThread(threadId);
  },
  { immediate: true },
);

onBeforeUnmount(() => {
  activeAbort?.abort();
  activeAbort = null;
});

function close() {
  activeAbort?.abort();
  activeAbort = null;
  sending.value = false;
  emit('update:modelValue', false);
}

async function loadThread(threadId: string) {
  try {
    const response = await chatApi.getThread(threadId);
    if (props.thread?.thread_id !== threadId) return;
    const history = response.data?.data?.history || [];
    messages.value = history.map((record) => normalizeRecord(record));
    scrollToBottom();
  } catch (error) {
    if (props.thread?.thread_id !== threadId) return;
    console.error('Failed to load thread:', error);
    messages.value = [];
  }
}

async function send() {
  if (!props.thread || sending.value || !draft.value.trim()) return;
  const text = draft.value.trim();
  draft.value = '';
  const messageId = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;
  const userRecord: ChatRecord = {
    id: `local-thread-user-${messageId}`,
    created_at: new Date().toISOString(),
    content: {
      type: 'user',
      message: [{ type: 'plain', text }],
    },
  };
  const botRecord: ChatRecord = {
    id: `local-thread-bot-${messageId}`,
    created_at: new Date().toISOString(),
    content: {
      type: 'bot',
      message: [],
      reasoning: '',
      isLoading: true,
    },
  };
  messages.value.push(userRecord, botRecord);
  const threadUserRecord = messages.value[messages.value.length - 2];
  const threadBotRecord = messages.value[messages.value.length - 1];
  scrollToBottom();

  const abort = new AbortController();
  activeAbort?.abort();
  activeAbort = abort;
  sending.value = true;
  const stepUpTokens = props.webChatStepUpTokens || undefined;
  const selection = props.getProviderSelection?.() ?? {
    providerId: '',
    modelName: '',
  };
  try {
    const response = await fetchWithAuth(
      chatApi.sendThreadMessageUrl(props.thread.thread_id),
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          message: [{ type: 'plain', text }],
          enable_streaming: true,
          locale: locale.value,
          selected_provider: selection.providerId,
          selected_model: selection.modelName,
          _webchat_step_up_tokens: stepUpTokens,
        }),
        signal: abort.signal,
      },
    );
    if (!response.ok || !response.body) {
      throw new Error(`Thread request failed: ${response.status}`);
    }
    emit('consume-step-up');
    await readSseStream(response.body, (payload) => {
      processPayload(threadBotRecord, threadUserRecord, payload);
      scrollToBottom();
    });
  } catch (error) {
    if (abort.signal.aborted) return;
    appendError(threadBotRecord, error, 'connection_error');
    console.error('Failed to send thread message:', error);
  } finally {
    if (activeAbort === abort) {
      activeAbort = null;
      sending.value = false;
    } else if (activeAbort === null) {
      sending.value = false;
    }
  }
}

async function handleButtonClick(payload: {
  message: ChatRecord;
  callbackData: string;
}) {
  if (!props.thread || sending.value || !payload.callbackData) return;
  const messageId = crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`;
  const botRecord: ChatRecord = {
    id: `local-thread-button-bot-${messageId}`,
    created_at: new Date().toISOString(),
    content: {
      type: 'bot',
      message: [],
      reasoning: '',
      isLoading: true,
    },
  };
  let visible = false;
  const showBotRecord = () => {
    if (visible) return;
    messages.value.push(botRecord);
    visible = true;
    scrollToBottom();
  };

  sending.value = true;
  const stepUpTokens = props.webChatStepUpTokens || undefined;
  const selection = props.getProviderSelection?.() ?? {
    providerId: '',
    modelName: '',
  };
  try {
    const response = await fetchWithAuth(
      chatApi.sendThreadMessageUrl(props.thread.thread_id),
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          message: [
            {
              type: 'button_interaction',
              callback_data: payload.callbackData,
              source_message_id: payload.message.id,
            },
          ],
          enable_streaming: true,
          locale: locale.value,
          selected_provider: selection.providerId,
          selected_model: selection.modelName,
          _webchat_step_up_tokens: stepUpTokens,
        }),
      },
    );
    if (!response.ok || !response.body) {
      throw new Error(`Thread button request failed: ${response.status}`);
    }
    emit('consume-step-up');
    await readSseStream(response.body, (streamPayload) => {
      const type = streamPayload?.type || streamPayload?.t;
      if (type !== 'end' && type !== 'user_message_saved') {
        showBotRecord();
      }
      processPayload(botRecord, undefined, streamPayload);
      scrollToBottom();
    });
  } catch (error) {
    showBotRecord();
    appendPlain(botRecord, `\n\n${String((error as Error)?.message || error)}`);
    console.error('Failed to send thread button interaction:', error);
  } finally {
    sending.value = false;
  }
}

function normalizeRecord(record: HistoryRecord): ChatRecord {
  const content = record.content || {};
  const normalizedMessage = normalizeMessageParts(
    content.message || [],
    content.reasoning || '',
  );
  return {
    ...record,
    content: {
      type: content.type || (record.sender_id === 'bot' ? 'bot' : 'user'),
      message: normalizedMessage,
      reasoning: extractReasoningText(
        normalizedMessage,
        content.reasoning || '',
      ),
      agentStats: content.agentStats || content.agent_stats || null,
      refs: content.refs,
    },
  };
}

async function readSseStream(
  stream: ReadableStream<Uint8Array>,
  onPayload: (payload: StreamPayload) => void,
) {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const chunks = buffer.split('\n\n');
    buffer = chunks.pop() || '';
    for (const chunk of chunks) {
      const data = chunk
        .split('\n')
        .filter((line) => line.startsWith('data:'))
        .map((line) => line.slice(5).trimStart())
        .join('\n');
      if (!data) continue;
      try {
        onPayload(JSON.parse(data));
      } catch (error) {
        console.error('Failed to parse thread SSE payload:', error, data);
      }
    }
  }
}

function normalizeStreamPayload(payload: StreamPayload) {
  const normalized =
    payload?.ct === 'chat'
      ? { ...payload, type: payload.type || payload.t }
      : payload;
  return {
    type: normalized?.type || normalized?.t,
    chainType: normalized?.chain_type,
    data: normalized?.data ?? '',
    streaming: normalized?.streaming !== false,
  };
}

function asMessageData(data: unknown): Record<string, unknown> | null {
  return data && typeof data === 'object'
    ? (data as Record<string, unknown>)
    : null;
}

function applyUserMessageSaved(
  userRecord: ChatRecord | undefined,
  data: unknown,
) {
  if (!userRecord) return;
  const messageData = asMessageData(data);
  userRecord.id =
    (messageData?.id as string | number | undefined) || userRecord.id;
  userRecord.created_at =
    (typeof messageData?.created_at === 'string'
      ? messageData.created_at
      : userRecord.created_at) || userRecord.created_at;
  userRecord.llm_checkpoint_id =
    (typeof messageData?.llm_checkpoint_id === 'string'
      ? messageData.llm_checkpoint_id
      : userRecord.llm_checkpoint_id) || userRecord.llm_checkpoint_id;
}

function applyMessageSaved(botRecord: ChatRecord, data: unknown) {
  markMessageStarted(botRecord);
  const messageData = asMessageData(data);
  botRecord.id =
    (messageData?.id as string | number | undefined) || botRecord.id;
  botRecord.created_at =
    (typeof messageData?.created_at === 'string'
      ? messageData.created_at
      : botRecord.created_at) || botRecord.created_at;
  botRecord.llm_checkpoint_id =
    (typeof messageData?.llm_checkpoint_id === 'string'
      ? messageData.llm_checkpoint_id
      : botRecord.llm_checkpoint_id) || botRecord.llm_checkpoint_id;
  if (messageData?.refs && typeof messageData.refs === 'object') {
    botRecord.content.refs = messageData.refs as ChatRecord['content']['refs'];
  }
}

function applyAgentStats(botRecord: ChatRecord, data: unknown) {
  markMessageStarted(botRecord);
  botRecord.content.agentStats =
    data && typeof data === 'object' ? { ...data } : { value: data };
}

function markInterruptedToolCalls(record: ChatRecord) {
  for (const part of record.content.message) {
    for (const tool of part.tool_calls || []) {
      if (!tool.finished_ts) tool.phase = 'unknown';
    }
  }
}

function applyErrorMessage(botRecord: ChatRecord, data: unknown) {
  appendError(botRecord, data);
  // A failed run may send no "end", so mark unreturned calls here too; a
  // late result clears the mark.
  markInterruptedToolCalls(botRecord);
}

function applyCompleteMessage(
  botRecord: ChatRecord,
  data: unknown,
  isComplete: boolean,
) {
  markMessageStarted(botRecord);
  appendCompletePlainSuffix(botRecord, payloadText(data), isComplete);
  if (!isComplete) endPlainSegment(botRecord);
}

function applyPlainPayload(
  botRecord: ChatRecord,
  chainType: string | undefined,
  data: unknown,
  streaming: boolean,
) {
  markMessageStarted(botRecord);
  if (chainType === 'reasoning') {
    appendReasoningPart(botRecord, payloadText(data));
    return;
  }
  if (chainType === 'tool_call') {
    upsertToolCall(botRecord, parseJsonSafe(data));
    return;
  }
  if (chainType === 'tool_call_result') {
    finishToolCall(botRecord, parseJsonSafe(data));
    return;
  }
  appendPlain(botRecord, payloadText(data), streaming);
}

const MEDIA_TYPES = ['image', 'record', 'file', 'video'];

function isMediaType(type: unknown): type is string {
  return typeof type === 'string' && MEDIA_TYPES.includes(type);
}

function applyMediaPayload(botRecord: ChatRecord, type: string, data: unknown) {
  markMessageStarted(botRecord);
  const rawFilename = String(data)
    .replace('[IMAGE]', '')
    .replace('[RECORD]', '')
    .replace('[FILE]', '')
    .replace('[VIDEO]', '');
  const separatorIndex = rawFilename.indexOf('|');
  const storedFilename =
    separatorIndex >= 0 ? rawFilename.slice(0, separatorIndex) : rawFilename;
  const displayFilename =
    separatorIndex >= 0
      ? rawFilename.slice(separatorIndex + 1)
      : storedFilename;
  const filename = displayFilename || storedFilename;
  const mediaPart: MessagePart = { type, filename };
  if (storedFilename && storedFilename !== filename) {
    mediaPart.stored_filename = storedFilename;
  }
  const content = botRecord.content.message;
  if (filename) {
    content.push(mediaPart);
  }
}

function processPayload(
  botRecord: ChatRecord,
  userRecord: ChatRecord | undefined,
  payload: StreamPayload,
) {
  const { type, chainType, data, streaming } = normalizeStreamPayload(payload);

  if (type === 'session_id' || type === 'session_bound') return;

  if (type === 'user_message_saved') {
    applyUserMessageSaved(userRecord, data);
    return;
  }

  if (type === 'message_saved') {
    applyMessageSaved(botRecord, data);
    return;
  }

  if (type === 'agent_stats' || chainType === 'agent_stats') {
    applyAgentStats(botRecord, data);
    return;
  }

  if (type === 'error') {
    applyErrorMessage(botRecord, data);
    return;
  }

  if (type === 'complete' || type === 'break') {
    applyCompleteMessage(botRecord, data, type === 'complete');
    return;
  }

  if (type === 'end') {
    markMessageStarted(botRecord);
    // Calls still without a result when the turn ends never returned; the
    // backend stores them the same way.
    markInterruptedToolCalls(botRecord);
    return;
  }

  if (type === 'plain') {
    applyPlainPayload(botRecord, chainType, data, streaming);
    return;
  }

  if (type === 'actionrow' && data && typeof data === 'object') {
    markMessageStarted(botRecord);
    botRecord.content.message.push({
      type: 'actionrow',
      ...(data as Record<string, unknown>),
    });
    return;
  }

  if (type === 'view' && data && typeof data === 'object') {
    markMessageStarted(botRecord);
    botRecord.content.message.push({
      type: 'view',
      ...(data as Record<string, unknown>),
    });
    return;
  }

  if (isMediaType(type)) {
    applyMediaPayload(botRecord, type, data);
  }
}

function scrollToBottom() {
  void nextTick(() => {
    if (messagesEl.value) {
      messagesEl.value.scrollTop = messagesEl.value.scrollHeight;
    }
  });
}
</script>

<style scoped>
.thread-panel {
  width: 380px;
  height: calc(100% - var(--chat-panel-top-offset, 0px));
  margin-top: var(--chat-panel-top-offset, 0px);
  border-left: 1px solid
    var(--chat-border, rgba(var(--v-theme-on-surface), 0.1));
  background: var(--chat-page-bg, rgb(var(--v-theme-surface)));
  color: rgb(var(--v-theme-on-surface));
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
}

.chat-panel-enter-active,
.chat-panel-leave-active {
  transition: all 0.2s ease;
}

.chat-panel-enter-from,
.chat-panel-leave-to {
  transform: translateX(100%);
  opacity: 0;
}

.thread-panel-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 16px 8px;
}

.thread-panel-title {
  font-size: 16px;
  font-weight: 600;
  line-height: 1.4;
  color: rgb(var(--v-theme-on-surface));
}

.thread-panel-actions {
  display: flex;
  align-items: center;
  gap: 4px;
}

.thread-delete-button {
  color: rgb(var(--v-theme-on-surface));
}

.thread-delete-button:hover {
  background: transparent;
}

.thread-selected-text {
  margin: 4px 16px 12px;
  padding: 12px 14px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  background: rgba(var(--v-theme-on-surface), 0.035);
  border-radius: 18px;
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 13px;
  line-height: 1.6;
  max-height: 120px;
  overflow-y: auto;
}

.thread-messages {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 0 14px 12px;
}

.thread-composer {
  display: flex;
  gap: 8px;
  align-items: flex-end;
  padding: 12px;
  border-top: 1px solid rgba(var(--v-border-color), 0.14);
}

.thread-input {
  flex: 1;
  box-sizing: border-box;
  height: 40px;
  min-height: 40px;
  max-height: 140px;
  padding: 9px 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.14);
  border-radius: 18px;
  outline: none;
  resize: none;
  background: transparent;
  color: inherit;
  font: inherit;
  line-height: 20px;
}

.thread-input:focus {
  border-color: rgba(var(--v-theme-on-surface), 0.36);
}

.thread-send-button {
  height: 40px;
  min-height: 40px;
  padding: 0 14px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.14);
  border-radius: 999px;
  color: rgb(var(--v-theme-on-surface));
}

@media (max-width: 760px) {
  .thread-panel {
    position: fixed;
    inset: 0;
    z-index: 1300;
    width: 100vw;
    height: 100dvh;
    margin-top: 0;
    border-left: 0;
  }

  .thread-panel-header {
    min-height: 52px;
    padding: calc(10px + env(safe-area-inset-top)) 12px 8px;
    border-bottom: 1px solid
      var(--chat-border, rgba(var(--v-border-color), 0.12));
  }

  .thread-selected-text {
    margin: 10px 12px;
    padding: 10px 12px;
    border-radius: 14px;
    max-height: 96px;
    font-size: 13px;
  }

  .thread-messages {
    padding: 0 12px 10px;
  }

  .thread-composer {
    gap: 8px;
    padding: 10px 12px calc(10px + env(safe-area-inset-bottom));
    background: var(--chat-page-bg, rgb(var(--v-theme-surface)));
  }

  .thread-input {
    min-width: 0;
    font-size: 16px;
  }

  .thread-send-button {
    min-width: 56px;
    flex-shrink: 0;
  }
}
</style>
