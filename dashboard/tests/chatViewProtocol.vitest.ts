import { afterEach, describe, expect, it, vi } from 'vitest';

const http = vi.hoisted(() => ({ fetchWithAuth: vi.fn() }));

vi.mock('@/api/http', () => ({
  fetchWithAuth: http.fetchWithAuth,
}));

import {
  CHAT_VIEW_MAX_PENDING,
  CHAT_VIEW_PROTOCOL,
  CHAT_VIEW_REQUEST_TIMEOUT_MS,
  ChatViewHostChannel,
  ChatViewProtocolError,
  createChatViewConnectMessage,
  parseChatViewReadyMessage,
  parseChatViewToHostMessage,
  validateChatViewContext,
  type ChatViewActionMessage,
  type ChatViewActionOutcome,
  type ChatViewContext,
} from '@/utils/chatViewProtocol';
import {
  buildChatViewIframeUrl,
  fetchChatViewDetails,
  parseChatViewDetails,
  parseViewSnapshot,
  streamViewAction,
} from '@/utils/chatViews';

class FakeMessagePort {
  readonly sent: Array<{ message: unknown; transfer?: Transferable[] }> = [];
  private listener: ((event: MessageEvent<unknown>) => void) | null = null;
  closed = false;

  addEventListener(_type: 'message', listener: EventListener) {
    this.listener = listener as (event: MessageEvent<unknown>) => void;
  }

  removeEventListener() {
    this.listener = null;
  }

  start() {}

  close() {
    this.closed = true;
  }

  postMessage(message: unknown, transfer?: Transferable[]) {
    this.sent.push({ message, transfer });
  }

  dispatch(message: unknown) {
    this.listener?.(new MessageEvent('message', { data: message }));
  }
}

const instanceId = 'instance-1';
const nonce = 'nonce-1';

function context(overrides: Record<string, unknown> = {}) {
  return {
    protocol_version: 1 as const,
    view_id: 'view-1',
    instance_id: instanceId,
    plugin_name: 'plugin',
    plugin_display_name: 'Plugin',
    view_name: 'card',
    title: 'Card',
    revision: 1,
    data: { count: 1 },
    text: 'Fallback',
    expires_at: '2026-07-17T12:00:00Z',
    locale: 'en-US',
    theme: {
      mode: 'dark',
      is_dark: true,
      primary: '#6750a4',
      secondary: '#625b71',
    },
    actions: ['approve'],
    ...overrides,
  };
}

function actionMessage(overrides: Record<string, unknown> = {}) {
  return {
    protocol_version: 1 as const,
    instance_id: instanceId,
    kind: 'action',
    request_id: 'request-1',
    action_id: 'approve',
    data: { choice: 'yes' },
    ...overrides,
  };
}

