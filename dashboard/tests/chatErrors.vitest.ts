import { flushPromises } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import ChatErrorCard from '@/components/chat/message_list_comps/ChatErrorCard.vue';
import { createStreamPayloadHandlers } from '@/composables/chatStreamPayload';
import {
  messageBlocks,
  normalizeMessageParts,
} from '@/composables/messageContent';
import { appendError } from '@/composables/messageRecordMutations';
import type { ChatRecord, StreamPayload } from '@/domain/chat';
import { mountWithVuetify } from './utils/mountWithVuetify';

function createHandlers() {
  return createStreamPayloadHandlers({
    activeConnections: {},
    getRecords: () => [],
    resolvePartMedia: vi.fn().mockResolvedValue(undefined),
    resolveRecordMedia: vi.fn().mockResolvedValue(undefined),
    normalizeHistoryRecord: (record) => record as ChatRecord,
    clearWebChatStepUpTokens: vi.fn(),
  });
}

describe('chat error parts', () => {
  it.each(['sse', 'websocket'] as const)(
    '%s retains error identity and partial output through completion and history',
    (transport) => {
      const { processStreamPayload } = createHandlers();
      const record: ChatRecord = {
        content: { type: 'bot', message: [], isLoading: true },
      };
      const frames: StreamPayload[] = [
        { type: 'plain', data: 'Partial answer', streaming: true },
        {
          type: 'error',
          data: { code: 'noProvider', message: 'No available model' },
        },
        { type: 'complete', data: 'Partial answer', streaming: true },
        { type: 'end' },
      ];
      for (const frame of frames) {
        processStreamPayload(
          record,
          transport === 'sse' ? frame : { ...frame, ct: 'chat', t: frame.type },
        );
      }

      const expected = [
        { type: 'plain', text: 'Partial answer' },
        { type: 'error', code: 'noProvider', message: 'No available model' },
      ];
      expect(JSON.parse(JSON.stringify(record.content.message))).toEqual(
        expected,
      );
      expect(record.content.isLoading).toBe(false);
      const restored = normalizeMessageParts(
        JSON.parse(JSON.stringify(record.content.message)),
      );
      expect(JSON.parse(JSON.stringify(restored))).toEqual(expected);
      expect(
        messageBlocks({ ...record.content, message: restored })[0].kind,
      ).toBe('content');
    },
  );

  it('turns legacy, unknown, and thrown errors into error parts', () => {
    const { processStreamPayload } = createHandlers();
    const record: ChatRecord = { content: { type: 'bot', message: [] } };
    processStreamPayload(record, {
      type: 'error',
      data: 'Legacy failure',
    });
    processStreamPayload(record, {
      type: 'error',
      data: { code: 'future_error', message: 'Unknown failure' },
    });
    appendError(record, new Error('Disconnected'), 'connection_error');

    expect(JSON.parse(JSON.stringify(record.content.message))).toEqual([
      { type: 'error', code: 'agent_error', message: 'Legacy failure' },
      { type: 'error', code: 'future_error', message: 'Unknown failure' },
      { type: 'error', code: 'connection_error', message: 'Disconnected' },
    ]);
  });
});

describe('ChatErrorCard', () => {
  it('offers model configuration for missing models', async () => {
    const wrapper = mountWithVuetify(ChatErrorCard, {
      props: { code: 'noProvider', message: 'No model configured' },
    });
    await flushPromises();

    expect(wrapper.find('.error-title').text()).toBe('No chat model available');
    expect(wrapper.find('.error-details pre').text()).toBe(
      'No model configured',
    );
    await wrapper.find('.configure-button').trigger('click');
    expect(wrapper.emitted('configureModels')).toHaveLength(1);
  });

  it('renders a generic failure without a configuration action', async () => {
    const wrapper = mountWithVuetify(ChatErrorCard, {
      props: { code: 'agent_error', message: 'Provider request failed' },
    });
    await flushPromises();

    expect(wrapper.find('.error-title').text()).toBe(
      'This reply could not be completed',
    );
    expect(wrapper.find('.configure-button').exists()).toBe(false);
  });
});
