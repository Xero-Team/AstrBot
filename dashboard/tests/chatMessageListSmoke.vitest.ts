import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import ChatMessageList from '@/components/chat/ChatMessageList.vue';
import { messageBlocks } from '@/composables/messageContent';
import { mountWithVuetify } from './utils/mountWithVuetify';

const testState = vi.hoisted(() => ({
  copyToClipboard: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock('axios', () => ({
  default: {
    get: vi.fn(),
    create: vi.fn(() => ({
      interceptors: {
        request: { use: vi.fn() },
        response: { use: vi.fn() },
      },
    })),
  },
}));

vi.mock('@/api/v1', () => ({
  fileApi: {
    contentUrl: (id: string) => `/attachments/${id}`,
    byNameUrl: (name: string) => `/files/${name}`,
  },
}));

vi.mock('markstream-vue', () => ({
  setCustomComponents: vi.fn(),
}));

vi.mock('@/components/chat/RegenerateMenu.vue', () => ({
  default: {
    template: '<div class="regenerate-menu-stub"></div>',
  },
}));

vi.mock('@/components/chat/ThreadedMarkdownMessagePart.vue', () => ({
  default: {
    props: ['text', 'threads'],
    emits: ['open-thread'],
    template:
      '<button class="threaded-markdown-stub" @click="$emit(\'open-thread\', threads[0])">{{ text }}</button>',
  },
}));

vi.mock('@/components/chat/message_list_comps/MarkdownMessagePart.vue', () => ({
  default: {
    props: ['content'],
    template: '<div class="markdown-message-part-stub">{{ content }}</div>',
  },
}));

vi.mock('@/utils/clipboard', () => ({
  copyToClipboard: (...args: unknown[]) => testState.copyToClipboard(...args),
}));

vi.mock('@/utils/toast', () => ({
  useToast: () => ({
    success: testState.toastSuccess,
    error: testState.toastError,
  }),
}));

vi.mock('@/components/chat/message_list_comps/ReasoningBlock.vue', () => ({
  default: {
    props: ['parts', 'showSidebarAction', 'sidebarActive'],
    emits: ['open'],
    template:
      '<div class="reasoning-block-stub"><button class="reasoning-header-stub" type="button">{{ parts.length }}|{{ showSidebarAction }}</button><button v-if="showSidebarAction" class="reasoning-sidebar-btn-stub" type="button" @click="$emit(\'open\')">open sidebar</button></div>',
  },
}));

vi.mock('@/components/chat/message_list_comps/ToolCallCard.vue', () => ({
  default: {
    props: ['toolCall'],
    template:
      '<div class="tool-call-card-stub">{{ toolCall.name || "tool" }}</div>',
  },
}));

vi.mock('@/components/chat/message_list_comps/ToolCallItem.vue', () => ({
  default: {
    template:
      '<div class="tool-call-item-stub"><slot name="label" /><slot name="details" /></div>',
  },
}));

vi.mock('@/components/chat/message_list_comps/IPythonToolBlock.vue', () => ({
  default: {
    props: ['toolCall'],
    template:
      '<div class="ipython-tool-block-stub">{{ toolCall.name || "python" }}</div>',
  },
}));

vi.mock('@/components/chat/message_list_comps/ActionRef.vue', () => ({
  default: {
    props: ['refs'],
    emits: ['open-refs'],
    template:
      '<button class="action-ref-stub" @click="$emit(\'open-refs\', refs)">refs</button>',
  },
}));

vi.mock('@/components/shared/ThemeAwareMarkdownCodeBlock.vue', () => ({
  default: {
    template: '<div class="code-block-stub"></div>',
  },
}));

vi.mock('@/components/chat/ChatViewCard.vue', () => ({
  default: {
    props: ['part', 'isDark'],
    template:
      '<div class="chat-view-card-stub" :data-view-id="part.id" :data-dark="isDark ? \'1\' : \'0\'">{{ part.text }}</div>',
  },
}));

vi.mock('@/components/shared/StyledMenu.vue', () => ({
  default: {
    template:
      '<div class="styled-menu-stub"><slot name="activator" :props="{}" /><slot /></div>',
  },
}));

vi.mock('@/components/chat/message_list_comps/RefNode.vue', () => ({
  default: {
    template: '<span class="ref-node-stub"></span>',
  },
}));

vi.mock('@/components/chat/message_list_comps/ThreadNode.vue', () => ({
  default: {
    template: '<span class="thread-node-stub"></span>',
  },
}));

const botMessage = {
  id: 'bot-1',
  created_at: '2026-06-29T12:00:00Z',
  threads: [
    {
      thread_id: 'thread-1',
      parent_session_id: 'session-1',
      parent_message_id: 1,
      base_checkpoint_id: 'cp-1',
      selected_text: 'Investigate provider issue',
    },
  ],
  content: {
    type: 'bot',
    refs: {
      used: [
        {
          title: 'AstrBot Docs',
          url: 'https://example.com/docs',
        },
      ],
    },
    agentStats: {
      token_usage: { input_other: 12, output: 34 },
      duration: 1.2,
    },
    message: [
      {
        type: 'think',
        think: 'Step one',
      },
      {
        type: 'plain',
        text: 'Final answer',
      },
      {
        type: 'tool_call',
        tool_calls: [
          {
            id: 'tool-1',
            name: 'search_web',
            arguments: { query: 'astrbot' },
            finished_ts: 1,
          },
          {
            id: 'tool-2',
            name: 'python_exec',
            arguments: { code: 'print(1)' },
          },
        ],
      },
    ],
  },
};

const userMessage = {
  id: 'user-1',
  created_at: '2026-06-29T11:59:00Z',
  content: {
    type: 'user',
    message: [{ type: 'plain', text: 'Please investigate' }],
  },
};

describe('ChatMessageList smoke', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    testState.copyToClipboard.mockReset();
    testState.toastSuccess.mockReset();
    testState.toastError.mockReset();
  });

  it('renders mixed bot content and emits thread / refs actions without warnings', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});

    const wrapper = mountWithVuetify(ChatMessageList, {
      props: {
        messages: [
          {
            id: 'bot-1',
            created_at: '2026-06-29T12:00:00Z',
            threads: [
              {
                thread_id: 'thread-1',
                parent_session_id: 'session-1',
                parent_message_id: 1,
                base_checkpoint_id: 'cp-1',
                selected_text: 'Investigate provider issue',
              },
            ],
            content: {
              type: 'bot',
              refs: {
                used: [
                  {
                    title: 'AstrBot Docs',
                    url: 'https://example.com/docs',
                  },
                ],
              },
              agentStats: {
                token_usage: { input_other: 12, output: 34 },
                duration: 1.2,
              },
              message: [
                {
                  type: 'think',
                  think: 'Step one',
                },
                {
                  type: 'plain',
                  text: 'Final answer',
                },
                {
                  type: 'tool_call',
                  tool_calls: [
                    {
                      id: 'tool-1',
                      name: 'search_web',
                      arguments: { query: 'astrbot' },
                      finished_ts: 1,
                    },
                    {
                      id: 'tool-2',
                      name: 'python_exec',
                      arguments: { code: 'print(1)' },
                    },
                  ],
                },
              ],
            },
          },
        ],
        isDark: false,
        isStreaming: false,
        enableRegenerate: true,
        enableThreadSelection: true,
        manageRefsSidebar: false,
      },
    });

    await flushPromises();
    expect(wrapper.findAll('.reasoning-block-stub')).toHaveLength(2);
    expect(
      wrapper.findAll('.reasoning-header-stub').map((node) => node.text()),
    ).toEqual(['1|true', '1|true']);
    expect(wrapper.findAll('.reasoning-sidebar-btn-stub')).toHaveLength(2);
    expect(wrapper.find('.chat-message-list').classes()).not.toContain(
      'is-touch',
    );
    expect(wrapper.find('.message-meta-actions').exists()).toBe(true);
    expect(wrapper.find('.threaded-markdown-stub').text()).toBe('Final answer');
    expect(wrapper.find('.tool-call-card-stub').exists()).toBe(false);
    expect(wrapper.find('.ipython-tool-block-stub').exists()).toBe(false);

    await wrapper.find('.threaded-markdown-stub').trigger('click');
    expect(wrapper.emitted('openThread')?.[0]?.[0]).toMatchObject({
      thread_id: 'thread-1',
    });

    await wrapper.find('.action-ref-stub').trigger('click');
    expect(wrapper.emitted('openRefs')?.[0]?.[0]).toMatchObject({
      used: [{ title: 'AstrBot Docs', url: 'https://example.com/docs' }],
    });

    expect(
      warnSpy.mock.calls.some((args) =>
        args.some(
          (arg) =>
            String(arg).includes('Extraneous non-props attributes') ||
            String(arg).includes(
              'Component inside <Transition> renders non-element root node',
            ),
        ),
      ),
    ).toBe(false);
  });

  it('opens the reasoning sidebar from the dedicated button only', async () => {
    const wrapper = mountWithVuetify(ChatMessageList, {
      props: {
        messages: [botMessage],
      },
    });
    await flushPromises();

    await wrapper.find('.reasoning-header-stub').trigger('click');
    expect(wrapper.emitted('openReasoning')).toBeUndefined();

    await wrapper.find('.reasoning-sidebar-btn-stub').trigger('click');
    expect(wrapper.emitted('openReasoning')?.[0]?.[0]).toMatchObject({
      message: { id: 'bot-1' },
      blockIndex: 0,
    });
  });

  it('does not offer a sidebar action in the thread variant', async () => {
    const wrapper = mountWithVuetify(ChatMessageList, {
      props: {
        messages: [botMessage],
        variant: 'thread',
      },
    });
    await flushPromises();

    expect(wrapper.find('.reasoning-sidebar-btn-stub').exists()).toBe(false);
  });

  it('keeps the preview image source after closing the overlay', async () => {
    const wrapper = mountWithVuetify(ChatMessageList, {
      props: {
        messages: [
          {
            id: 'bot-image',
            created_at: '2026-06-29T12:00:00Z',
            content: {
              type: 'bot',
              message: [
                {
                  type: 'image',
                  attachment_id: 'img-1',
                  filename: 'photo.png',
                },
              ],
            },
          },
        ],
      },
    });
    await flushPromises();

    await wrapper.get('.image-part').trigger('click');
    await flushPromises();
    const preview = document.body.querySelector<HTMLImageElement>(
      '.image-preview-overlay img',
    );
    expect(preview?.getAttribute('src')).toBe('/attachments/img-1');

    document.body
      .querySelector<HTMLElement>('.image-preview-overlay')
      ?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    await flushPromises();
    expect(preview?.getAttribute('src')).toBe('/attachments/img-1');
  });

  it('keeps bot images visible in order outside thinking and tool calls across history reload', async () => {
    const content = {
      type: 'bot',
      message: [
        { type: 'image', attachment_id: 'img-1', filename: 'first.png' },
        { type: 'think', think: 'Planning the answer' },
        {
          type: 'tool_call',
          tool_calls: [{ id: 'tool-1', name: 'search_web', arguments: {} }],
        },
        { type: 'image', attachment_id: 'img-2', filename: 'second.png' },
        { type: 'plain', text: 'Final answer' },
      ],
    };
    const record = {
      id: 'bot-images-order',
      created_at: '2026-06-29T12:30:00Z',
      threads: [
        {
          thread_id: 'thread-images',
          parent_session_id: 'session-1',
          parent_message_id: 1,
          base_checkpoint_id: 'cp-1',
          selected_text: 'Question',
        },
      ],
      content,
    };

    const assertSequence = async (message, shouldMount: boolean) => {
      const blocks = messageBlocks(message.content);
      expect(blocks.map((block) => block.kind)).toEqual([
        'content',
        'thinking',
        'content',
      ]);
      expect(
        blocks
          .filter((block) => block.kind === 'thinking')
          .flatMap((block) =>
            block.parts.some((part) => part.type === 'image'),
          ),
      ).toEqual([false]);
      expect(
        blocks
          .filter((block) => block.kind === 'content')
          .flatMap((block) =>
            block.parts.map((part) =>
              part.type === 'image' ? part.attachment_id : part.text,
            ),
          ),
      ).toEqual(['img-1', 'img-2', 'Final answer']);

      if (!shouldMount) return;
      const wrapper = mountWithVuetify(ChatMessageList, {
        props: { messages: [message] },
      });
      await flushPromises();
      const orderedNodes = Array.from(
        wrapper.element.querySelectorAll(
          '.message-bubble .image-part, .message-bubble .threaded-markdown-stub',
        ),
      ).map((node) =>
        node.classList.contains('image-part')
          ? node.querySelector('img')?.getAttribute('src')
          : node.textContent?.trim(),
      );
      expect(orderedNodes).toEqual([
        '/attachments/img-1',
        '/attachments/img-2',
        'Final answer',
      ]);
      expect(wrapper.findAll('.reasoning-block-stub')).toHaveLength(1);
      expect(wrapper.find('.reasoning-block-stub').findAll('img')).toHaveLength(
        0,
      );
    };

    await assertSequence(record, true);
    await assertSequence(JSON.parse(JSON.stringify(record)), true);
  });

  it('copies user and bot messages with a toast', async () => {
    testState.copyToClipboard.mockResolvedValue(true);
    const wrapper = mountWithVuetify(ChatMessageList, {
      props: {
        messages: [userMessage, botMessage],
      },
    });
    await flushPromises();

    const copyButtons = wrapper.findAll('.message-copy-btn');
    expect(copyButtons.length).toBeGreaterThanOrEqual(2);

    await copyButtons[0].trigger('click');
    await flushPromises();
    expect(testState.copyToClipboard).toHaveBeenCalled();
    expect(testState.toastSuccess).toHaveBeenCalledWith('Copied');
  });

  it('renders action rows and emits button clicks with the source message', async () => {
    const wrapper = mountWithVuetify(ChatMessageList, {
      props: {
        messages: [
          {
            id: 'bot-buttons',
            created_at: '2026-06-29T12:01:00Z',
            content: {
              type: 'bot',
              message: [
                { type: 'plain', text: 'Choose an action' },
                {
                  type: 'actionrow',
                  buttons: [
                    {
                      id: 'confirm',
                      label: 'Confirm',
                      style: 'primary',
                      action: {
                        type: 'callback',
                        callback_data: 'astrbot:abc',
                      },
                    },
                  ],
                },
              ],
            },
          },
        ],
      },
    });
    await flushPromises();

    const button = wrapper.find('.button-action-row button.message-button');
    expect(button.exists()).toBe(true);
    await button.trigger('click');
    expect(wrapper.emitted('buttonClick')).toEqual([
      [
        {
          message: expect.objectContaining({ id: 'bot-buttons' }),
          callbackData: 'astrbot:abc',
        },
      ],
    ]);
  });

  it('renders interactive view parts through the view card', async () => {
    const wrapper = mountWithVuetify(ChatMessageList, {
      props: {
        messages: [
          {
            id: 'bot-view',
            created_at: '2026-06-29T12:02:00Z',
            content: {
              type: 'bot',
              message: [
                { type: 'plain', text: 'Result' },
                {
                  type: 'view',
                  id: 'view-1',
                  name: 'card',
                  title: 'Card',
                  text: 'Fallback text',
                },
              ],
            },
          },
        ],
        isDark: true,
      },
    });
    await flushPromises();

    const card = wrapper.find('.chat-view-card-stub');
    expect(card.exists()).toBe(true);
    expect(card.attributes('data-view-id')).toBe('view-1');
    expect(card.attributes('data-dark')).toBe('1');
    expect(card.text()).toBe('Fallback text');
  });
});