function outcome(
  overrides: Partial<ChatViewActionOutcome> = {},
): ChatViewActionOutcome {
  return {
    ok: true,
    receipt: { snapshot: { data: {}, revision: 2 } },
    error: null,
    ...overrides,
  };
}

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('chat view protocol', () => {
  it('accepts only the exact ready and connect handshake schema', () => {
    const ready = {
      protocol: CHAT_VIEW_PROTOCOL,
      version: 1,
      kind: 'ready',
      instance_id: instanceId,
      nonce,
    };
    expect(parseChatViewReadyMessage(ready, instanceId, nonce)).toEqual(ready);
    expect(
      parseChatViewReadyMessage({ ...ready, unexpected: true }, instanceId, nonce),
    ).toBeNull();
    expect(parseChatViewReadyMessage(ready, instanceId, 'wrong')).toBeNull();
    expect(
      parseChatViewReadyMessage({ ...ready, protocol: 'other' }, instanceId, nonce),
    ).toBeNull();
    expect(createChatViewConnectMessage(instanceId, nonce)).toEqual({
      protocol: CHAT_VIEW_PROTOCOL,
      version: 1,
      kind: 'connect',
      instance_id: instanceId,
      nonce,
    });
  });

  it('validates context and every view-to-host message variant', () => {
    expect(validateChatViewContext(context(), instanceId)).toBe(true);
    expect(
      validateChatViewContext({ ...context(), unexpected: true }, instanceId),
    ).toBe(false);
    expect(
      validateChatViewContext(context({ revision: 0 }), instanceId),
    ).toBe(false);
    expect(
      parseChatViewToHostMessage(actionMessage(), instanceId),
    ).toMatchObject({ kind: 'action', action_id: 'approve' });
    expect(
      parseChatViewToHostMessage(
        { protocol_version: 1, instance_id: instanceId, kind: 'dispose' },
        instanceId,
      ),
    ).toEqual({
      protocol_version: 1,
      instance_id: instanceId,
      kind: 'dispose',
    });

    for (const bad of [
      { ...actionMessage(), unexpected: true },
      { ...actionMessage(), protocol_version: 2 },
      { ...actionMessage(), instance_id: 'other' },
      { ...actionMessage(), action_id: 'Bad Action' },
      { ...actionMessage(), request_id: '' },
      { ...actionMessage(), data: 'x'.repeat(64 * 1024 + 1) },
      { protocol_version: 1, instance_id: instanceId, kind: 'unknown' },
    ]) {
      expect(() => parseChatViewToHostMessage(bad, instanceId)).toThrow(
        ChatViewProtocolError,
      );
    }
  });

  it('sends context, handles actions once, and rejects duplicates', async () => {
    const port = new FakeMessagePort();
    const onAction = vi.fn(async () => outcome());
    const protocolError = vi.fn();
    const channel = new ChatViewHostChannel(
      port as unknown as MessagePort,
      instanceId,
      onAction,
      vi.fn(),
      protocolError,
    );

    channel.sendContext(context() as unknown as ChatViewContext);
    expect(port.sent.at(-1)?.message).toMatchObject({
      kind: 'context',
      protocol_version: 1,
      instance_id: instanceId,
    });
    expect(() =>
      channel.sendContext(context({ instance_id: 'other' }) as unknown as ChatViewContext),
    ).toThrow(ChatViewProtocolError);

    port.dispatch(actionMessage());
    await Promise.resolve();
    await Promise.resolve();
    expect(onAction).toHaveBeenCalledOnce();
    expect(onAction.mock.calls[0][0]).toMatchObject({
      kind: 'action',
      request_id: 'request-1',
    });
    expect(onAction.mock.calls[0][1]).toBeInstanceOf(AbortSignal);
    expect(port.sent.at(-1)?.message).toMatchObject({
      kind: 'action_result',
      request_id: 'request-1',
      ok: true,
      receipt: { snapshot: { data: {}, revision: 2 } },
      error: null,
    });

    port.dispatch(actionMessage());
    expect(protocolError).toHaveBeenCalledOnce();
    expect(onAction).toHaveBeenCalledOnce();

    port.dispatch({ ...actionMessage(), kind: 'unknown' });
    expect(protocolError).toHaveBeenCalledTimes(2);
    channel.dispose();
    expect(port.closed).toBe(true);
    expect(port.sent.at(-1)?.message).toMatchObject({ kind: 'dispose' });
  });

  it('limits pending requests and maps thrown or malformed outcomes', async () => {
    const port = new FakeMessagePort();
    const protocolError = vi.fn();
    const channel = new ChatViewHostChannel(
      port as unknown as MessagePort,
      instanceId,
      () => new Promise(() => undefined),
      vi.fn(),
      protocolError,
    );
    for (let index = 0; index < CHAT_VIEW_MAX_PENDING; index += 1) {
      port.dispatch(actionMessage({ request_id: `request-${index}` }));
    }
    port.dispatch(actionMessage({ request_id: 'overflow' }));
    expect(protocolError).toHaveBeenCalledOnce();
    channel.dispose();

    const rejecting = new FakeMessagePort();
    const failed = new ChatViewHostChannel(
      rejecting as unknown as MessagePort,
      instanceId,
      async () => {
        throw new Error('boom');
      },
      vi.fn(),
      vi.fn(),
    );
    rejecting.dispatch(actionMessage());
    await Promise.resolve();
    await Promise.resolve();
    expect(rejecting.sent.at(-1)?.message).toMatchObject({
      kind: 'action_result',
      ok: false,
      receipt: {},
      error: { code: 'ACTION_FAILED' },
    });

    const malformed = new FakeMessagePort();
    const mapped = new ChatViewHostChannel(
      malformed as unknown as MessagePort,
      instanceId,
      async () =>
        outcome({
          ok: false,
          error: { code: 'BAD', message: 'bad', extra: true } as never,
        }),
      vi.fn(),
      vi.fn(),
    );
    malformed.dispatch(actionMessage());
    await Promise.resolve();
    await Promise.resolve();
    expect(malformed.sent.at(-1)?.message).toMatchObject({
      ok: false,
      error: { code: 'ACTION_FAILED' },
    });
    mapped.dispose(false);
    failed.dispose(false);
  });

  it('reports an unknown outcome at the fixed timeout and aborts the action', async () => {
    vi.useFakeTimers();
    const port = new FakeMessagePort();
    const onAction = vi.fn(
      (_message: ChatViewActionMessage, _signal: AbortSignal) =>
        new Promise<ChatViewActionOutcome>(() => undefined),
    );
    const channel = new ChatViewHostChannel(
      port as unknown as MessagePort,
      instanceId,
      onAction,
      vi.fn(),
      vi.fn(),
    );

    port.dispatch(actionMessage());
    expect(onAction).toHaveBeenCalledOnce();
    const signal = onAction.mock.calls[0][1];
    expect(signal.aborted).toBe(false);
    vi.advanceTimersByTime(CHAT_VIEW_REQUEST_TIMEOUT_MS);
    expect(signal.aborted).toBe(true);
    expect(port.sent.at(-1)?.message).toMatchObject({
      kind: 'action_result',
      request_id: 'request-1',
      ok: false,
      error: { code: 'ACTION_OUTCOME_UNKNOWN', retryable: true },
    });
    channel.dispose();
  });

  it('delivers view dispose and ignores work after dispose', async () => {
    const port = new FakeMessagePort();
    const onViewDispose = vi.fn();
    const onAction = vi.fn(async () => outcome());
    const channel = new ChatViewHostChannel(
      port as unknown as MessagePort,
      instanceId,
      onAction,
      onViewDispose,
      vi.fn(),
    );
    port.dispatch({ protocol_version: 1, instance_id: instanceId, kind: 'dispose' });
    expect(onViewDispose).toHaveBeenCalledOnce();
    expect(port.closed).toBe(true);
    port.dispatch(actionMessage());
    expect(onAction).not.toHaveBeenCalled();
    channel.dispose();
  });
});

