export const CHAT_VIEW_PROTOCOL = 'astrbot.chat-view' as const;
export const CHAT_VIEW_PROTOCOL_VERSION = 1 as const;
export const CHAT_VIEW_MAX_PENDING = 8;
export const CHAT_VIEW_MAX_JSON_BYTES = 64 * 1024;
export const CHAT_VIEW_REQUEST_TIMEOUT_MS = 150_000;

const encoder = new TextEncoder();
const actionIdPattern = /^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$/;

export interface ChatViewTheme {
  mode: string;
  is_dark: boolean;
  primary: string;
  secondary: string;
}

export interface ChatViewContext {
  protocol_version: 1;
  view_id: string;
  instance_id: string;
  plugin_name: string;
  plugin_display_name: string;
  view_name: string;
  title: string;
  revision: number;
  data: Record<string, unknown>;
  text: string;
  expires_at: string;
  locale: string;
  theme: ChatViewTheme;
  actions: string[];
}

export interface ChatViewReadyMessage {
  protocol: typeof CHAT_VIEW_PROTOCOL;
  version: 1;
  kind: 'ready';
  instance_id: string;
  nonce: string;
}

export interface ChatViewConnectMessage {
  protocol: typeof CHAT_VIEW_PROTOCOL;
  version: 1;
  kind: 'connect';
  instance_id: string;
  nonce: string;
}

export interface ChatViewPublicError {
  code: string;
  message: string;
  retryable?: boolean;
}

export interface ChatViewActionMessage {
  protocol_version: 1;
  instance_id: string;
  kind: 'action';
  request_id: string;
  action_id: string;
  data: unknown;
}

export type ChatViewToHostMessage =
  | ChatViewActionMessage
  | {
      protocol_version: 1;
      instance_id: string;
      kind: 'dispose';
    };

export interface ChatViewActionOutcome {
  ok: boolean;
  receipt: Record<string, unknown>;
  error: ChatViewPublicError | null;
}

