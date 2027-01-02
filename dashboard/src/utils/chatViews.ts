import type { InjectionKey } from 'vue';
import type { StreamPayload } from '@/domain/chat';
import { fetchWithAuth } from '@/api/http';

export interface ViewActionInput {
  action_id: string;
  interaction_id: string;
  expected_revision: number;
  data: unknown;
}

export interface ViewSnapshot {
  data: Record<string, unknown>;
  revision: number;
}

export interface ViewReceipt {
  view_id?: string;
  interaction_id?: string;
  snapshot?: ViewSnapshot;
  error?: { code: string; message: string; retryable?: boolean } | null;
  [key: string]: unknown;
}

export type ViewActionHandler = (
  id: string,
  input: ViewActionInput,
  signal?: AbortSignal,
) => Promise<ViewReceipt>;

export const viewActionKey: InjectionKey<ViewActionHandler> =
  Symbol('chat-view-action');

export interface ChatViewSession {
  protocol_version: 1;
  instance_id: string;
  iframe_url: string;
  handshake_nonce: string;
  expires_at: string;
}

export interface ChatViewDetails {
  id: string;
  name: string;
  title: string;
  description: string;
  target: string;
  data: Record<string, unknown>;
  revision: number;
  text: string;
  actions: string[];
  plugin: {
    name: string;
    display_name: string;
  };
  session: ChatViewSession;
}