function jsonResponse(
  body: unknown,
  init: { ok?: boolean; status?: number; contentType?: string } = {},
) {
  const status = init.status ?? 200;
  return {
    ok: init.ok ?? true,
    status,
    headers: {
      get: (name: string) =>
        name.toLowerCase() === 'content-type'
          ? (init.contentType ?? 'application/json')
          : null,
    },
    json: async () => body,
  };
}

function sseResponse(chunks: string[]) {
  const encoder = new TextEncoder();
  const reader = {
    index: 0,
    async read() {
      if (this.index >= chunks.length) return { value: undefined, done: true };
      const value = encoder.encode(chunks[this.index]);
      this.index += 1;
      return { value, done: false };
    },
    releaseLock: vi.fn(),
  };
  return {
    ok: true,
    status: 200,
    headers: { get: () => 'text/event-stream' },
    body: { getReader: () => reader },
    json: async () => ({}),
  };
}

function detailsPayload(overrides: Record<string, unknown> = {}) {
  return {
    status: 'ok',
    data: {
      id: 'view-1',
      name: 'card',
      title: 'Card',
      description: 'Card description',
      target: 'chat_message',
      data: { count: 1 },
      revision: 2,
      text: 'Fallback',
      actions: ['approve'],
      plugin: { name: 'plugin', display_name: 'Plugin' },
      session: {
        protocol_version: 1,
        instance_id: instanceId,
        iframe_url: '/api/chat-views/v1/sessions/handle-1',
        handshake_nonce: nonce,
        expires_at: '2026-07-17T12:00:00Z',
      },
      ...overrides,
    },
  };
}

