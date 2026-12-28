import { flushPromises } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import TraceDisplayer from '@/components/shared/TraceDisplayer.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const state = vi.hoisted(() => ({
  history: vi.fn(),
  detail: vi.fn(),
  plugins: vi.fn(),
  sessions: vi.fn(),
  sources: [] as Array<{
    close: ReturnType<typeof vi.fn>;
    onerror: (() => void) | null;
    onopen: (() => void) | null;
    onmessage: ((event: { data: string; lastEventId?: string }) => void) | null;
  }>,
}));

vi.mock('@/api/v1', () => ({
  logApi: {
    liveUrl: () => '/api/v1/logs/live',
  },
  traceApi: {
    history: state.history,
    detail: state.detail,
  },
  pluginApi: {
    getAll: state.plugins,
  },
  sessionApi: {
    activeUmos: state.sessions,
  },
}));

vi.mock('event-source-polyfill', () => ({
  EventSourcePolyfill: class {
    close = vi.fn();
    onerror: (() => void) | null = null;
    onopen: (() => void) | null = null;
    onmessage:
      ((event: { data: string; lastEventId?: string }) => void) | null = null;

    constructor() {
      state.sources.push(this);
    }
  },
}));

describe('TraceDisplayer', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.sources.splice(0);
    state.history.mockResolvedValue({
      data: {
        status: 'ok',
        data: { traces: [], total: 0, page: 1, storage: {} },
      },
    });
    state.plugins.mockResolvedValue({ data: { data: [] } });
    state.sessions.mockResolvedValue({ data: { data: { umo_infos: [] } } });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('cancels a scheduled SSE reconnect when the displayer is unmounted', async () => {
    vi.useFakeTimers();
    const wrapper = mountWithVuetify(TraceDisplayer);
    await flushPromises();

    expect(state.history).toHaveBeenCalled();
    expect(state.sources).toHaveLength(1);

    state.sources[0]!.onerror?.();
    expect(state.sources[0]!.close).toHaveBeenCalledOnce();

    wrapper.unmount();
    await vi.runAllTimersAsync();

    expect(state.sources).toHaveLength(1);
  });

  it('inserts an unknown live trace on the default first page', async () => {
    vi.useFakeTimers();
    const wrapper = mountWithVuetify(TraceDisplayer);
    await flushPromises();

    state.sources[0]!.onmessage?.({
      lastEventId: '1',
      data: JSON.stringify({
        type: 'trace',
        trace: {
          trace_id: 'tr-new',
          name: 'new trace',
          state: 'ok',
          start_time_unix_nano: '1000000000',
          updated_time_unix_nano: '2000000000',
          attributes: { 'astrbot.umo': 'qq:GroupMessage:1' },
        },
        spans: [
          {
            span_id: 'tr-new',
            trace_id: 'tr-new',
            parent_span_id: null,
            name: 'message',
            start_time_unix_nano: '1000000000',
            end_time_unix_nano: '2000000000',
            attributes: {},
          },
        ],
      }),
    });
    await flushPromises();

    const row = wrapper.find('[data-trace-id="tr-new"]');
    expect(row.exists()).toBe(true);
    expect(row.classes()).toContain('trace-list-row--entering');
  });

  it('keeps a full first page at its page size when live traces arrive', async () => {
    state.history.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          traces: Array.from({ length: 50 }, (_, index) => ({
            trace_id: `tr-${index}`,
            name: `trace ${index}`,
            state: 'ok',
            start_time_unix_nano: String((index + 1) * 1_000_000_000),
            updated_time_unix_nano: String((index + 2) * 1_000_000_000),
            attributes: { 'astrbot.umo': 'qq:GroupMessage:1' },
          })),
          total: 50,
          page: 1,
          storage: {},
        },
      },
    });
    const wrapper = mountWithVuetify(TraceDisplayer);
    await flushPromises();
    expect(wrapper.findAll('[data-trace-id]')).toHaveLength(50);

    state.sources[0]!.onmessage?.({
      data: JSON.stringify({
        type: 'trace',
        trace: {
          trace_id: 'tr-new',
          name: 'new trace',
          state: 'ok',
          start_time_unix_nano: '100000000000',
          updated_time_unix_nano: '101000000000',
          attributes: { 'astrbot.umo': 'qq:GroupMessage:1' },
        },
        spans: [],
      }),
    });
    await flushPromises();

    expect(wrapper.findAll('[data-trace-id]')).toHaveLength(50);
    expect(wrapper.find('[data-trace-id="tr-new"]').exists()).toBe(true);
    expect(wrapper.find('[data-trace-id="tr-0"]').exists()).toBe(false);
    const table = wrapper.findComponent({ name: 'VDataTableServer' });
    expect(table.props('itemsLength')).toBe(51);

    // Updates for a trace that was pushed to a later page must not grow the
    // total again after it is re-inserted and trimmed.
    state.sources[0]!.onmessage?.({
      data: JSON.stringify({
        type: 'trace',
        trace: {
          trace_id: 'tr-0',
          name: 'trace 0',
          state: 'running',
          start_time_unix_nano: '1000000000',
          updated_time_unix_nano: '90000000000',
          attributes: { 'astrbot.umo': 'qq:GroupMessage:1' },
        },
        spans: [],
      }),
    });
    await flushPromises();

    expect(wrapper.find('[data-trace-id="tr-0"]').exists()).toBe(false);
    expect(wrapper.findAll('[data-trace-id]')).toHaveLength(50);
    expect(table.props('itemsLength')).toBe(51);
    wrapper.unmount();
  });

  it('refreshes history from the toolbar button', async () => {
    const wrapper = mountWithVuetify(TraceDisplayer);
    await flushPromises();
    const calls = state.history.mock.calls.length;

    await wrapper.find('.refresh-button').trigger('click');
    await flushPromises();

    expect(state.history.mock.calls.length).toBe(calls + 1);
  });

  it('renders table chrome from the trace catalog', async () => {
    state.history.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          traces: [
            {
              trace_id: 'trace-chrome',
              name: 'AstrMessageEvent',
              attributes: {},
              state: 'ended',
              start_time_unix_nano: '1000000000',
              end_time_unix_nano: '2000000000',
              span_count: 1,
            },
          ],
          total: 1,
          page: 1,
          storage: {},
        },
      },
    });
    const wrapper = mountWithVuetify(TraceDisplayer);
    await flushPromises();

    expect(wrapper.text()).toContain('Status');
    expect(wrapper.text()).toContain('Platform');
    expect(wrapper.text()).toContain('Timestamp');
    expect(wrapper.text()).toContain('Message');
    expect(wrapper.text()).toContain('UMO');
    expect(wrapper.text()).toContain('Sender');
    expect(wrapper.text()).toContain('Spans');
  });

  it('shows the empty state and hint when no traces exist', async () => {
    const wrapper = mountWithVuetify(TraceDisplayer);
    await flushPromises();

    const empty = wrapper.find('.trace-list-empty');
    expect(empty.exists()).toBe(true);
    expect(empty.text()).toContain('No trace data yet');
    expect(empty.text()).toContain(
      'Send a message that triggers the bot to see which plugins, models, and tools it uses.',
    );
    expect(wrapper.find('.trace-list-table').exists()).toBe(false);
  });

  it('shows the paused hint when recording is disabled', async () => {
    const wrapper = mountWithVuetify(TraceDisplayer, {
      props: { recordingEnabled: false },
    });
    await flushPromises();

    const empty = wrapper.find('.trace-list-empty');
    expect(empty.text()).toContain(
      'Recording is paused. Select Start, then send a message to the bot.',
    );
  });

  it('shows the no matches state for an empty filtered result', async () => {
    vi.useFakeTimers();
    const wrapper = mountWithVuetify(TraceDisplayer);
    await flushPromises();

    await wrapper.find('.trace-search input').setValue('missing');
    await vi.advanceTimersByTimeAsync(300);
    await flushPromises();

    const empty = wrapper.find('.trace-list-empty');
    expect(empty.text()).toContain('No matching traces');
    expect(empty.text()).toContain(
      'Try a different search or adjust the filters.',
    );
    expect(empty.text()).not.toContain('No trace data yet');
    wrapper.unmount();
  });

  it('renders a legacy persona_id trace field as a Prompt chip', async () => {
    mockAgentPrepareTrace('persona_id', 'legacy-persona');

    const wrapper = await mountTraceDetail();

    expect(wrapper.text()).toContain('legacy-persona');
    expect(promptChipTitles(wrapper)).toContain('Prompt: legacy-persona');
  });

  it('renders a prompt_id trace field recorded by new traces', async () => {
    mockAgentPrepareTrace('prompt_id', 'new-prompt');

    const wrapper = await mountTraceDetail();

    expect(wrapper.text()).toContain('new-prompt');
    expect(wrapper.text()).not.toContain('persona');
    expect(promptChipTitles(wrapper)).toContain('Prompt: new-prompt');
  });
});

