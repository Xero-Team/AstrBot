import { mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, ref } from 'vue';

const testState = vi.hoisted(() => ({
  sockets: [] as MockWebSocket[],
  getSession: vi.fn(),
}));
const http = vi.hoisted(() => ({ fetchWithAuth: vi.fn() }));

vi.mock('@/api/v1', () => ({
  chatApi: {
    sendStreamUrl: () => '/api/v1/chat/stream',
    resumeRunStreamUrl: (runId: string) => `/api/v1/chat/runs/${runId}/stream`,
    unifiedWebSocketUrl: () => 'ws://example.test/unified-chat',
    regenerateMessageUrl: (sessionId: string, messageId: string | number) =>
      `/api/v1/chat/sessions/${sessionId}/messages/${messageId}/regenerate`,
    getSession: testState.getSession,
    stopSession: vi.fn(),
  },
  fileApi: {},
}));

vi.mock('@/api/http', () => ({
  fetchWithAuth: http.fetchWithAuth,
}));

import { useMessages } from '@/composables/useMessages';

class MockWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;

  readonly CONNECTING = MockWebSocket.CONNECTING;
  readonly OPEN = MockWebSocket.OPEN;
  readonly CLOSING = MockWebSocket.CLOSING;
  readonly CLOSED = MockWebSocket.CLOSED;
  readyState = MockWebSocket.OPEN;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void | Promise<void>) | null = null;

  constructor(_url: string) {
    testState.sockets.push(this);
  }

  get [Symbol.toStringTag]() {
    return 'WebSocket';
  }

  addEventListener(_type: string, _listener: () => void, _options?: unknown) {}

  close() {
    this.readyState = MockWebSocket.CLOSED;
    void this.onclose?.();
  }

  send(_data: string) {}

  emit(payload: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }
}

function sseResponse(payloads: Record<string, unknown>[]) {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const payload of payloads) {
        controller.enqueue(
          encoder.encode(`data: ${JSON.stringify(payload)}\n\n`),
        );
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { 'content-type': 'text/event-stream' },
  });
}

function manualSseResponse() {
  const encoder = new TextEncoder();
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({
    start(streamController) {
      controller = streamController;
    },
  });
  return {
    response: new Response(stream, {
      status: 200,
      headers: { 'content-type': 'text/event-stream' },
    }),
    push(payload: Record<string, unknown>) {
      controller.enqueue(
        encoder.encode(`data: ${JSON.stringify(payload)}\n\n`),
      );
    },
    fail(error: unknown) {
      controller.error(error);
    },
  };
}

function responseForAbortableStream(
  init: RequestInit | undefined,
  manual: ReturnType<typeof manualSseResponse>,
) {
  init?.signal?.addEventListener('abort', () => {
    manual.fail(new Error('aborted'));
  });
  return Promise.resolve(manual.response);
}

function jsonResponse(
  body: Record<string, unknown>,
  status = 200,
  contentType = 'application/json',
) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': contentType },
  });
}

function sessionResponse(
  history: Record<string, unknown>[],
  activeRuns: Record<string, unknown>[] = [],
) {
  return {
    data: {
      status: 'ok',
      data: {
        history,
        page: 1,
        page_size: 50,
        total: history.length,
        has_more: false,
        threads: [],
        active_runs: activeRuns,
      },
    },
  };
}

function historyRecord(
  id: number,
  type: 'user' | 'bot',
  text: string,
  checkpoint?: string,
  branch?: Record<string, unknown>,
) {
  return {
    id,
    content: {
      type,
      message: [{ type: 'plain', text }],
      ...(branch ? { branch } : {}),
    },
    ...(checkpoint ? { llm_checkpoint_id: checkpoint } : {}),
  };
}

async function waitFor(predicate: () => boolean, attempts = 300) {
  for (let index = 0; index < attempts; index += 1) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error('Timed out waiting for chat stream recovery');
}

function fetchUrls() {
  return http.fetchWithAuth.mock.calls.map((call) => String(call[0]));
}