export class ChatViewRequestError extends Error {
  constructor(
    message: string,
    readonly code: string,
    readonly snapshot?: ViewSnapshot,
    readonly retryable = false,
  ) {
    super(message);
    this.name = 'ChatViewRequestError';
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

export function parseViewSnapshot(value: unknown): ViewSnapshot | undefined {
  if (!isRecord(value) || !isRecord(value.data)) return undefined;
  if (!Number.isInteger(value.revision) || Number(value.revision) < 1)
    return undefined;
  return {
    data: value.data,
    revision: Number(value.revision),
  };
}

export function parseChatViewDetails(value: unknown): ChatViewDetails {
  if (!isRecord(value)) throw new Error('Invalid chat view response');
  const plugin = isRecord(value.plugin) ? value.plugin : null;
  const session = isRecord(value.session) ? value.session : null;
  if (
    typeof value.id !== 'string' ||
    typeof value.name !== 'string' ||
    typeof value.title !== 'string' ||
    typeof value.description !== 'string' ||
    typeof value.target !== 'string' ||
    !isRecord(value.data) ||
    !Number.isInteger(value.revision) ||
    Number(value.revision) < 1 ||
    typeof value.text !== 'string' ||
    !Array.isArray(value.actions) ||
    !value.actions.every((item) => typeof item === 'string') ||
    !plugin ||
    typeof plugin.name !== 'string' ||
    typeof plugin.display_name !== 'string' ||
    !session
  ) {
    throw new Error('Invalid chat view response');
  }
  if (
    session.protocol_version !== 1 ||
    typeof session.instance_id !== 'string' ||
    !session.instance_id ||
    typeof session.iframe_url !== 'string' ||
    typeof session.handshake_nonce !== 'string' ||
    !session.handshake_nonce ||
    typeof session.expires_at !== 'string'
  ) {
    throw new Error('Invalid chat view response');
  }
  return {
    id: value.id,
    name: value.name,
    title: value.title,
    description: value.description,
    target: value.target,
    data: value.data,
    revision: Number(value.revision),
    text: value.text,
    actions: value.actions,
    plugin: {
      name: plugin.name,
      display_name: plugin.display_name,
    },
    session: {
      protocol_version: 1,
      instance_id: session.instance_id,
      iframe_url: session.iframe_url,
      handshake_nonce: session.handshake_nonce,
      expires_at: session.expires_at,
    },
  };
}

export function buildChatViewIframeUrl(session: ChatViewSession): string {
  const shell = new URL(session.iframe_url, window.location.origin);
  if (
    shell.origin !== window.location.origin ||
    !shell.pathname.startsWith('/api/chat-views/v1/sessions/') ||
    shell.search ||
    shell.hash
  ) {
    throw new Error('Invalid chat view session URL');
  }
  shell.hash = new URLSearchParams({
    instance: session.instance_id,
    channel: session.handshake_nonce,
  }).toString();
  return shell.href;
}

export async function fetchChatViewDetails(
  viewId: string,
  signal?: AbortSignal,
): Promise<ChatViewDetails> {
  const response = await fetchWithAuth(
    `/api/v1/chat/views/${encodeURIComponent(viewId)}`,
    { signal },
  );
  if (!response.ok) {
    const result = await response.json().catch(() => null);
    const code =
      isRecord(result) && typeof result.code === 'string'
        ? result.code
        : 'VIEW_UNAVAILABLE';
    const message =
      isRecord(result) && typeof result.message === 'string'
        ? result.message
        : 'This view is unavailable.';
    throw new ChatViewRequestError(message, code);
  }
  const payload = await response.json();
  if (
    !isRecord(payload) ||
    payload.status === 'error' ||
    !isRecord(payload.data)
  )
    throw new Error('Invalid chat view response');
  return parseChatViewDetails(payload.data);
}

/** Keep streaming chat output after the action receipt resolves the SDK call. */
export function streamViewAction(
  viewId: string,
  input: ViewActionInput,
  onPayload: (payload: StreamPayload) => void,
  onEnd: () => void,
  signal?: AbortSignal,
): Promise<ViewReceipt> {
  return new Promise((resolve, reject) => {
    let acknowledged = false;
    const receive = (payload: StreamPayload & { data?: ViewReceipt }) => {
      if (payload.type === 'ui_action_result') {
        acknowledged = true;
        resolve(payload.data ?? {});
      } else {
        onPayload(payload);
      }
    };
    void (async () => {
      try {
        const response = await fetchWithAuth(
          `/api/v1/chat/views/${encodeURIComponent(viewId)}/actions`,
          {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(input),
            ...(signal ? { signal } : {}),
          },
        );
        if (
          !response.headers.get('content-type')?.includes('text/event-stream')
        ) {
          const result = await response.json();
          if (!response.ok) {
            const snapshot = parseViewSnapshot(result?.snapshot);
            throw new ChatViewRequestError(
              result.message || 'View action failed.',
              response.status === 422 ? 'INVALID_INPUT' : 'ACTION_FAILED',
              snapshot,
            );
          }
          acknowledged = true;
          resolve(result);
          return;
        }
        if (!response.ok || !response.body)
          throw new Error('View action stream unavailable.');
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let pending = '';
        try {
          while (true) {
            const { value, done } = await reader.read();
            pending += decoder.decode(value, { stream: !done });
            pending = pending.replace(/\r\n/g, '\n');
            let boundary: number;
            while ((boundary = pending.indexOf('\n\n')) >= 0) {
              const frame = pending.slice(0, boundary);
              pending = pending.slice(boundary + 2);
              const data = frame
                .split('\n')
                .filter((line) => line.startsWith('data:'))
                .map((line) => line.slice(5).trimStart())
                .join('\n');
              if (data && data !== '[DONE]') receive(JSON.parse(data));
            }
            if (done) break;
          }
        } finally {
          reader.releaseLock();
        }
        if (!acknowledged) {
          const status = await fetchWithAuth(
            `/api/v1/chat/views/${encodeURIComponent(
              viewId,
            )}/actions/${encodeURIComponent(input.interaction_id)}`,
            ...(signal ? [{ signal }] : []),
          );
          const outcome = await status.json();
          if (status.ok) resolve(outcome);
          else
            throw new ChatViewRequestError(
              outcome.message || 'The action outcome is unknown.',
              typeof outcome.code === 'string'
                ? outcome.code
                : 'ACTION_OUTCOME_UNKNOWN',
              parseViewSnapshot(outcome.snapshot),
            );
        }
      } catch (error) {
        if (!acknowledged)
          reject(error instanceof Error ? error : new Error(String(error)));
        else
          onPayload({ type: 'error', data: String((error as Error).message) });
      } finally {
        onEnd();
      }
    })();
  });
}
