<template>
  <div class="chat-view-card" data-testid="chat-view-card">
    <div v-if="!connected" class="chat-view-card__fallback">
      <p class="chat-view-card__text">{{ fallbackText }}</p>
      <span class="chat-view-card__status" role="status">
        {{ statusMessage }}
      </span>
    </div>
    <iframe
      v-if="iframeSource"
      ref="iframe"
      :src="iframeSource"
      :title="viewTitle"
      sandbox="allow-scripts"
      referrerpolicy="no-referrer"
      allow=""
      class="chat-view-card__frame"
      data-testid="chat-view-frame"
      @load="handleIframeLoad"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useTheme } from 'vuetify';

import type { MessagePart } from '@/domain/chat';
import { useI18n, useModuleI18n } from '@/i18n/composables';
import {
  ChatViewHostChannel,
  type ChatViewActionMessage,
  type ChatViewActionOutcome,
  type ChatViewContext,
  type ChatViewPublicError,
  parseChatViewReadyMessage,
  createChatViewConnectMessage,
} from '@/utils/chatViewProtocol';
import {
  ChatViewRequestError,
  buildChatViewIframeUrl,
  fetchChatViewDetails,
  parseViewSnapshot,
  viewActionKey,
  type ChatViewDetails,
  type ChatViewSession,
  type ViewSnapshot,
} from '@/utils/chatViews';

const props = defineProps<{ part: MessagePart; isDark?: boolean }>();

const { locale } = useI18n();
const { tm } = useModuleI18n('features/chat');
const theme = useTheme();
const runAction = inject(viewActionKey, undefined);

const iframe = ref<HTMLIFrameElement | null>(null);
const iframeSource = ref('');
const connected = ref(false);
const errorMessage = ref('');
const details = ref<ChatViewDetails | null>(null);
const session = ref<ChatViewSession | null>(null);
const snapshot = ref<ViewSnapshot | null>(null);

let channel: ChatViewHostChannel | null = null;
let abortController: AbortController | null = null;
let expiryTimer: number | null = null;
let loadCount = 0;
let handshakeComplete = false;
let disposed = false;

const viewId = computed(() => String(props.part.id || ''));
const fallbackText = computed(() => String(props.part.text || ''));
const viewTitle = computed(
  () =>
    details.value?.title ||
    String(props.part.title || props.part.name || '') ||
    'Plugin view',
);
const isDarkValue = computed(
  () => props.isDark ?? Boolean(theme.global.current.value.dark),
);
const statusMessage = computed(
  () => errorMessage.value || tm('pluginView.loading'),
);

function currentContext(): ChatViewContext {
  const currentDetails = details.value;
  const currentSession = session.value;
  const currentSnapshot = snapshot.value;
  if (!currentDetails || !currentSession || !currentSnapshot) {
    throw new Error('Chat view is not initialized');
  }
  const colors = theme.global.current.value.colors;
  const dark = isDarkValue.value;
  return {
    protocol_version: 1,
    view_id: currentDetails.id,
    instance_id: currentSession.instance_id,
    plugin_name: currentDetails.plugin.name,
    plugin_display_name: currentDetails.plugin.display_name,
    view_name: currentDetails.name,
    title: viewTitle.value,
    revision: currentSnapshot.revision,
    data: currentSnapshot.data,
    text: currentDetails.text,
    expires_at: currentSession.expires_at,
    locale: locale.value,
    theme: {
      mode: dark ? 'dark' : 'light',
      is_dark: dark,
      primary: String(colors.primary),
      secondary: String(colors.secondary),
    },
    actions: currentDetails.actions,
  };
}

function publicError(value: unknown, fallback: ChatViewPublicError) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return fallback;
  }
  const record = value as Record<string, unknown>;
  const keys = Object.keys(record);
  if (
    typeof record.code !== 'string' ||
    typeof record.message !== 'string' ||
    !keys.every((key) => ['code', 'message', 'retryable'].includes(key)) ||
    (record.retryable !== undefined && typeof record.retryable !== 'boolean')
  ) {
    return fallback;
  }
  return {
    code: record.code,
    message: record.message,
    ...(typeof record.retryable === 'boolean'
      ? { retryable: record.retryable }
      : {}),
  };
}