function mockAgentPrepareTrace(
  field: 'persona_id' | 'prompt_id',
  value: string,
) {
  state.history.mockResolvedValue({
    data: {
      status: 'ok',
      data: {
        traces: [
          {
            trace_id: 'trace-detail',
            name: 'AstrMessageEvent',
            attributes: {},
            state: 'ended',
            start_time_unix_nano: '1000000000',
            end_time_unix_nano: '2000000000',
            span_count: 2,
          },
        ],
        total: 1,
        page: 1,
        storage: {},
      },
    },
  });
  state.detail.mockResolvedValue({
    data: {
      status: 'ok',
      data: {
        trace: {
          trace_id: 'trace-detail',
          name: 'AstrMessageEvent',
          attributes: {},
          state: 'ended',
          start_time_unix_nano: '1000000000',
          end_time_unix_nano: '2000000000',
          span_count: 2,
        },
        spans: [
          {
            span_id: 'root-span',
            parent_span_id: '',
            name: 'AstrMessageEvent',
            attributes: {},
            start_time_unix_nano: '1000000000',
            end_time_unix_nano: '2000000000',
            events: [],
          },
          {
            span_id: 'agent-span',
            parent_span_id: 'root-span',
            name: 'Agent',
            attributes: { 'astrbot.kind': 'agent' },
            start_time_unix_nano: '1100000000',
            end_time_unix_nano: '1900000000',
            events: [
              {
                event_id: 'prepare-event',
                span_id: 'agent-span',
                name: 'astr_agent_prepare',
                time_unix_nano: '1200000000',
                attributes: { [`astrbot.${field}`]: value },
              },
            ],
          },
        ],
      },
    },
  });
}

async function mountTraceDetail() {
  const wrapper = mountWithVuetify(TraceDisplayer);
  await flushPromises();

  await wrapper.find('.trace-list-row').trigger('click');
  await flushPromises();
  return wrapper;
}

function promptChipTitles(wrapper: ReturnType<typeof mountWithVuetify>) {
  return wrapper
    .findAll('.timeline-metadata-chip')
    .map((chip) => chip.attributes('title'))
    .filter((title): title is string => Boolean(title));
}
