/* eslint-disable vue/one-component-per-file */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, nextTick, ref } from 'vue';
import { readFileSync } from 'node:fs';
import { flushPromises } from '@vue/test-utils';
import ReasoningSidebar from '@/components/chat/ReasoningSidebar.vue';
import ThreadPanel from '@/components/chat/ThreadPanel.vue';
import RefsSidebar from '@/components/chat/message_list_comps/RefsSidebar.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const testState = vi.hoisted(() => ({
  getThreadMock: vi.fn(),
  fetchWithAuthMock: vi.fn(),
  chatMessageListStub: {
    props: ['messages'],
    template:
      '<div class="chat-message-list-stub">{{ messages[1]?.content?.message?.[0]?.text || messages.length }}</div>',
  },
  reasoningTimelineStub: {
    props: ['parts', 'reasoning'],
    template:
      '<div class="reasoning-timeline-stub">{{ parts.length }}-{{ reasoning || "" }}</div>',
  },
}));

vi.mock('@/api/v1', () => ({
  chatApi: {
    getThread: testState.getThreadMock,
    sendThreadMessageUrl: (threadId: string) => `/threads/${threadId}/messages`,
  },
}));

vi.mock('@/api/http', () => ({
  fetchWithAuth: testState.fetchWithAuthMock,
}));

vi.mock('@/components/chat/ChatMessageList.vue', () => ({
  default: testState.chatMessageListStub,
}));

vi.mock('@/components/chat/message_list_comps/ReasoningTimeline.vue', () => ({
  default: testState.reasoningTimelineStub,
}));

function hasNonElementRootWarning(calls: unknown[][]) {
  return calls.some((args) =>
    args.some((arg) =>
      String(arg).includes(
        'Component inside <Transition> renders non-element root node',
      ),
    ),
  );
}

