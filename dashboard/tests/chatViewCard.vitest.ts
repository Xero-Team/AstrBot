import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';

const http = vi.hoisted(() => ({ fetchWithAuth: vi.fn() }));

vi.mock('@/api/http', () => ({
  fetchWithAuth: http.fetchWithAuth,
}));

import ChatViewCard from '@/components/chat/ChatViewCard.vue';
import { useI18n } from '@/i18n/composables';
import {
  ChatViewRequestError,
  viewActionKey,
  type ViewActionHandler,
  type ViewReceipt,
} from '@/utils/chatViews';
import { mountWithVuetify } from './utils/mountWithVuetify';

const instanceId = 'instance-1';
const nonce = 'nonce-1';

class FakePort {
  readonly sent: unknown[] = [];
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

  postMessage(message: unknown) {
    this.sent.push(message);
  }

  dispatch(message: unknown) {
    this.listener?.(new MessageEvent('message', { data: message }));
  }
}

class FakeMessageChannel {
  static created: FakeMessageChannel[] = [];
  readonly port1 = new FakePort();
  readonly port2 = new FakePort();

  constructor() {
    FakeMessageChannel.created.push(this);
  }
}

function detailsResponse(overrides: Record<string, unknown> = {}) {
  return {
    ok: true,
    status: 200,
    headers: { get: () => 'application/json' },
    json: async () => ({
      status: 'ok',
      data: {
        id: 'view-1',
        name: 'card',
        title: 'Card',
        description: 'Card description',
        target: 'chat_message',
        data: { count: 1 },
        revision: 1,
        text: 'Fallback text',
        actions: ['approve'],
        plugin: { name: 'plugin', display_name: 'Plugin' },
        session: {
          protocol_version: 1,
          instance_id: instanceId,
          iframe_url: '/api/chat-views/v1/sessions/handle-1/',
          handshake_nonce: nonce,
          expires_at: '2099-07-17T12:00:00Z',
        },
        ...overrides,
      },
    }),
  };
}

function mountCard(options: {
  id?: string;
  title?: string;
  text?: string;
  runAction?: ViewActionHandler;
} = {}) {
  const provide = options.runAction
    ? { [viewActionKey]: options.runAction }
    : {};
  return mountWithVuetify(ChatViewCard, {
    props: {
      part: {
        type: 'view',
        id: options.id ?? 'view-1',
        name: 'card',
        title: options.title,
        text: options.text ?? 'Fallback text',
      },
      isDark: false,
    },
    global: { provide },
  });
}

function connect(
  wrapper: ReturnType<typeof mountCard>,
  ready: Record<string, unknown> = {
    protocol: 'astrbot.chat-view',
    version: 1,
    kind: 'ready',
    instance_id: instanceId,
    nonce,
  },
) {
  const frame = wrapper.get('iframe').element as HTMLIFrameElement;
  const frameWindow = { postMessage: vi.fn() } as unknown as Window;
  Object.defineProperty(frame, 'contentWindow', {
    configurable: true,
    value: frameWindow,
  });
  window.dispatchEvent(
    new MessageEvent('message', { source: frameWindow, data: ready }),
  );
  return { frame, frameWindow };
}

async function setupConnected(
  runAction: ViewActionHandler,
  overrides: Record<string, unknown> = {},
) {
  http.fetchWithAuth.mockResolvedValueOnce(detailsResponse(overrides));
  const wrapper = mountCard({ runAction });
  await flushPromises();
  const { frame, frameWindow } = connect(wrapper);
  await flushPromises();
  return { wrapper, frame, frameWindow };
}

beforeEach(() => {
  FakeMessageChannel.created = [];
  vi.stubGlobal('MessageChannel', FakeMessageChannel);
  http.fetchWithAuth.mockReset();
});

afterEach(async () => {
  vi.unstubAllGlobals();
  await useI18n().setLocale('en-US');
});