describe('chat views client', () => {
  it('parses snapshots and details strictly', () => {
    expect(parseViewSnapshot({ data: { a: 1 }, revision: 2 })).toEqual({
      data: { a: 1 },
      revision: 2,
    });
    expect(parseViewSnapshot({ data: [], revision: 2 })).toBeUndefined();
    expect(parseViewSnapshot({ data: {}, revision: 0 })).toBeUndefined();
    expect(parseViewSnapshot(null)).toBeUndefined();

    const parsed = parseChatViewDetails(detailsPayload().data);
    expect(parsed.title).toBe('Card');
    expect(parsed.plugin.display_name).toBe('Plugin');
    expect(parsed.session.handshake_nonce).toBe(nonce);

    for (const bad of [
      null,
      { ...detailsPayload().data, revision: 0 },
      detailsPayload({ plugin: null }).data,
      detailsPayload({ session: { ...detailsPayload().data.session, protocol_version: 2 } }).data,
      detailsPayload({ session: { ...detailsPayload().data.session, instance_id: '' } }).data,
      detailsPayload({ actions: [1] }).data,
    ]) {
      expect(() => parseChatViewDetails(bad)).toThrow(
        'Invalid chat view response',
      );
    }
  });

  it('builds iframe URLs only for same-origin session shells', () => {
    const session = parseChatViewDetails(detailsPayload().data).session;
    const url = new URL(buildChatViewIframeUrl(session));
    expect(url.origin).toBe(window.location.origin);
    expect(url.pathname).toBe('/api/chat-views/v1/sessions/handle-1');
    expect(url.hash).toBe(
      `#instance=${instanceId}&channel=${nonce}`,
    );

    for (const iframe_url of [
      'https://evil.example/api/chat-views/v1/sessions/handle-1',
      '/api/chat-views/v1/other/handle-1',
      '/api/chat-views/v1/sessions/handle-1?token=1',
      '/api/chat-views/v1/sessions/handle-1#fragment',
    ]) {
      expect(() =>
        buildChatViewIframeUrl({ ...session, iframe_url }),
      ).toThrow('Invalid chat view session URL');
    }
  });

  it('fetches details and maps error envelopes', async () => {
    http.fetchWithAuth.mockResolvedValueOnce(jsonResponse(detailsPayload()));
    const details = await fetchChatViewDetails('view 1');
    expect(http.fetchWithAuth).toHaveBeenCalledWith(
      '/api/v1/chat/views/view%201',
      { signal: undefined },
    );
    expect(details.id).toBe('view-1');

    http.fetchWithAuth.mockResolvedValueOnce(
      jsonResponse(
        { status: 'error', code: 'FORBIDDEN', message: 'Denied' },
        { ok: false, status: 403 },
      ),
    );
    await expect(fetchChatViewDetails('view-1')).rejects.toMatchObject({
      name: 'ChatViewRequestError',
      code: 'FORBIDDEN',
      message: 'Denied',
    });

    http.fetchWithAuth.mockResolvedValueOnce(
      jsonResponse(null, { ok: false, status: 500 }),
    );
    await expect(fetchChatViewDetails('view-1')).rejects.toMatchObject({
      code: 'VIEW_UNAVAILABLE',
    });

    http.fetchWithAuth.mockResolvedValueOnce(
      jsonResponse({ status: 'error', data: null }),
    );
    await expect(fetchChatViewDetails('view-1')).rejects.toThrow(
      'Invalid chat view response',
    );
  });

  it('streams an action and resolves on the receipt frame', async () => {
    const payloads: unknown[] = [];
    const onEnd = vi.fn();
    http.fetchWithAuth.mockResolvedValueOnce(
      sseResponse([
        'data: {"type":"plain","data":"partial"}\n\n',
        'data: {"type":"ui_action_result","data":{"snapshot":{"data":{"count":2},"revision":2}}}\n\n',
        'data: [DONE]\n\n',
      ]),
    );
    const receipt = await streamViewAction(
      'view-1',
      {
        action_id: 'approve',
        interaction_id: 'request-1',
        expected_revision: 1,
        data: { choice: 'yes' },
      },
      (payload) => payloads.push(payload),
      onEnd,
    );
    expect(receipt).toEqual({
      snapshot: { data: { count: 2 }, revision: 2 },
    });
    expect(payloads).toEqual([{ type: 'plain', data: 'partial' }]);
    await Promise.resolve();
    await Promise.resolve();
    expect(onEnd).toHaveBeenCalledOnce();
  });

  it('maps non-stream errors and falls back to fetching the outcome', async () => {
    const input = {
      action_id: 'approve',
      interaction_id: 'request-1',
      expected_revision: 1,
      data: {},
    };
    http.fetchWithAuth.mockResolvedValueOnce(
      jsonResponse(
        {
          status: 'error',
          code: 'REVISION_CONFLICT',
          message: 'Stale view',
          snapshot: { data: { count: 3 }, revision: 3 },
        },
        { ok: false, status: 409 },
      ),
    );
    await expect(
      streamViewAction('view-1', input, vi.fn(), vi.fn()),
    ).rejects.toMatchObject({
      name: 'ChatViewRequestError',
      code: 'ACTION_FAILED',
      snapshot: { data: { count: 3 }, revision: 3 },
    });

    http.fetchWithAuth.mockResolvedValueOnce(
      jsonResponse(
        { status: 'error', message: 'Bad input' },
        { ok: false, status: 422 },
      ),
    );
    await expect(
      streamViewAction('view-1', input, vi.fn(), vi.fn()),
    ).rejects.toMatchObject({ code: 'INVALID_INPUT' });

    http.fetchWithAuth.mockResolvedValueOnce(jsonResponse({ ok: true }));
    const direct = await streamViewAction('view-1', input, vi.fn(), vi.fn());
    expect(direct).toEqual({ ok: true });

    http.fetchWithAuth.mockResolvedValueOnce(sseResponse([]));
    http.fetchWithAuth.mockResolvedValueOnce(jsonResponse({ ok: true }));
    expect(await streamViewAction('view-1', input, vi.fn(), vi.fn())).toEqual({
      ok: true,
    });

    http.fetchWithAuth.mockResolvedValueOnce(sseResponse([]));
    http.fetchWithAuth.mockResolvedValueOnce(
      jsonResponse(
        { status: 'error', code: 'ACTION_NOT_FOUND', message: 'Missing' },
        { ok: false, status: 404 },
      ),
    );
    await expect(
      streamViewAction('view-1', input, vi.fn(), vi.fn()),
    ).rejects.toMatchObject({ code: 'ACTION_NOT_FOUND', message: 'Missing' });
  });
});