export class ChatViewProtocolError extends Error {
  constructor(message = 'Chat view protocol error') {
    super(message);
    this.name = 'ChatViewProtocolError';
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function hasExactKeys(
  value: Record<string, unknown>,
  expectedKeys: readonly string[],
): boolean {
  const actualKeys = Object.keys(value);
  if (actualKeys.length !== expectedKeys.length) return false;
  const expected = new Set(expectedKeys);
  return (
    expected.size === actualKeys.length &&
    actualKeys.every((key) => expected.has(key))
  );
}

function jsonByteSize(value: unknown): number {
  try {
    const serialized = JSON.stringify(value);
    return encoder.encode(serialized).length;
  } catch {
    return Number.POSITIVE_INFINITY;
  }
}

function requireString(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= 512;
}

export function parseChatViewReadyMessage(
  value: unknown,
  expectedInstanceId: string,
  expectedNonce: string,
): ChatViewReadyMessage | null {
  if (
    !isRecord(value) ||
    !hasExactKeys(value, [
      'protocol',
      'version',
      'kind',
      'instance_id',
      'nonce',
    ]) ||
    value.protocol !== CHAT_VIEW_PROTOCOL ||
    value.version !== CHAT_VIEW_PROTOCOL_VERSION ||
    value.kind !== 'ready' ||
    value.instance_id !== expectedInstanceId ||
    value.nonce !== expectedNonce
  ) {
    return null;
  }
  return {
    protocol: CHAT_VIEW_PROTOCOL,
    version: CHAT_VIEW_PROTOCOL_VERSION,
    kind: 'ready',
    instance_id: expectedInstanceId,
    nonce: expectedNonce,
  };
}

export function createChatViewConnectMessage(
  instanceId: string,
  nonce: string,
): ChatViewConnectMessage {
  return {
    protocol: CHAT_VIEW_PROTOCOL,
    version: CHAT_VIEW_PROTOCOL_VERSION,
    kind: 'connect',
    instance_id: instanceId,
    nonce,
  };
}

export function parseChatViewToHostMessage(
  value: unknown,
  instanceId: string,
): ChatViewToHostMessage {
  if (
    !isRecord(value) ||
    value.protocol_version !== CHAT_VIEW_PROTOCOL_VERSION ||
    value.instance_id !== instanceId
  ) {
    throw new ChatViewProtocolError();
  }
  if (
    value.kind === 'dispose' &&
    hasExactKeys(value, ['protocol_version', 'instance_id', 'kind'])
  ) {
    return {
      protocol_version: CHAT_VIEW_PROTOCOL_VERSION,
      instance_id: instanceId,
      kind: 'dispose',
    };
  }
  if (
    value.kind === 'action' &&
    hasExactKeys(value, [
      'protocol_version',
      'instance_id',
      'kind',
      'request_id',
      'action_id',
      'data',
    ]) &&
    requireString(value.request_id) &&
    value.request_id.length <= 100 &&
    typeof value.action_id === 'string' &&
    actionIdPattern.test(value.action_id) &&
    value.action_id.length <= 200 &&
    jsonByteSize(value.data) <= CHAT_VIEW_MAX_JSON_BYTES
  ) {
    return {
      protocol_version: CHAT_VIEW_PROTOCOL_VERSION,
      instance_id: instanceId,
      kind: 'action',
      request_id: value.request_id,
      action_id: value.action_id,
      data: value.data ?? null,
    };
  }
  throw new ChatViewProtocolError();
}

export function validateChatViewContext(
  value: unknown,
  instanceId: string,
): value is ChatViewContext {
  return (
    isRecord(value) &&
    hasExactKeys(value, [
      'protocol_version',
      'view_id',
      'instance_id',
      'plugin_name',
      'plugin_display_name',
      'view_name',
      'title',
      'revision',
      'data',
      'text',
      'expires_at',
      'locale',
      'theme',
      'actions',
    ]) &&
    value.protocol_version === CHAT_VIEW_PROTOCOL_VERSION &&
    value.instance_id === instanceId &&
    typeof value.view_id === 'string' &&
    typeof value.plugin_name === 'string' &&
    typeof value.plugin_display_name === 'string' &&
    typeof value.view_name === 'string' &&
    typeof value.title === 'string' &&
    Number.isInteger(value.revision) &&
    Number(value.revision) >= 1 &&
    isRecord(value.data) &&
    typeof value.text === 'string' &&
    typeof value.expires_at === 'string' &&
    typeof value.locale === 'string' &&
    isRecord(value.theme) &&
    hasExactKeys(value.theme, ['mode', 'is_dark', 'primary', 'secondary']) &&
    typeof value.theme.mode === 'string' &&
    typeof value.theme.is_dark === 'boolean' &&
    typeof value.theme.primary === 'string' &&
    typeof value.theme.secondary === 'string' &&
    Array.isArray(value.actions) &&
    value.actions.every((item) => typeof item === 'string')
  );
}

function publicError(value: unknown, fallback: ChatViewPublicError) {
  if (!isRecord(value)) return fallback;
  const keys = Object.keys(value);
  if (
    !keys.includes('code') ||
    !keys.includes('message') ||
    !keys.every((key) => ['code', 'message', 'retryable'].includes(key)) ||
    typeof value.code !== 'string' ||
    typeof value.message !== 'string' ||
    (value.retryable !== undefined && typeof value.retryable !== 'boolean')
  ) {
    return fallback;
  }
  return {
    code: value.code,
    message: value.message,
    ...(typeof value.retryable === 'boolean'
      ? { retryable: value.retryable }
      : {}),
  };
}

export class ChatViewHostChannel {
  private readonly pending = new Map<string, AbortController>();
  private readonly completed = new Set<string>();
  private disposed = false;

  constructor(
    private readonly port: MessagePort,
    private readonly instanceId: string,
    private readonly onAction: (
      message: ChatViewActionMessage,
      signal: AbortSignal,
    ) => Promise<ChatViewActionOutcome>,
    private readonly onViewDispose: () => void,
    private readonly onProtocolError: () => void,
  ) {
    this.port.addEventListener('message', this.handleMessage);
    this.port.start();
  }

  sendContext(context: ChatViewContext): void {
    if (this.disposed || !validateChatViewContext(context, this.instanceId)) {
      throw new ChatViewProtocolError();
    }
    this.port.postMessage({
      protocol_version: CHAT_VIEW_PROTOCOL_VERSION,
      instance_id: this.instanceId,
      kind: 'context',
      context,
    });
  }

  dispose(notifyView = true): void {
    if (this.disposed) return;
    this.disposed = true;
    for (const controller of this.pending.values()) controller.abort();
    this.pending.clear();
    if (notifyView) {
      this.port.postMessage({
        protocol_version: CHAT_VIEW_PROTOCOL_VERSION,
        instance_id: this.instanceId,
        kind: 'dispose',
      });
    }
    this.port.removeEventListener('message', this.handleMessage);
    this.port.close();
  }

  private readonly handleMessage = (event: MessageEvent<unknown>): void => {
    if (this.disposed) return;
    let message: ChatViewToHostMessage;
    try {
      message = parseChatViewToHostMessage(event.data, this.instanceId);
    } catch {
      this.onProtocolError();
      return;
    }
    if (message.kind === 'dispose') {
      this.dispose(false);
      this.onViewDispose();
      return;
    }
    if (
      this.pending.has(message.request_id) ||
      this.completed.has(message.request_id) ||
      this.pending.size >= CHAT_VIEW_MAX_PENDING
    ) {
      this.onProtocolError();
      return;
    }
    const controller = new AbortController();
    this.pending.set(message.request_id, controller);
    const timeout = window.setTimeout(() => {
      if (!this.pending.delete(message.request_id)) return;
      this.rememberCompleted(message.request_id);
      controller.abort();
      this.sendFailure(message.request_id, {
        code: 'ACTION_OUTCOME_UNKNOWN',
        message: 'The action outcome is unknown.',
        retryable: true,
      });
    }, CHAT_VIEW_REQUEST_TIMEOUT_MS);
    void this.onAction(message, controller.signal)
      .then((outcome) => {
        if (!this.pending.delete(message.request_id)) return;
        this.rememberCompleted(message.request_id);
        if (this.disposed) return;
        const error = outcome.error
          ? publicError(outcome.error, {
              code: 'ACTION_FAILED',
              message: 'View action failed',
              retryable: false,
            })
          : null;
        this.port.postMessage({
          protocol_version: CHAT_VIEW_PROTOCOL_VERSION,
          instance_id: this.instanceId,
          kind: 'action_result',
          request_id: message.request_id,
          ok: outcome.ok && error === null,
          receipt: outcome.receipt,
          error,
        });
      })
      .catch(() => {
        if (!this.pending.delete(message.request_id)) return;
        this.rememberCompleted(message.request_id);
        this.sendFailure(message.request_id, {
          code: 'ACTION_FAILED',
          message: 'View action failed',
          retryable: false,
        });
      })
      .finally(() => {
        window.clearTimeout(timeout);
      });
  };

  private sendFailure(requestId: string, error: ChatViewPublicError): void {
    if (this.disposed) return;
    this.port.postMessage({
      protocol_version: CHAT_VIEW_PROTOCOL_VERSION,
      instance_id: this.instanceId,
      kind: 'action_result',
      request_id: requestId,
      ok: false,
      receipt: {},
      error,
    });
  }

  private rememberCompleted(requestId: string): void {
    this.completed.add(requestId);
    if (this.completed.size > CHAT_VIEW_MAX_PENDING * 4) {
      const oldest = this.completed.values().next().value;
      if (oldest) this.completed.delete(oldest);
    }
  }
}