describe('chat side panels', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('hides a leaving panel during a switch while a solo close still slides out', async () => {
    testState.getThreadMock.mockResolvedValue({
      data: { data: { history: [] } },
    });
    const Host = defineComponent({
      components: { ReasoningSidebar, ThreadPanel },
      setup() {
        const threadOpen = ref(true);
        const reasoningOpen = ref(false);
        return {
          threadOpen,
          reasoningOpen,
          thread: {
            thread_id: 'thread-1',
            selected_text: 'Selected thread excerpt',
          },
          switchPanel() {
            threadOpen.value = false;
            reasoningOpen.value = true;
          },
        };
      },
      template: `
        <div class="chat-ui">
          <main
            class="chat-main"
            :class="{ 'has-side-panel': threadOpen || reasoningOpen }"
          />
          <button class="switch-panel" @click="switchPanel">switch</button>
          <ThreadPanel v-model="threadOpen" :thread="thread" :is-dark="false" />
          <ReasoningSidebar v-model="reasoningOpen" :parts="[]" reasoning="step 1" />
        </div>
      `,
    });

    const wrapper = mountWithVuetify(Host, {
      global: { stubs: { transition: false } },
    });
    await flushPromises();

    await wrapper.get('.switch-panel').trigger('click');
    expect(wrapper.get('.chat-main').classes()).toContain('has-side-panel');
    expect(wrapper.get('.thread-panel').classes()).toContain(
      'chat-panel-leave-active',
    );
    expect(wrapper.get('.reasoning-sidebar').classes()).toEqual(
      expect.arrayContaining([
        'chat-panel-enter-active',
        'chat-panel-enter-from',
      ]),
    );
    const css = readFileSync(
      'src/components/chat/chatPanelTransition.css',
      'utf8',
    ).replace(/\s+/g, ' ');
    expect(css).toContain(
      '.chat-main.has-side-panel ~ .chat-side-panel.chat-panel-leave-active',
    );
    expect(css).toContain(
      '.chat-main.has-side-panel ~ .chat-side-panel-host:has(.chat-panel-leave-active)',
    );
    expect(css).toContain(
      '.chat-ui:has(.chat-panel-leave-active) .chat-side-panel.chat-panel-enter-active { transition: none; }',
    );
    expect(css).toContain(
      '.chat-ui:has(.chat-panel-leave-active) .chat-side-panel.chat-panel-enter-from { transform: none; opacity: 1; }',
    );

    const soloHost = defineComponent({
      components: { ReasoningSidebar },
      setup() {
        const reasoningOpen = ref(true);
        return { reasoningOpen };
      },
      template: `
        <div class="chat-ui">
          <main
            class="chat-main"
            :class="{ 'has-side-panel': reasoningOpen }"
          />
          <ReasoningSidebar v-model="reasoningOpen" :parts="[]" reasoning="step 1" />
        </div>
      `,
    });
    const solo = mountWithVuetify(soloHost, {
      global: { stubs: { transition: false } },
    });
    await flushPromises();
    solo.vm.reasoningOpen = false;
    await nextTick();

    expect(solo.get('.chat-main').classes()).not.toContain('has-side-panel');
    expect(solo.get('.reasoning-sidebar').classes()).toContain(
      'chat-panel-leave-active',
    );
  });

  it('renders ReasoningSidebar inside a parent Transition without root warnings', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const Host = defineComponent({
      components: { ReasoningSidebar },
      data: () => ({ open: true }),
      template:
        '<Transition name="host-fade"><ReasoningSidebar v-if="open" v-model="open" :parts="[]" reasoning="step 1" /></Transition>',
    });

    const wrapper = mountWithVuetify(Host);
    await flushPromises();

    expect(wrapper.find('.reasoning-timeline-stub').text()).toBe('0-step 1');
    expect(
      wrapper.find('.reasoning-sidebar [aria-label="Close"]').exists(),
    ).toBe(true);
    expect(hasNonElementRootWarning(warnSpy.mock.calls)).toBe(false);
  });

  it('auto-scrolls the reasoning activity panel to the latest activity', async () => {
    const wrapper = mountWithVuetify(ReasoningSidebar, {
      props: { modelValue: true, parts: [], reasoning: 'step 1' },
    });
    await flushPromises();

    const body = wrapper.get('.reasoning-sidebar-body').element as HTMLElement;
    Object.defineProperty(body, 'scrollHeight', {
      configurable: true,
      value: 640,
    });
    body.scrollTop = 0;

    await wrapper.setProps({ reasoning: 'step 2' });
    await nextTick();
    await nextTick();

    expect(body.scrollTop).toBe(640);
  });

  it('renders RefsSidebar inside a parent Transition without root warnings', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const Host = defineComponent({
      components: { RefsSidebar },
      data: () => ({
        open: true,
        refs: [
          {
            title: 'AstrBot Docs',
            url: 'https://example.com/docs',
          },
        ],
      }),
      template:
        '<Transition name="host-fade"><RefsSidebar v-if="open" v-model="open" :refs="refs" /></Transition>',
    });

    const wrapper = mountWithVuetify(Host);
    await flushPromises();

    expect(wrapper.text()).toContain('AstrBot Docs');
    expect(hasNonElementRootWarning(warnSpy.mock.calls)).toBe(false);
  });

  it('renders ThreadPanel inside a parent Transition without root warnings', async () => {
    testState.getThreadMock.mockResolvedValue({
      data: {
        data: {
          history: [],
        },
      },
    });
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const Host = defineComponent({
      components: { ThreadPanel },
      data: () => ({
        open: true,
        thread: {
          thread_id: 'thread-1',
          selected_text: 'Selected thread excerpt',
        },
      }),
      template:
        '<Transition name="host-fade"><ThreadPanel v-if="open" v-model="open" :thread="thread" :is-dark="false" /></Transition>',
    });

    const wrapper = mountWithVuetify(Host);
    await flushPromises();
    await nextTick();

    expect(testState.getThreadMock).toHaveBeenCalledWith('thread-1');
    expect(wrapper.text()).toContain('Selected thread excerpt');
    expect(wrapper.find('.chat-message-list-stub').exists()).toBe(true);
    expect(hasNonElementRootWarning(warnSpy.mock.calls)).toBe(false);
  });

  it('restores a missing final SSE suffix in thread responses', async () => {
    testState.getThreadMock.mockResolvedValue({
      data: {
        data: {
          history: [],
        },
      },
    });
    const streamData = [
      {
        ct: 'chat',
        type: 'plain',
        data: 'partial',
        streaming: true,
      },
      {
        ct: 'chat',
        type: 'complete',
        data: 'partial response',
      },
    ]
      .map((payload) => `data: ${JSON.stringify(payload)}\n\n`)
      .join('');
    testState.fetchWithAuthMock.mockResolvedValue({
      ok: true,
      body: new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode(streamData));
          controller.close();
        },
      }),
    });

    const wrapper = mountWithVuetify(ThreadPanel, {
      props: {
        modelValue: true,
        thread: {
          thread_id: 'thread-1',
          selected_text: 'Selected thread excerpt',
        },
        isDark: false,
        getProviderSelection: () => ({
          providerId: 'provider-1',
          modelName: 'gpt-4.1-mini',
        }),
      },
    });
    await flushPromises();
    await wrapper.find('.thread-input').setValue('Question');
    await wrapper.find('.thread-composer').trigger('submit');
    await flushPromises();

    expect(testState.fetchWithAuthMock).toHaveBeenCalledWith(
      '/threads/thread-1/messages',
      expect.objectContaining({ method: 'POST' }),
    );
    const body = JSON.parse(
      testState.fetchWithAuthMock.mock.calls[0][1].body,
    ) as {
      selected_provider?: string;
      selected_model?: string;
    };
    expect(body.selected_provider).toBe('provider-1');
    expect(body.selected_model).toBe('gpt-4.1-mini');
    expect(wrapper.find('.chat-message-list-stub').text()).toContain(
      'partial response',
    );
  });
});