function applySnapshot(
  value: ViewSnapshot | undefined,
): ViewSnapshot | undefined {
  if (!value) return undefined;
  if (snapshot.value && value.revision < snapshot.value.revision) {
    return snapshot.value;
  }
  snapshot.value = value;
  return value;
}

function failureOutcome(
  error: ChatViewPublicError,
  nextSnapshot?: ViewSnapshot,
): ChatViewActionOutcome {
  const applied = applySnapshot(nextSnapshot);
  return {
    ok: false,
    receipt: applied ? { snapshot: applied } : {},
    error,
  };
}

function thrownFailure(error: unknown): ChatViewActionOutcome {
  if (error instanceof ChatViewRequestError) {
    return failureOutcome(
      {
        code: error.code || 'ACTION_FAILED',
        message: error.message || 'View action failed.',
        retryable: Boolean(error.retryable),
      },
      error.snapshot,
    );
  }
  if (error && typeof error === 'object' && !Array.isArray(error)) {
    const record = error as Record<string, unknown>;
    const code =
      typeof record.code === 'string' ? record.code : 'ACTION_FAILED';
    const message =
      typeof record.message === 'string'
        ? record.message
        : 'View action failed.';
    const retryable =
      typeof record.retryable === 'boolean' ? record.retryable : false;
    return failureOutcome(
      { code, message, retryable },
      parseViewSnapshot(record.snapshot),
    );
  }
  return failureOutcome({
    code: 'ACTION_FAILED',
    message: typeof error === 'string' ? error : 'View action failed.',
    retryable: false,
  });
}

async function handleAction(
  message: ChatViewActionMessage,
  signal: AbortSignal,
): Promise<ChatViewActionOutcome> {
  const currentDetails = details.value;
  const currentSnapshot = snapshot.value;
  if (!currentDetails || !currentSnapshot) {
    return failureOutcome({
      code: 'VIEW_UNAVAILABLE',
      message: 'This view is unavailable.',
      retryable: false,
    });
  }
  if (!currentDetails.actions.includes(message.action_id)) {
    return failureOutcome({
      code: 'ACTION_NOT_ALLOWED',
      message: 'This action is not declared by the view.',
      retryable: false,
    });
  }
  if (!runAction) {
    return failureOutcome({
      code: 'ACTION_FAILED',
      message: 'This chat cannot handle view actions.',
      retryable: false,
    });
  }
  try {
    const receipt = await runAction(
      currentDetails.id,
      {
        action_id: message.action_id,
        interaction_id: message.request_id,
        expected_revision: currentSnapshot.revision,
        data: message.data,
      },
      signal,
    );
    const nextSnapshot = parseViewSnapshot(receipt?.snapshot);
    const applied = applySnapshot(nextSnapshot);
    const receiptError = receipt?.error
      ? publicError(receipt.error, {
          code: 'ACTION_FAILED',
          message: 'View action failed.',
          retryable: false,
        })
      : null;
    const receiptPayload: Record<string, unknown> = {
      ...(receipt && typeof receipt === 'object' ? receipt : {}),
    };
    if (applied) receiptPayload.snapshot = applied;
    return {
      ok: receiptError === null,
      receipt: receiptPayload,
      error: receiptError,
    };
  } catch (error) {
    return thrownFailure(error);
  }
}

function clearExpiry(): void {
  if (expiryTimer !== null) {
    window.clearTimeout(expiryTimer);
    expiryTimer = null;
  }
}

function teardownChannel(notifyView: boolean): void {
  channel?.dispose(notifyView);
  channel = null;
  connected.value = false;
}

function failView(message = tm('pluginView.unavailable')): void {
  errorMessage.value = message;
  teardownChannel(false);
  clearExpiry();
  iframeSource.value = '';
}