describe('ChatViewCard', () => {
  it('loads a view, mounts a sandboxed iframe, and sends context after handshake', async () => {
    http.fetchWithAuth.mockResolvedValueOnce(detailsResponse());
    const wrapper = mountCard({ title: 'Fallback title' });
    await flushPromises();

    expect(http.fetchWithAuth).toHaveBeenCalledWith(
      '/api/v1/chat/views/view-1',
      { signal: expect.any(AbortSignal) },
    );
    expect(wrapper.find('.chat-view-card__fallback').text()).toContain(
      'Fallback text',
    );
    expect(wrapper.find('[data-testid="chat-view-frame"]').exists()).toBe(true);
    const frame = wrapper.get('iframe');
    expect(frame.attributes('sandbox')).toBe('allow-scripts');
    expect(frame.attributes('referrerpolicy')).toBe('no-referrer');
    expect(frame.attributes('allow')).toBe('');
    expect(frame.attributes('title')).toBe('Card');
    expect(frame.attributes('src')).toContain(
      '/api/chat-views/v1/sessions/handle-1/#instance=instance-1&channel=nonce-1',
    );
    expect(FakeMessageChannel.created).toHaveLength(0);

    const { frameWindow } = connect(wrapper);
    await flushPromises();

    expect(frameWindow.postMessage).toHaveBeenCalledOnce();
    const [message, targetOrigin, transfer] = frameWindow.postMessage.mock
      .calls[0] as [unknown, string, unknown[]];
    expect(message).toEqual({
      protocol: 'astrbot.chat-view',
      version: 1,
      kind: 'connect',
      instance_id: instanceId,
      nonce,
    });
    expect(targetOrigin).toBe('*');
    expect(transfer).toHaveLength(1);
    expect(transfer[0]).toBe(FakeMessageChannel.created[0].port2);

    const channel = FakeMessageChannel.created[0];
    expect(channel.port1.sent[0]).toMatchObject({
      protocol_version: 1,
      instance_id: instanceId,
      kind: 'context',
      context: {
        view_id: 'view-1',
        view_name: 'card',
        title: 'Card',
        revision: 1,
        data: { count: 1 },
        text: 'Fallback text',
        locale: 'en-US',
        actions: ['approve'],
        theme: { is_dark: false },
      },
    });
    expect(wrapper.find('.chat-view-card__fallback').exists()).toBe(false);
    wrapper.unmount();
    expect(channel.port1.closed).toBe(true);
  });

  it('shows the fallback when the view cannot be loaded or the id is missing', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    http.fetchWithAuth.mockResolvedValueOnce({
      ok: false,
      status: 404,
      headers: { get: () => 'application/json' },
      json: async () => ({
        status: 'error',
        code: 'VIEW_UNAVAILABLE',
        message: 'Denied',
      }),
    });
    const wrapper = mountCard();
    await flushPromises();
    expect(wrapper.find('iframe').exists()).toBe(false);
    expect(wrapper.find('.chat-view-card__status').text()).toBe(
      'This interactive view is unavailable.',
    );
    errorSpy.mockClear();

    const missing = mountCard({ id: '' });
    await flushPromises();
    expect(http.fetchWithAuth).toHaveBeenCalledOnce();
    expect(missing.find('.chat-view-card__status').text()).toBe(
      'This interactive view is unavailable.',
    );
    missing.unmount();
  });

  it('handles actions through the provided handler and refreshes context', async () => {
    const runAction = vi.fn(async (): Promise<ViewReceipt> => ({
      snapshot: { data: { count: 2 }, revision: 2 },
      error: null,
    }));
    const { wrapper } = await setupConnected(runAction);
    const channel = FakeMessageChannel.created[0];
    expect(channel.port1.sent).toHaveLength(1);

    channel.port1.dispatch({
      protocol_version: 1,
      instance_id: instanceId,
      kind: 'action',
      request_id: 'request-1',
      action_id: 'approve',
      data: { choice: 'yes' },
    });
    await flushPromises();

    expect(runAction).toHaveBeenCalledWith(
      'view-1',
      {
        action_id: 'approve',
        interaction_id: 'request-1',
        expected_revision: 1,
        data: { choice: 'yes' },
      },
      expect.any(AbortSignal),
    );
    expect(channel.port1.sent.at(-1)).toMatchObject({
      kind: 'action_result',
      request_id: 'request-1',
      ok: true,
      receipt: { snapshot: { data: { count: 2 }, revision: 2 } },
      error: null,
    });

    await useI18n().setLocale('zh-CN');
    await flushPromises();
    expect(channel.port1.sent.at(-1)).toMatchObject({
      kind: 'context',
      context: {
        revision: 2,
        data: { count: 2 },
        locale: 'zh-CN',
      },
    });
    wrapper.unmount();
  });

  it('rejects undeclared actions and maps handler failures to public errors', async () => {
    const runAction = vi.fn(async (): Promise<ViewReceipt> => {
      throw new ChatViewRequestError('Stale view', 'REVISION_CONFLICT', {
        data: { count: 3 },
        revision: 3,
      });
    });
    const { wrapper } = await setupConnected(runAction);
    const channel = FakeMessageChannel.created[0];

    channel.port1.dispatch({
      protocol_version: 1,
      instance_id: instanceId,
      kind: 'action',
      request_id: 'request-1',
      action_id: 'delete',
      data: {},
    });
    await flushPromises();
    expect(runAction).not.toHaveBeenCalled();
    expect(channel.port1.sent.at(-1)).toMatchObject({
      kind: 'action_result',
      request_id: 'request-1',
      ok: false,
      error: { code: 'ACTION_NOT_ALLOWED' },
    });

    channel.port1.dispatch({
      protocol_version: 1,
      instance_id: instanceId,
      kind: 'action',
      request_id: 'request-2',
      action_id: 'approve',
      data: {},
    });
    await flushPromises();
    expect(channel.port1.sent.at(-1)).toMatchObject({
      kind: 'action_result',
      request_id: 'request-2',
      ok: false,
      receipt: { snapshot: { data: { count: 3 }, revision: 3 } },
      error: { code: 'REVISION_CONFLICT', message: 'Stale view' },
    });
    wrapper.unmount();
  });

  it('maps plain thrown errors and missing handlers to ACTION_FAILED', async () => {
    const failing = vi.fn(async (): Promise<ViewReceipt> => {
      throw { code: 'ACTION_IN_PROGRESS', message: 'Busy', retryable: true };
    });
    const { wrapper } = await setupConnected(failing);
    const channel = FakeMessageChannel.created[0];
    channel.port1.dispatch({
      protocol_version: 1,
      instance_id: instanceId,
      kind: 'action',
      request_id: 'request-1',
      action_id: 'approve',
      data: {},
    });
    await flushPromises();
    expect(channel.port1.sent.at(-1)).toMatchObject({
      ok: false,
      error: { code: 'ACTION_IN_PROGRESS', message: 'Busy', retryable: true },
    });
    wrapper.unmount();

    http.fetchWithAuth.mockResolvedValueOnce(detailsResponse());
    const noHandler = mountCard();
    await flushPromises();
    connect(noHandler);
    await flushPromises();
    const second = FakeMessageChannel.created.at(-1)!;
    second.port1.dispatch({
      protocol_version: 1,
      instance_id: instanceId,
      kind: 'action',
      request_id: 'request-2',
      action_id: 'approve',
      data: {},
    });
    await flushPromises();
    expect(second.port1.sent.at(-1)).toMatchObject({
      ok: false,
      error: { code: 'ACTION_FAILED' },
    });
    noHandler.unmount();
  });

  it('fails closed on protocol errors, duplicate loads, expiry, and view dispose', async () => {
    const { wrapper } = await setupConnected(vi.fn());
    const channel = FakeMessageChannel.created[0];

    channel.port1.dispatch({ protocol_version: 1, instance_id: instanceId });
    await flushPromises();
    expect(wrapper.find('iframe').exists()).toBe(false);
    expect(wrapper.find('.chat-view-card__status').text()).toBe(
      'This interactive view is unavailable.',
    );
    expect(channel.port1.closed).toBe(true);
    wrapper.unmount();

    http.fetchWithAuth.mockResolvedValueOnce(detailsResponse());
    const duplicate = mountCard();
    await flushPromises();
    const { frame } = connect(duplicate);
    await flushPromises();
    window.dispatchEvent(
      new MessageEvent('message', {
        source: frame.contentWindow,
        data: {
          protocol: 'astrbot.chat-view',
          version: 1,
          kind: 'ready',
          instance_id: instanceId,
          nonce,
        },
      }),
    );
    await flushPromises();
    expect(duplicate.find('iframe').exists()).toBe(false);
    duplicate.unmount();

    http.fetchWithAuth.mockResolvedValueOnce(detailsResponse());
    const doubleLoad = mountCard();
    await flushPromises();
    const loads = doubleLoad.get('iframe');
    await loads.trigger('load');
    await loads.trigger('load');
    expect(doubleLoad.find('iframe').exists()).toBe(false);
    doubleLoad.unmount();

    http.fetchWithAuth.mockResolvedValueOnce({
      ok: true,
      status: 200,
      headers: { get: () => 'application/json' },
      json: async () => {
        const payload = await detailsResponse().json();
        payload.data.session.expires_at = '2000-01-01T00:00:00Z';
        return payload;
      },
    });
    const expired = mountCard();
    await flushPromises();
    expect(expired.find('iframe').exists()).toBe(false);
    expect(expired.find('.chat-view-card__status').text()).toBe(
      'This interactive view is unavailable.',
    );
    expired.unmount();

    const { wrapper: disposed } = await setupConnected(vi.fn());
    const disposedChannel = FakeMessageChannel.created.at(-1)!;
    disposedChannel.port1.dispatch({
      protocol_version: 1,
      instance_id: instanceId,
      kind: 'dispose',
    });
    await flushPromises();
    expect(disposed.find('iframe').exists()).toBe(false);
    disposed.unmount();
  });
});