describe('chat stream recovery', () => {
  beforeEach(() => {
    testState.sockets.length = 0;
    testState.getSession.mockReset();
    http.fetchWithAuth.mockReset();
    vi.stubGlobal('WebSocket', MockWebSocket);
  });

  it('resumes an interrupted SSE stream and finishes from the snapshot', async () => {
    const sessionId = 'session-1';
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(42, 'user', 'hello', 'cp-1'),
        historyRecord(43, 'bot', 'partial answer', 'cp-1'),
      ]),
    );
    http.fetchWithAuth
      .mockResolvedValueOnce(
        sseResponse([
          { type: 'run_started', data: { run_id: 'run-1' } },
          { type: 'plain', data: 'partial', streaming: true },
        ]),
      )
      .mockResolvedValueOnce(
        sseResponse([
          {
            type: 'run_snapshot',
            data: {
              run_id: 'run-1',
              session_id: sessionId,
              llm_checkpoint_id: 'cp-1',
              status: 'completed',
              revision: 2,
              content: {
                type: 'bot',
                message: [{ type: 'plain', text: 'partial answer' }],
              },
            },
          },
          {
            type: 'message_saved',
            data: {
              id: 43,
              created_at: '2026-01-01T00:00:00Z',
              llm_checkpoint_id: 'cp-1',
            },
          },
          {
            type: 'end',
            data: '',
            streaming: false,
            message_id: 'run-1',
          },
        ]),
      );
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-1',
      parts: [{ type: 'plain', text: 'hello' }],
    });

    messages.sendMessageStream({
      sessionId,
      messageId: 'request-1',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });

    await waitFor(
      () => fetchUrls().length >= 2 && !messages.isSessionRunning(sessionId),
    );

    expect(fetchUrls()).toEqual([
      '/api/v1/chat/stream',
      '/api/v1/chat/runs/run-1/stream',
    ]);
    expect(exchange.botRecord.id).toBe(43);
    expect(messages.messageParts(exchange.botRecord)).toEqual([
      { type: 'plain', text: 'partial answer' },
    ]);
    expect(
      exchange.botRecord.content.message.some((part) => part.type === 'error'),
    ).toBe(false);
    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual(['42', '43']);
    expect(records.includes(exchange.userRecord)).toBe(false);
    expect(records.includes(exchange.botRecord)).toBe(true);
  });

  it('does not resume after a normal end frame', async () => {
    const sessionId = 'session-1';
    http.fetchWithAuth.mockResolvedValueOnce(
      sseResponse([
        { type: 'run_started', data: { run_id: 'run-2' } },
        { type: 'plain', data: 'done', streaming: true },
        { type: 'end', data: '', streaming: false, message_id: 'run-2' },
      ]),
    );
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-2',
      parts: [{ type: 'plain', text: 'hello' }],
    });

    messages.sendMessageStream({
      sessionId,
      messageId: 'request-2',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });

    await waitFor(() => !messages.isSessionRunning(sessionId));

    expect(fetchUrls()).toEqual(['/api/v1/chat/stream']);
    expect(testState.getSession).not.toHaveBeenCalled();
    expect(messages.messageParts(exchange.botRecord)).toEqual([
      { type: 'plain', text: 'done' },
    ]);
    expect(
      exchange.botRecord.content.message.some((part) => part.type === 'error'),
    ).toBe(false);
  });

  it('reloads the persisted reply after a chat websocket closes unexpectedly', async () => {
    const sessionId = 'session-1';
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(54, 'user', 'hello', 'cp-2'),
        historyRecord(55, 'bot', 'partial answer', 'cp-2'),
      ]),
    );
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-ws-1',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-ws-1',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'websocket',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    const socket = testState.sockets[0];
    socket.emit({
      ct: 'chat',
      type: 'user_message_saved',
      message_id: 'request-ws-1',
      data: { id: 54, llm_checkpoint_id: 'cp-2' },
    });
    socket.emit({
      ct: 'chat',
      type: 'run_started',
      message_id: 'request-ws-1',
      data: { run_id: 'request-ws-1' },
    });
    socket.emit({
      ct: 'chat',
      type: 'plain',
      message_id: 'request-ws-1',
      data: 'partial',
      streaming: true,
    });

    socket.readyState = MockWebSocket.CLOSED;
    await socket.onclose?.();
    await waitFor(() => {
      const records = messages.messagesBySession.get(sessionId) ?? [];
      return (
        testState.getSession.mock.calls.length > 0 &&
        records.length === 2 &&
        !records.some((record) => String(record.id).startsWith('local-'))
      );
    });

    // WebSocket runs are owned by WebChatService and finalized on disconnect,
    // so recovery reloads history instead of attaching to an SSE run.
    expect(fetchUrls()).toEqual([]);
    expect(messages.isSessionRunning(sessionId)).toBe(false);
    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual(['54', '55']);
    expect(messages.messageParts(records[1])).toEqual([
      { type: 'plain', text: 'partial answer' },
    ]);
    expect(
      records[1].content.message.some((part) => part.type === 'error'),
    ).toBe(false);
    expect(records.includes(exchange.botRecord)).toBe(false);

    const next = messages.createLocalExchange({
      sessionId,
      messageId: 'request-ws-2',
      parts: [{ type: 'plain', text: 'again' }],
    });
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-ws-2',
      parts: [{ type: 'plain', text: 'again' }],
      transport: 'websocket',
      botRecord: next.botRecord,
      userRecord: next.userRecord,
    });
    expect(testState.sockets).toHaveLength(2);
  });

  it('cancels websocket recovery when the view unmounts', async () => {
    const sessionId = 'session-1';
    testState.getSession.mockResolvedValue(sessionResponse([]));
    let messages!: ReturnType<typeof useMessages>;
    const wrapper = mount(
      defineComponent({
        setup() {
          messages = useMessages({ currentSessionId: ref(sessionId) });
          return () => null;
        },
      }),
    );
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-ws-unmount',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-ws-unmount',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'websocket',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    const socket = testState.sockets[0];
    socket.readyState = MockWebSocket.CLOSED;
    await socket.onclose?.();

    wrapper.unmount();
    await new Promise((resolve) => setTimeout(resolve, 400));

    expect(testState.getSession).not.toHaveBeenCalled();
    expect(fetchUrls()).toEqual([]);
  });

  it('keeps a websocket connection error when nothing was persisted', async () => {
    const sessionId = 'session-1';
    testState.getSession.mockResolvedValue(sessionResponse([]));
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-ws-3',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-ws-3',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'websocket',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    const socket = testState.sockets[0];
    socket.readyState = MockWebSocket.CLOSED;
    await socket.onclose?.();
    await waitFor(
      () =>
        exchange.botRecord.content.message.some(
          (part) => part.type === 'error' && part.code === 'connection_error',
        ),
      600,
    );

    expect(fetchUrls()).toEqual([]);
    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.includes(exchange.userRecord)).toBe(true);
    expect(records.includes(exchange.botRecord)).toBe(true);
  });

  it('keeps websocket runs alive when switching sessions and cleans on unmount', async () => {
    const sessionOne = 'session-1';
    const sessionTwo = 'session-2';
    const messages = useMessages({ currentSessionId: ref(sessionOne) });
    const first = messages.createLocalExchange({
      sessionId: sessionOne,
      messageId: 'request-a',
      parts: [{ type: 'plain', text: 'a' }],
    });
    messages.sendMessageStream({
      sessionId: sessionOne,
      messageId: 'request-a',
      parts: [{ type: 'plain', text: 'a' }],
      transport: 'websocket',
      botRecord: first.botRecord,
      userRecord: first.userRecord,
    });
    const firstSocket = testState.sockets[0];
    firstSocket.emit({
      ct: 'chat',
      type: 'run_started',
      message_id: 'request-a',
      data: { run_id: 'request-a' },
    });

    const second = messages.createLocalExchange({
      sessionId: sessionTwo,
      messageId: 'request-b',
      parts: [{ type: 'plain', text: 'b' }],
    });
    messages.sendMessageStream({
      sessionId: sessionTwo,
      messageId: 'request-b',
      parts: [{ type: 'plain', text: 'b' }],
      transport: 'websocket',
      botRecord: second.botRecord,
      userRecord: second.userRecord,
    });
    const secondSocket = testState.sockets[1];
    secondSocket.emit({
      ct: 'chat',
      type: 'run_started',
      message_id: 'request-b',
      data: { run_id: 'request-b' },
    });

    messages.cleanupConnections(sessionOne);
    await Promise.resolve();

    // Switching sessions keeps a live WebSocket run open; closing the socket
    // would let the backend cancel the generation.
    expect(fetchUrls()).toEqual([]);
    expect(messages.isSessionRunning(sessionOne)).toBe(true);
    expect(firstSocket.readyState).toBe(MockWebSocket.OPEN);
    expect(messages.isSessionRunning(sessionTwo)).toBe(true);
    expect(secondSocket.readyState).toBe(MockWebSocket.OPEN);

    messages.cleanupConnections();
    await Promise.resolve();
    expect(messages.isSessionRunning(sessionOne)).toBe(false);
    expect(messages.isSessionRunning(sessionTwo)).toBe(false);
    expect(firstSocket.readyState).toBe(MockWebSocket.CLOSED);
    expect(secondSocket.readyState).toBe(MockWebSocket.CLOSED);
    expect(fetchUrls()).toEqual([]);
  });

  it('reconciles placeholders when a stream drops before any checkpoint frame', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-drop',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-drop',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    await waitFor(() => fetchUrls().length >= 1);

    // Run finished while away and saved both rows; no checkpoint frame ever
    // reached the client before the drop.
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(80, 'user', 'hello', 'cp-new'),
        historyRecord(81, 'bot', 'saved reply', 'cp-new'),
      ]),
    );
    http.fetchWithAuth.mockResolvedValueOnce(
      jsonResponse({ status: 'error', message: 'Chat run is unavailable' }),
    );
    initialStream.fail(new Error('network interrupted'));

    await waitFor(
      () => fetchUrls().length >= 2 && !messages.isSessionRunning(sessionId),
    );

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual(['80', '81']);
    expect(records.includes(exchange.userRecord)).toBe(false);
    expect(records.includes(exchange.botRecord)).toBe(false);
    expect(
      exchange.botRecord.content.message.some((part) => part.type === 'error'),
    ).toBe(false);
    expect(messages.messageParts(records[1])).toEqual([
      { type: 'plain', text: 'saved reply' },
    ]);
  });

  it('reconciles placeholders when only the user row was persisted', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-user-only',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-user-only',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    testState.getSession.mockResolvedValue(
      sessionResponse([historyRecord(90, 'user', 'hello', 'cp-user-only')]),
    );

    await messages.resumeSessionRun(sessionId);

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual([
      '90',
      'local-bot-request-user-only',
    ]);
    expect(records.includes(exchange.userRecord)).toBe(false);
    const savedUser = records.find((record) => String(record.id) === '90');
    expect(savedUser && messages.messageParts(savedUser)).toEqual([
      { type: 'plain', text: 'hello' },
    ]);
    const errors = exchange.botRecord.content.message.filter(
      (part) => part.type === 'error',
    );
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({
      code: 'connection_error',
      message: 'Connection closed before the reply was saved.',
    });
  });

  it('restores the active run when a disconnected session is reopened', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-c',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-c',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    initialStream.push({
      type: 'user_message_saved',
      data: { id: 60, llm_checkpoint_id: 'cp-3' },
    });
    initialStream.push({ type: 'run_started', data: { run_id: 'request-c' } });
    initialStream.push({ type: 'plain', data: 'partial', streaming: true });
    await waitFor(() => messages.isSessionRunning(sessionId));
    messages.cleanupConnections(sessionId);
    await Promise.resolve();

    testState.getSession
      .mockResolvedValueOnce(
        sessionResponse(
          [historyRecord(60, 'user', 'hello', 'cp-3')],
          [
            {
              run_id: 'request-c',
              session_id: sessionId,
              llm_checkpoint_id: 'cp-3',
              status: 'running',
              content: {
                type: 'bot',
                message: [{ type: 'plain', text: 'resumed' }],
              },
            },
          ],
        ),
      )
      .mockResolvedValue(
        sessionResponse([historyRecord(60, 'user', 'hello', 'cp-3')]),
      );
    http.fetchWithAuth.mockResolvedValueOnce(
      sseResponse([
        {
          type: 'run_snapshot',
          data: {
            run_id: 'request-c',
            session_id: sessionId,
            llm_checkpoint_id: 'cp-3',
            status: 'running',
            revision: 1,
            content: {
              type: 'bot',
              message: [{ type: 'plain', text: 'resumed' }],
            },
          },
        },
        { type: 'plain', data: ' more', streaming: true },
        {
          type: 'message_saved',
          data: {
            id: 61,
            created_at: '2026-01-01T00:00:00Z',
            llm_checkpoint_id: 'cp-3',
          },
        },
        { type: 'end', data: '', streaming: false, message_id: 'request-c' },
      ]),
    );

    await messages.resumeSessionRun(sessionId);
    await waitFor(
      () => fetchUrls().length >= 2 && !messages.isSessionRunning(sessionId),
    );

    expect(fetchUrls()).toEqual([
      '/api/v1/chat/stream',
      '/api/v1/chat/runs/request-c/stream',
    ]);
    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records).toHaveLength(2);
    expect(records.map((record) => String(record.id))).toEqual(['60', '61']);
    expect(messages.messageParts(records[1])).toEqual([
      { type: 'plain', text: 'resumed more' },
    ]);
    expect(records.includes(exchange.botRecord)).toBe(false);

    const loadCalls = testState.getSession.mock.calls.length;
    await messages.resumeSessionRun(sessionId);
    expect(testState.getSession.mock.calls.length).toBe(loadCalls);
  });

  it('replaces session placeholders with the reply saved while away', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-switch',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-switch',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    initialStream.push({
      type: 'user_message_saved',
      data: { id: 60, llm_checkpoint_id: 'cp-7' },
    });
    initialStream.push({
      type: 'run_started',
      data: { run_id: 'request-switch' },
    });
    initialStream.push({ type: 'plain', data: 'partial', streaming: true });
    await waitFor(() => messages.isSessionRunning(sessionId));

    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(60, 'user', 'hello', 'cp-7'),
        historyRecord(61, 'bot', 'final answer', 'cp-7'),
      ]),
    );

    await messages.resumeSessionRun(sessionId);

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual(['60', '61']);
    expect(records.includes(exchange.botRecord)).toBe(false);
    expect(messages.messageParts(records[1])).toEqual([
      { type: 'plain', text: 'final answer' },
    ]);
  });

  it('reconciles a skip-user-history placeholder from the stream checkpoint', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const branch = messages.createLocalBranchRecord(sessionId, 'branch-1', {
      group_id: 'group-1',
      index: 1,
      total: 2,
      provider: 'provider-1',
      model: 'model-1',
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'branch-1',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: branch,
      skipUserHistory: true,
    });
    initialStream.push({
      type: 'session_id',
      data: { llm_checkpoint_id: 'cp-branch' },
      session_id: sessionId,
    });
    initialStream.push({ type: 'run_started', data: { run_id: 'branch-1' } });
    initialStream.push({ type: 'plain', data: 'partial', streaming: true });
    await waitFor(() => branch.llm_checkpoint_id === 'cp-branch');
    expect(messages.isSessionRunning(sessionId)).toBe(true);

    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(80, 'user', 'hello', 'cp-primary'),
        historyRecord(81, 'bot', 'final branch answer', 'cp-branch'),
      ]),
    );

    await messages.resumeSessionRun(sessionId);

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual(['80', '81']);
    expect(records.includes(branch)).toBe(false);
    expect(messages.messageParts(records[1])).toEqual([
      { type: 'plain', text: 'final branch answer' },
    ]);
  });

  it('reports a connection error when a reopened pending turn was not saved', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-lost',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-lost',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    initialStream.push({
      type: 'session_id',
      data: { llm_checkpoint_id: 'cp-lost' },
      session_id: sessionId,
    });
    initialStream.push({
      type: 'run_started',
      data: { run_id: 'request-lost' },
    });
    initialStream.push({ type: 'plain', data: 'partial', streaming: true });
    await waitFor(() => messages.isSessionRunning(sessionId));
    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    testState.getSession.mockResolvedValue(sessionResponse([]));

    await messages.resumeSessionRun(sessionId);

    expect(messages.isSessionRunning(sessionId)).toBe(false);
    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.includes(exchange.botRecord)).toBe(true);
    expect(exchange.botRecord.content.isLoading).toBe(false);
    const errors = exchange.botRecord.content.message.filter(
      (part) => part.type === 'error',
    );
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({
      code: 'connection_error',
      message: 'Connection closed before the reply was saved.',
    });

    await messages.resumeSessionRun(sessionId);
    expect(
      exchange.botRecord.content.message.filter(
        (part) => part.type === 'error',
      ),
    ).toHaveLength(1);
  });

  it('does not re-insert a reconciled placeholder when the resume stream fails', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-retry',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-retry',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    initialStream.push({
      type: 'user_message_saved',
      data: { id: 80, llm_checkpoint_id: 'cp-8' },
    });
    initialStream.push({ type: 'run_started', data: { run_id: 'run-8' } });
    initialStream.push({ type: 'plain', data: 'partial', streaming: true });
    await waitFor(() =>
      messages
        .messageParts(exchange.botRecord)
        .some((part) => part.type === 'plain' && part.text === 'partial'),
    );
    expect(messages.isSessionRunning(sessionId)).toBe(true);
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(80, 'user', 'hello', 'cp-8'),
        historyRecord(81, 'bot', 'final answer', 'cp-8'),
      ]),
    );
    vi.spyOn(window, 'setTimeout').mockImplementation(((
      handler: () => void,
    ) => {
      void Promise.resolve().then(handler);
      return 0;
    }) as unknown as typeof window.setTimeout);
    http.fetchWithAuth.mockResolvedValue(
      jsonResponse({ status: 'error', message: 'temporary failure' }, 503),
    );
    initialStream.fail(new Error('network interrupted'));

    await waitFor(() => {
      const records = messages.messagesBySession.get(sessionId) ?? [];
      return (
        fetchUrls().length >= 6 &&
        !messages.isSessionRunning(sessionId) &&
        records.some(
          (record) =>
            String(record.id) === '81' &&
            record.content.message.some((part) => part.type === 'error'),
        )
      );
    });

    expect(fetchUrls()).toEqual([
      '/api/v1/chat/stream',
      ...Array.from({ length: 5 }, () => '/api/v1/chat/runs/run-8/stream'),
    ]);
    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual(['80', '81']);
    expect(records.includes(exchange.botRecord)).toBe(false);
    const errors = messages
      .messageParts(records[1])
      .filter((part) => part.type === 'error');
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({ code: 'connection_error' });
  });

  it('reports a connection error when the resumed run is gone without a saved reply', async () => {
    const sessionId = 'session-1';
    testState.getSession.mockResolvedValue(sessionResponse([]));
    http.fetchWithAuth
      .mockResolvedValueOnce(
        sseResponse([
          { type: 'run_started', data: { run_id: 'run-4' } },
          { type: 'plain', data: 'partial', streaming: true },
        ]),
      )
      .mockResolvedValueOnce(
        jsonResponse({ status: 'error', message: 'Chat run is unavailable' }),
      );
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-4',
      parts: [{ type: 'plain', text: 'hello' }],
    });

    messages.sendMessageStream({
      sessionId,
      messageId: 'request-4',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });

    await waitFor(
      () => fetchUrls().length >= 2 && !messages.isSessionRunning(sessionId),
    );

    expect(fetchUrls()).toEqual([
      '/api/v1/chat/stream',
      '/api/v1/chat/runs/run-4/stream',
    ]);
    const errors = exchange.botRecord.content.message.filter(
      (part) => part.type === 'error',
    );
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({
      code: 'connection_error',
      message: 'Chat run is unavailable',
    });

    await messages.resumeSessionRun(sessionId);
    expect(
      exchange.botRecord.content.message.filter(
        (part) => part.type === 'error',
      ),
    ).toHaveLength(1);
  });

  it('clears a completed resume without a saved reply from pending turns', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-empty',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-empty',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    initialStream.push({
      type: 'session_id',
      data: { llm_checkpoint_id: 'cp-empty' },
      session_id: sessionId,
    });
    initialStream.push({ type: 'run_started', data: { run_id: 'run-empty' } });
    initialStream.push({ type: 'plain', data: 'partial', streaming: true });
    await waitFor(() => messages.isSessionRunning(sessionId));
    http.fetchWithAuth.mockResolvedValueOnce(
      sseResponse([
        { type: 'end', data: '', streaming: false, message_id: 'run-empty' },
      ]),
    );
    testState.getSession.mockResolvedValue(sessionResponse([]));
    initialStream.fail(new Error('stream dropped'));

    await waitFor(
      () => fetchUrls().length >= 2 && !messages.isSessionRunning(sessionId),
    );
    const fetches = fetchUrls().length;
    expect(
      exchange.botRecord.content.message.filter(
        (part) => part.type === 'error',
      ),
    ).toHaveLength(0);

    await messages.resumeSessionRun(sessionId);
    expect(fetchUrls()).toHaveLength(fetches);
    expect(
      exchange.botRecord.content.message.filter(
        (part) => part.type === 'error',
      ),
    ).toHaveLength(0);
  });

  it('regenerates with a server-known request id and resumes before run_started', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-previous',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const targetMessageId = String(exchange.botRecord.id);
    const regenerateStream = manualSseResponse();
    let registerBody: Record<string, unknown> = {};
    http.fetchWithAuth.mockImplementationOnce((_url, init) => {
      registerBody = JSON.parse(String(init?.body || '{}'));
      return responseForAbortableStream(init, regenerateStream);
    });
    const pending = messages.regenerateMessage(sessionId, exchange.botRecord);
    await waitFor(() => typeof registerBody.request_id === 'string');
    const requestId = String(registerBody.request_id);
    expect(requestId).not.toMatch(/^local-/);
    http.fetchWithAuth.mockResolvedValueOnce(
      sseResponse([
        {
          type: 'run_snapshot',
          data: {
            run_id: requestId,
            session_id: sessionId,
            llm_checkpoint_id: 'cp-reg',
            status: 'completed',
            revision: 2,
            content: {
              type: 'bot',
              message: [{ type: 'plain', text: 'regenerated' }],
            },
          },
        },
        {
          type: 'message_saved',
          data: {
            id: 51,
            created_at: '2026-01-01T00:00:00Z',
            llm_checkpoint_id: 'cp-reg',
          },
        },
        { type: 'end', data: '', streaming: false, message_id: requestId },
      ]),
    );
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(50, 'user', 'hello', 'cp-reg'),
        historyRecord(51, 'bot', 'regenerated', 'cp-reg'),
      ]),
    );
    regenerateStream.fail(new Error('stream dropped'));
    await pending;
    await waitFor(
      () => fetchUrls().length >= 2 && !messages.isSessionRunning(sessionId),
    );

    expect(fetchUrls()).toEqual([
      `/api/v1/chat/sessions/${sessionId}/messages/${targetMessageId}/regenerate`,
      `/api/v1/chat/runs/${requestId}/stream`,
    ]);
    expect(fetchUrls().some((url) => url.includes('local-regenerate'))).toBe(
      false,
    );
  });

  it('does not resume a regenerate that cleanup already detached', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-previous',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const targetMessageId = String(exchange.botRecord.id);
    const regenerateStream = manualSseResponse();
    let registerBody: Record<string, unknown> = {};
    http.fetchWithAuth.mockImplementationOnce((_url, init) => {
      registerBody = JSON.parse(String(init?.body || '{}'));
      return responseForAbortableStream(init, regenerateStream);
    });
    const pending = messages.regenerateMessage(sessionId, exchange.botRecord);
    await waitFor(() => typeof registerBody.request_id === 'string');

    messages.cleanupConnections(sessionId);
    await pending;

    expect(testState.getSession).not.toHaveBeenCalled();
    expect(fetchUrls()).toEqual([
      `/api/v1/chat/sessions/${sessionId}/messages/${targetMessageId}/regenerate`,
    ]);
  });

  it('copies branch metadata from a run snapshot', async () => {
    const sessionId = 'session-1';
    const branch = {
      group_id: 'group-snapshot',
      index: 1,
      total: 2,
      provider: 'provider-1',
      model: 'model-1',
    };
    http.fetchWithAuth.mockResolvedValueOnce(
      sseResponse([
        { type: 'run_started', data: { run_id: 'run-branch' } },
        {
          type: 'run_snapshot',
          data: {
            run_id: 'run-branch',
            session_id: sessionId,
            llm_checkpoint_id: 'cp-branch',
            status: 'completed',
            revision: 1,
            content: {
              type: 'bot',
              message: [{ type: 'plain', text: 'branch reply' }],
              branch,
            },
          },
        },
        { type: 'end', data: '', streaming: false, message_id: 'run-branch' },
      ]),
    );
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-branch',
      parts: [{ type: 'plain', text: 'hello' }],
    });

    messages.sendMessageStream({
      sessionId,
      messageId: 'request-branch',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });

    await waitFor(() => !messages.isSessionRunning(sessionId));

    expect(exchange.botRecord.branchGroup).toEqual(branch);
  });

  it('keeps a pending exchange that matches only older history text', async () => {
    const sessionId = 'session-1';
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(70, 'user', 'hello'),
        historyRecord(71, 'bot', 'earlier reply'),
      ]),
    );
    http.fetchWithAuth
      .mockResolvedValueOnce(
        sseResponse([
          { type: 'run_started', data: { run_id: 'run-6' } },
          { type: 'plain', data: 'partial', streaming: true },
        ]),
      )
      .mockResolvedValueOnce(
        jsonResponse({ status: 'error', message: 'Chat run is unavailable' }),
      );
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    await messages.loadSessionMessages(sessionId);
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-6',
      parts: [{ type: 'plain', text: 'hello' }],
    });

    messages.sendMessageStream({
      sessionId,
      messageId: 'request-6',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });

    await waitFor(
      () => fetchUrls().length >= 2 && !messages.isSessionRunning(sessionId),
    );

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual([
      '70',
      '71',
      'local-user-request-6',
      'local-bot-request-6',
    ]);
    expect(messages.messageParts(records[1])).toEqual([
      { type: 'plain', text: 'earlier reply' },
    ]);
    const errors = exchange.botRecord.content.message.filter(
      (part) => part.type === 'error',
    );
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({
      code: 'connection_error',
      message: 'Chat run is unavailable',
    });
  });

  it('skips the connection error when the unavailable run already saved a reply', async () => {
    const sessionId = 'session-1';
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(70, 'user', 'hello', 'cp-5'),
        historyRecord(71, 'bot', 'partial answer', 'cp-5'),
      ]),
    );
    http.fetchWithAuth
      .mockResolvedValueOnce(
        sseResponse([
          {
            type: 'user_message_saved',
            data: { id: 70, llm_checkpoint_id: 'cp-5' },
          },
          { type: 'run_started', data: { run_id: 'run-5' } },
          { type: 'plain', data: 'partial', streaming: true },
        ]),
      )
      .mockResolvedValueOnce(
        jsonResponse({ status: 'error', message: 'Chat run is unavailable' }),
      );
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-5',
      parts: [{ type: 'plain', text: 'hello' }],
    });

    messages.sendMessageStream({
      sessionId,
      messageId: 'request-5',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });

    await waitFor(
      () => fetchUrls().length >= 2 && !messages.isSessionRunning(sessionId),
    );

    expect(
      exchange.botRecord.content.message.some((part) => part.type === 'error'),
    ).toBe(false);
    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual(['70', '71']);
    expect(records.includes(exchange.botRecord)).toBe(false);
    expect(messages.messageParts(records[1])).toEqual([
      { type: 'plain', text: 'partial answer' },
    ]);
  });

  it('reports a connection error on a deferred follow-up placeholder', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const primary = messages.createLocalExchange({
      sessionId,
      messageId: 'request-a',
      parts: [{ type: 'plain', text: 'first' }],
    });
    const primaryStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, primaryStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-a',
      parts: [{ type: 'plain', text: 'first' }],
      transport: 'sse',
      botRecord: primary.botRecord,
      userRecord: primary.userRecord,
    });
    primaryStream.push({
      type: 'user_message_saved',
      data: { id: 60, llm_checkpoint_id: 'cp-a' },
    });
    primaryStream.push({ type: 'run_started', data: { run_id: 'run-a' } });
    primaryStream.push({ type: 'plain', data: 'partial', streaming: true });
    await waitFor(() => messages.isSessionRunning(sessionId));

    const followUp = messages.createLocalExchange({
      sessionId,
      messageId: 'request-f',
      parts: [{ type: 'plain', text: 'follow-up' }],
    });
    const initialRecords = messages.messagesBySession.get(sessionId) ?? [];
    expect(initialRecords.includes(followUp.userRecord)).toBe(true);
    expect(initialRecords.includes(followUp.botRecord)).toBe(false);

    const followStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, followStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-f',
      parts: [{ type: 'plain', text: 'follow-up' }],
      transport: 'sse',
      botRecord: followUp.botRecord,
      userRecord: followUp.userRecord,
    });
    followStream.push({
      type: 'user_message_saved',
      data: { id: 90, llm_checkpoint_id: 'cp-f' },
    });
    await waitFor(() => followUp.userRecord.llm_checkpoint_id === 'cp-f');
    expect(
      (messages.messagesBySession.get(sessionId) ?? []).includes(
        followUp.botRecord,
      ),
    ).toBe(false);

    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    testState.getSession.mockResolvedValue(
      sessionResponse([historyRecord(90, 'user', 'follow-up', 'cp-f')]),
    );

    await messages.resumeSessionRun(sessionId);

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.includes(followUp.botRecord)).toBe(true);
    expect(records.includes(followUp.userRecord)).toBe(true);
    const errors = followUp.botRecord.content.message.filter(
      (part) => part.type === 'error',
    );
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({
      code: 'connection_error',
      message: 'Connection closed before the reply was saved.',
    });
  });

  it('matches a reopened pending turn by request id before run_started', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-p',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-p',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    messages.cleanupConnections(sessionId);
    await Promise.resolve();

    testState.getSession
      .mockResolvedValueOnce(
        sessionResponse(
          [historyRecord(80, 'user', 'hello', 'cp-3')],
          [
            {
              run_id: 'request-p',
              session_id: sessionId,
              llm_checkpoint_id: 'cp-3',
              status: 'running',
              content: {
                type: 'bot',
                message: [{ type: 'plain', text: 'resumed' }],
              },
            },
          ],
        ),
      )
      .mockResolvedValue(
        sessionResponse([
          historyRecord(80, 'user', 'hello', 'cp-3'),
          historyRecord(81, 'bot', 'resumed more', 'cp-3'),
        ]),
      );
    http.fetchWithAuth.mockResolvedValueOnce(
      sseResponse([
        {
          type: 'run_snapshot',
          data: {
            run_id: 'request-p',
            session_id: sessionId,
            llm_checkpoint_id: 'cp-3',
            status: 'running',
            revision: 1,
            content: {
              type: 'bot',
              message: [{ type: 'plain', text: 'resumed' }],
            },
          },
        },
        { type: 'plain', data: ' more', streaming: true },
        {
          type: 'message_saved',
          data: {
            id: 81,
            created_at: '2026-01-01T00:00:00Z',
            llm_checkpoint_id: 'cp-3',
          },
        },
        { type: 'end', data: '', streaming: false, message_id: 'request-p' },
      ]),
    );

    await messages.resumeSessionRun(sessionId);
    await waitFor(
      () => fetchUrls().length >= 2 && !messages.isSessionRunning(sessionId),
    );

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual(['80', '81']);
    expect(records.includes(exchange.botRecord)).toBe(false);
    expect(records.includes(exchange.userRecord)).toBe(false);
    expect(messages.messageParts(records[1])).toEqual([
      { type: 'plain', text: 'resumed more' },
    ]);
  });

  it('settles unrestored concurrent placeholders once the resumed run completes', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const primary = messages.createLocalExchange({
      sessionId,
      messageId: 'request-m',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const branch = messages.createLocalBranchRecord(
      sessionId,
      'request-m-branch-1',
      {
        group_id: 'group-1',
        index: 1,
        total: 2,
        provider: 'provider-1',
        model: 'model-1',
      },
    );
    const primaryStream = manualSseResponse();
    const branchStream = manualSseResponse();
    http.fetchWithAuth
      .mockImplementationOnce((_url, init) =>
        responseForAbortableStream(init, primaryStream),
      )
      .mockImplementationOnce((_url, init) =>
        responseForAbortableStream(init, branchStream),
      );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-m',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: primary.botRecord,
      userRecord: primary.userRecord,
    });
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-m-branch-1',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: branch,
      skipUserHistory: true,
    });
    primaryStream.push({
      type: 'user_message_saved',
      data: { id: 60, llm_checkpoint_id: 'cp-p' },
    });
    primaryStream.push({ type: 'run_started', data: { run_id: 'run-p' } });
    primaryStream.push({
      type: 'plain',
      data: 'primary partial',
      streaming: true,
    });
    branchStream.push({
      type: 'session_id',
      data: { llm_checkpoint_id: 'cp-b' },
      session_id: sessionId,
    });
    branchStream.push({ type: 'run_started', data: { run_id: 'run-b' } });
    branchStream.push({
      type: 'plain',
      data: 'branch partial',
      streaming: true,
    });
    await waitFor(
      () =>
        messages.isSessionRunning(sessionId) &&
        branch.llm_checkpoint_id === 'cp-b',
    );

    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    testState.getSession
      .mockResolvedValueOnce(
        sessionResponse(
          [historyRecord(60, 'user', 'hello', 'cp-p')],
          [
            {
              run_id: 'run-p',
              session_id: sessionId,
              llm_checkpoint_id: 'cp-p',
              status: 'running',
              content: {
                type: 'bot',
                message: [{ type: 'plain', text: 'primary resumed' }],
              },
            },
            {
              run_id: 'run-b',
              session_id: sessionId,
              llm_checkpoint_id: 'cp-b',
              status: 'running',
              content: {
                type: 'bot',
                message: [{ type: 'plain', text: 'branch resumed' }],
              },
            },
          ],
        ),
      )
      .mockResolvedValue(
        sessionResponse([
          historyRecord(60, 'user', 'hello', 'cp-p'),
          historyRecord(61, 'bot', 'primary resumed', 'cp-p'),
        ]),
      );
    http.fetchWithAuth.mockResolvedValueOnce(
      sseResponse([
        {
          type: 'run_snapshot',
          data: {
            run_id: 'run-p',
            session_id: sessionId,
            llm_checkpoint_id: 'cp-p',
            status: 'running',
            revision: 1,
            content: {
              type: 'bot',
              message: [{ type: 'plain', text: 'primary resumed' }],
            },
          },
        },
        {
          type: 'message_saved',
          data: {
            id: 61,
            created_at: '2026-01-01T00:00:00Z',
            llm_checkpoint_id: 'cp-p',
          },
        },
        { type: 'end', data: '', streaming: false, message_id: 'run-p' },
      ]),
    );

    await messages.resumeSessionRun(sessionId);
    await waitFor(
      () => fetchUrls().length >= 3 && !messages.isSessionRunning(sessionId),
    );

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.includes(branch)).toBe(true);
    const branchParts = messages.messageParts(branch);
    expect(branchParts[0]).toEqual({ type: 'plain', text: 'branch partial' });
    expect(branchParts).toContainEqual({
      type: 'error',
      code: 'connection_error',
      message: 'Connection closed before the reply was saved.',
    });
    expect(records.some((record) => String(record.id) === '61')).toBe(true);
  });

  it('reconciles branches by persisted branch metadata instead of newest id', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const first = messages.createLocalBranchRecord(sessionId, 'branch-0', {
      group_id: 'group-1',
      index: 0,
      total: 2,
      provider: 'provider-1',
      model: 'model-0',
    });
    const second = messages.createLocalBranchRecord(sessionId, 'branch-1', {
      group_id: 'group-1',
      index: 1,
      total: 2,
      provider: 'provider-1',
      model: 'model-1',
    });
    const firstStream = manualSseResponse();
    const secondStream = manualSseResponse();
    http.fetchWithAuth
      .mockImplementationOnce((_url, init) =>
        responseForAbortableStream(init, firstStream),
      )
      .mockImplementationOnce((_url, init) =>
        responseForAbortableStream(init, secondStream),
      );
    messages.sendMessageStream({
      sessionId,
      messageId: 'branch-0',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: first,
      skipUserHistory: true,
    });
    messages.sendMessageStream({
      sessionId,
      messageId: 'branch-1',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: second,
      skipUserHistory: true,
    });
    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(100, 'bot', 'first answer', 'cp-first', {
          group_id: 'group-1',
          index: 0,
          total: 2,
          provider: 'provider-1',
          model: 'model-0',
        }),
      ]),
    );

    await messages.resumeSessionRun(sessionId);

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.some((record) => String(record.id) === '100')).toBe(true);
    expect(records.includes(first)).toBe(false);
    expect(records.includes(second)).toBe(true);
    const errors = second.content.message.filter(
      (part) => part.type === 'error',
    );
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({
      code: 'connection_error',
      message: 'Connection closed before the reply was saved.',
    });
  });

  it('retains pending placeholders when a completed resume could not reload history', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-reload-fail',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-reload-fail',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    initialStream.push({
      type: 'session_id',
      data: { llm_checkpoint_id: 'cp-reload' },
      session_id: sessionId,
    });
    initialStream.push({
      type: 'run_started',
      data: { run_id: 'run-reload' },
    });
    initialStream.push({ type: 'plain', data: 'partial', streaming: true });
    await waitFor(() => messages.isSessionRunning(sessionId));
    http.fetchWithAuth.mockResolvedValueOnce(
      sseResponse([
        { type: 'end', data: '', streaming: false, message_id: 'run-reload' },
      ]),
    );
    testState.getSession.mockRejectedValueOnce(
      new Error('history reload failed'),
    );
    initialStream.fail(new Error('stream dropped'));
    await waitFor(
      () => fetchUrls().length >= 2 && !messages.isSessionRunning(sessionId),
    );

    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(50, 'user', 'hello', 'cp-reload'),
        historyRecord(51, 'bot', 'saved reply', 'cp-reload'),
      ]),
    );
    await messages.resumeSessionRun(sessionId);

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual(['50', '51']);
    expect(records.includes(exchange.userRecord)).toBe(false);
    expect(records.includes(exchange.botRecord)).toBe(false);
  });

  it('reconciles a disconnected websocket turn while another run is active', async () => {
    const sessionId = 'session-1';
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(54, 'user', 'hello', 'cp-ws'),
        historyRecord(55, 'bot', 'saved reply', 'cp-ws'),
      ]),
    );
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const first = messages.createLocalExchange({
      sessionId,
      messageId: 'request-ws-first',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-ws-first',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'websocket',
      botRecord: first.botRecord,
      userRecord: first.userRecord,
    });
    const socket = testState.sockets[0];
    socket.emit({
      ct: 'chat',
      type: 'user_message_saved',
      message_id: 'request-ws-first',
      data: { id: 54, llm_checkpoint_id: 'cp-ws' },
    });
    socket.emit({
      ct: 'chat',
      type: 'run_started',
      message_id: 'request-ws-first',
      data: { run_id: 'request-ws-first' },
    });
    socket.emit({
      ct: 'chat',
      type: 'plain',
      message_id: 'request-ws-first',
      data: 'partial',
      streaming: true,
    });

    socket.readyState = MockWebSocket.CLOSED;
    await socket.onclose?.();

    const retry = messages.createLocalExchange({
      sessionId,
      messageId: 'request-ws-second',
      parts: [{ type: 'plain', text: 'retry' }],
    });
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-ws-second',
      parts: [{ type: 'plain', text: 'retry' }],
      transport: 'websocket',
      botRecord: retry.botRecord,
      userRecord: retry.userRecord,
    });

    await waitFor(() => {
      const records = messages.messagesBySession.get(sessionId) ?? [];
      return (
        testState.getSession.mock.calls.length > 0 &&
        records.some((record) => String(record.id) === '55')
      );
    });

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.filter((record) => String(record.id) === '54')).toHaveLength(
      1,
    );
    expect(records.some((record) => String(record.id) === '55')).toBe(true);
    expect(records.includes(first.botRecord)).toBe(false);
    expect(
      first.botRecord.content.message.some((part) => part.type === 'error'),
    ).toBe(false);
    expect(messages.isSessionRunning(sessionId)).toBe(true);
  });

  it('keeps a pending turn when resume retries and history reload fail', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-outage',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-outage',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    initialStream.push({ type: 'run_started', data: { run_id: 'run-outage' } });
    initialStream.push({ type: 'plain', data: 'partial', streaming: true });
    await waitFor(() => messages.isSessionRunning(sessionId));

    vi.spyOn(window, 'setTimeout').mockImplementation(((
      handler: () => void,
    ) => {
      void Promise.resolve().then(handler);
      return 0;
    }) as unknown as typeof window.setTimeout);
    http.fetchWithAuth.mockResolvedValue(
      jsonResponse({ status: 'error', message: 'temporary failure' }, 503),
    );
    testState.getSession.mockResolvedValue({
      data: { status: 'error', message: 'offline' },
    });
    initialStream.fail(new Error('network interrupted'));

    await waitFor(
      () => fetchUrls().length >= 6 && !messages.isSessionRunning(sessionId),
    );
    expect(
      exchange.botRecord.content.message.filter(
        (part) => part.type === 'error',
      ),
    ).toHaveLength(0);

    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(90, 'user', 'hello', 'cp-outage'),
        historyRecord(91, 'bot', 'saved later', 'cp-outage'),
      ]),
    );
    await messages.resumeSessionRun(sessionId);

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.map((record) => String(record.id))).toEqual(['90', '91']);
    expect(records.includes(exchange.botRecord)).toBe(false);
    expect(messages.messageParts(records[1])).toEqual([
      { type: 'plain', text: 'saved later' },
    ]);
  });

  it('does not bind both placeholders to a newer partial checkpoint group', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const skipExchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-skip',
      parts: [{ type: 'plain', text: 'again' }],
    });
    const initialRecords = messages.messagesBySession.get(sessionId) ?? [];
    initialRecords.splice(initialRecords.indexOf(skipExchange.userRecord), 1);
    const normalExchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-normal',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const skipStream = manualSseResponse();
    const normalStream = manualSseResponse();
    http.fetchWithAuth
      .mockImplementationOnce((_url, init) =>
        responseForAbortableStream(init, skipStream),
      )
      .mockImplementationOnce((_url, init) =>
        responseForAbortableStream(init, normalStream),
      );

    messages.sendMessageStream({
      sessionId,
      messageId: 'request-skip',
      parts: [{ type: 'plain', text: 'again' }],
      transport: 'sse',
      botRecord: skipExchange.botRecord,
      skipUserHistory: true,
    });
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-normal',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: normalExchange.botRecord,
      userRecord: normalExchange.userRecord,
    });
    await waitFor(() => messages.isSessionRunning(sessionId));
    messages.cleanupConnections(sessionId);
    await Promise.resolve();

    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(90, 'user', 'hello', 'cp-user-only'),
        historyRecord(91, 'bot', 'newer branch answer', 'cp-bot-only'),
      ]),
    );
    await messages.resumeSessionRun(sessionId);

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.filter((record) => String(record.id) === '90')).toHaveLength(
      1,
    );
    expect(records.filter((record) => String(record.id) === '91')).toHaveLength(
      1,
    );
    expect(records.includes(skipExchange.botRecord)).toBe(false);
    expect(records.includes(normalExchange.userRecord)).toBe(false);
    expect(records.includes(normalExchange.botRecord)).toBe(true);
    const errors = normalExchange.botRecord.content.message.filter(
      (part) => part.type === 'error',
    );
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({
      code: 'connection_error',
      message: 'Connection closed before the reply was saved.',
    });
  });

  it('does not resolve a failed regenerate against the replaced persisted reply', async () => {
    const sessionId = 'session-1';
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(70, 'user', 'hello', 'cp-old'),
        historyRecord(71, 'bot', 'old reply', 'cp-old'),
      ]),
    );
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    await messages.loadSessionMessages(sessionId);
    const records = messages.messagesBySession.get(sessionId) ?? [];
    const targetBot = records[1];
    const regenerateStream = manualSseResponse();
    let registerBody: Record<string, unknown> = {};
    http.fetchWithAuth.mockImplementationOnce((_url, init) => {
      registerBody = JSON.parse(String(init?.body || '{}'));
      return responseForAbortableStream(init, regenerateStream);
    });
    void messages.regenerateMessage(sessionId, targetBot);
    await waitFor(() => typeof registerBody.request_id === 'string');

    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    await messages.resumeSessionRun(sessionId);

    const after = messages.messagesBySession.get(sessionId) ?? [];
    expect(after.some((record) => String(record.id) === '71')).toBe(true);
    expect(after.includes(targetBot)).toBe(true);
    const errors = targetBot.content.message.filter(
      (part) => part.type === 'error',
    );
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({
      code: 'connection_error',
      message: 'Connection closed before the reply was saved.',
    });
  });

  it('reconciles a regenerate whose replacement row reuses the deleted id', async () => {
    const sessionId = 'session-1';
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(70, 'user', 'hello', 'cp-old'),
        historyRecord(71, 'bot', 'old reply', 'cp-old'),
      ]),
    );
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    await messages.loadSessionMessages(sessionId);
    const records = messages.messagesBySession.get(sessionId) ?? [];
    const targetBot = records[1];
    const regenerateStream = manualSseResponse();
    let registerBody: Record<string, unknown> = {};
    http.fetchWithAuth.mockImplementationOnce((_url, init) => {
      registerBody = JSON.parse(String(init?.body || '{}'));
      return responseForAbortableStream(init, regenerateStream);
    });
    void messages.regenerateMessage(sessionId, targetBot);
    await waitFor(() => typeof registerBody.request_id === 'string');

    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(70, 'user', 'hello', 'cp-new'),
        historyRecord(71, 'bot', 'new reply', 'cp-new'),
      ]),
    );
    await messages.resumeSessionRun(sessionId);

    const after = messages.messagesBySession.get(sessionId) ?? [];
    expect(after.map((record) => String(record.id))).toEqual(['70', '71']);
    expect(after.includes(targetBot)).toBe(false);
    expect(messages.messageParts(after[1])).toEqual([
      { type: 'plain', text: 'new reply' },
    ]);
  });

  it('keeps a primary placeholder from claiming a branch-tagged persisted reply', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const exchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-primary',
      parts: [{ type: 'plain', text: 'hello' }],
    });
    const initialStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, initialStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-primary',
      parts: [{ type: 'plain', text: 'hello' }],
      transport: 'sse',
      botRecord: exchange.botRecord,
      userRecord: exchange.userRecord,
    });
    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(90, 'user', 'hello', 'cp-branch', {
          group_id: 'group-1',
          index: 0,
          total: 2,
          provider: 'provider-1',
          model: 'model-0',
        }),
        historyRecord(91, 'bot', 'branch reply', 'cp-branch', {
          group_id: 'group-1',
          index: 0,
          total: 2,
          provider: 'provider-1',
          model: 'model-0',
        }),
      ]),
    );

    await messages.resumeSessionRun(sessionId);

    const after = messages.messagesBySession.get(sessionId) ?? [];
    expect(after.some((record) => String(record.id) === '91')).toBe(true);
    expect(after.includes(exchange.botRecord)).toBe(true);
    const errors = exchange.botRecord.content.message.filter(
      (part) => part.type === 'error',
    );
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({
      code: 'connection_error',
      message: 'Connection closed before the reply was saved.',
    });
  });

  it('reconciles an aborted SSE turn when the active websocket run finishes', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const wsExchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-ws',
      parts: [{ type: 'plain', text: 'hello ws' }],
    });
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-ws',
      parts: [{ type: 'plain', text: 'hello ws' }],
      transport: 'websocket',
      botRecord: wsExchange.botRecord,
      userRecord: wsExchange.userRecord,
    });
    const socket = testState.sockets[0];
    socket.emit({
      ct: 'chat',
      type: 'user_message_saved',
      message_id: 'request-ws',
      data: { id: 60, llm_checkpoint_id: 'cp-ws' },
    });
    socket.emit({
      ct: 'chat',
      type: 'run_started',
      message_id: 'request-ws',
      data: { run_id: 'request-ws' },
    });
    socket.emit({
      ct: 'chat',
      type: 'plain',
      message_id: 'request-ws',
      data: 'ws partial',
      streaming: true,
    });

    const sseExchange = messages.createLocalExchange({
      sessionId,
      messageId: 'request-sse',
      parts: [{ type: 'plain', text: 'hello sse' }],
    });
    const sseStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, sseStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-sse',
      parts: [{ type: 'plain', text: 'hello sse' }],
      transport: 'sse',
      botRecord: sseExchange.botRecord,
      userRecord: sseExchange.userRecord,
    });
    sseStream.push({ type: 'run_started', data: { run_id: 'run-sse' } });
    sseStream.push({ type: 'plain', data: 'sse partial', streaming: true });
    await waitFor(() => messages.isSessionRunning(sessionId));

    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    expect(messages.isSessionRunning(sessionId)).toBe(true);

    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(50, 'user', 'hello sse', 'cp-sse'),
        historyRecord(51, 'bot', 'saved sse', 'cp-sse'),
        historyRecord(60, 'user', 'hello ws', 'cp-ws'),
        historyRecord(61, 'bot', 'saved ws', 'cp-ws'),
      ]),
    );
    socket.emit({
      ct: 'chat',
      type: 'message_saved',
      message_id: 'request-ws',
      data: {
        id: 61,
        created_at: '2026-01-01T00:00:00Z',
        llm_checkpoint_id: 'cp-ws',
      },
    });
    socket.emit({
      ct: 'chat',
      type: 'end',
      message_id: 'request-ws',
      data: '',
    });
    await waitFor(
      () =>
        testState.getSession.mock.calls.length > 0 &&
        !messages.isSessionRunning(sessionId),
    );

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.some((record) => String(record.id) === '51')).toBe(true);
    expect(records.includes(sseExchange.userRecord)).toBe(false);
    expect(records.includes(sseExchange.botRecord)).toBe(false);
    expect(
      sseExchange.botRecord.content.message.some(
        (part) => part.type === 'error',
      ),
    ).toBe(false);
  });

  it('settles an abandoned pending turn when another SSE run completes', async () => {
    const sessionId = 'session-1';
    const messages = useMessages({ currentSessionId: ref(sessionId) });
    const abandoned = messages.createLocalExchange({
      sessionId,
      messageId: 'request-abandoned',
      parts: [{ type: 'plain', text: 'first' }],
    });
    const abandonedStream = manualSseResponse();
    http.fetchWithAuth.mockImplementationOnce((_url, init) =>
      responseForAbortableStream(init, abandonedStream),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-abandoned',
      parts: [{ type: 'plain', text: 'first' }],
      transport: 'sse',
      botRecord: abandoned.botRecord,
      userRecord: abandoned.userRecord,
    });
    abandonedStream.push({
      type: 'run_started',
      data: { run_id: 'run-abandoned' },
    });
    abandonedStream.push({
      type: 'message_saved',
      data: {
        id: 80,
        created_at: '2026-01-01T00:00:00Z',
        llm_checkpoint_id: 'cp-abandoned',
      },
    });
    abandonedStream.push({
      type: 'plain',
      data: 'partial',
      streaming: true,
    });
    await waitFor(() => messages.isSessionRunning(sessionId));

    messages.cleanupConnections(sessionId);
    await Promise.resolve();
    expect(messages.isSessionRunning(sessionId)).toBe(false);

    const completed = messages.createLocalExchange({
      sessionId,
      messageId: 'request-completed',
      parts: [{ type: 'plain', text: 'second' }],
    });
    http.fetchWithAuth.mockResolvedValueOnce(
      sseResponse([
        { type: 'run_started', data: { run_id: 'run-completed' } },
        { type: 'plain', data: 'second answer', streaming: true },
        {
          type: 'end',
          data: '',
          streaming: false,
          message_id: 'run-completed',
        },
      ]),
    );
    testState.getSession.mockResolvedValue(
      sessionResponse([
        historyRecord(80, 'user', 'first', 'cp-abandoned'),
        historyRecord(81, 'bot', 'saved first', 'cp-abandoned'),
      ]),
    );
    messages.sendMessageStream({
      sessionId,
      messageId: 'request-completed',
      parts: [{ type: 'plain', text: 'second' }],
      transport: 'sse',
      botRecord: completed.botRecord,
      userRecord: completed.userRecord,
    });

    await waitFor(
      () =>
        testState.getSession.mock.calls.length > 0 &&
        !messages.isSessionRunning(sessionId),
    );

    const records = messages.messagesBySession.get(sessionId) ?? [];
    expect(records.some((record) => String(record.id) === '81')).toBe(true);
    expect(records.includes(abandoned.userRecord)).toBe(false);
    expect(records.includes(abandoned.botRecord)).toBe(false);
    expect(
      abandoned.botRecord.content.message.some(
        (part) => part.type === 'error',
      ),
    ).toBe(false);
  });
});