function failProtocol(): void {
  failView(tm('pluginView.unavailable'));
}

function onViewDispose(): void {
  failView(tm('pluginView.unavailable'));
}

function scheduleExpiry(): void {
  const expiresAt = Date.parse(session.value?.expires_at || '');
  const remaining = expiresAt - Date.now();
  if (!Number.isFinite(remaining) || remaining <= 0) {
    failView(tm('pluginView.unavailable'));
    return;
  }
  expiryTimer = window.setTimeout(
    () => {
      failView(tm('pluginView.unavailable'));
    },
    Math.min(remaining, 2_147_000_000),
  );
}

function handleWindowMessage(event: MessageEvent<unknown>): void {
  const currentSession = session.value;
  const frameWindow = iframe.value?.contentWindow;
  if (!currentSession || !frameWindow || event.source !== frameWindow) return;
  const ready = parseChatViewReadyMessage(
    event.data,
    currentSession.instance_id,
    currentSession.handshake_nonce,
  );
  if (!ready) return;
  if (handshakeComplete || event.ports.length !== 0) {
    failProtocol();
    return;
  }
  handshakeComplete = true;
  const messageChannel = new MessageChannel();
  channel = new ChatViewHostChannel(
    messageChannel.port1,
    currentSession.instance_id,
    handleAction,
    onViewDispose,
    failProtocol,
  );
  try {
    // The sandboxed frame has an opaque origin, so a specific target origin
    // cannot be used. The handshake nonce and MessageChannel port keep the
    // one-time connect message scoped to this session.
    frameWindow.postMessage(
      createChatViewConnectMessage(
        currentSession.instance_id,
        currentSession.handshake_nonce,
      ),
      '*',
      [messageChannel.port2],
    );
    channel.sendContext(currentContext());
    connected.value = true;
  } catch {
    failProtocol();
  }
}

function handleIframeLoad(): void {
  if (!iframeSource.value) return;
  loadCount += 1;
  if (loadCount > 1) failProtocol();
}

async function initialize(): Promise<void> {
  const id = viewId.value;
  if (!id) {
    errorMessage.value = tm('pluginView.unavailable');
    return;
  }
  abortController = new AbortController();
  try {
    const loaded = await fetchChatViewDetails(id, abortController.signal);
    if (disposed) return;
    details.value = loaded;
    session.value = loaded.session;
    snapshot.value = {
      data: loaded.data,
      revision: loaded.revision,
    };
    const shellUrl = buildChatViewIframeUrl(loaded.session);
    iframeSource.value = shellUrl;
    scheduleExpiry();
  } catch (error) {
    if (disposed || abortController.signal.aborted) return;
    errorMessage.value = tm('pluginView.unavailable');
    console.error('Failed to load chat view:', error);
  }
}

watch(
  [
    locale,
    isDarkValue,
    () => theme.global.current.value.colors.primary,
    () => theme.global.current.value.colors.secondary,
  ],
  () => {
    if (!channel || !connected.value || disposed) return;
    try {
      channel.sendContext(currentContext());
    } catch {
      failProtocol();
    }
  },
);

onMounted(() => {
  window.addEventListener('message', handleWindowMessage);
  void initialize();
});

onBeforeUnmount(() => {
  disposed = true;
  abortController?.abort();
  abortController = null;
  clearExpiry();
  teardownChannel(false);
  window.removeEventListener('message', handleWindowMessage);
});
</script>

<style scoped>
.chat-view-card {
  width: 100%;
  margin: 8px 0;
  overflow: hidden;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 12px;
  background: rgba(var(--v-theme-on-surface), 0.02);
}

.chat-view-card__frame {
  display: block;
  width: 100%;
  height: 320px;
  border: 0;
  background: transparent;
}

.chat-view-card__fallback {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 12px 14px;
}

.chat-view-card__text {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 13px;
  line-height: 1.55;
  white-space: pre-wrap;
}

.chat-view-card__status {
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
}
</style>
