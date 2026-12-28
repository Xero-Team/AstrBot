import { flushPromises } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import BtwRunsPage from '@/views/BtwRunsPage.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const state = vi.hoisted(() => ({
  listMock: vi.fn(),
}));

vi.mock('@/api/v1', () => ({
  btwApi: {
    listWorkSessions: state.listMock,
  },
}));

const SESSION = {
  id: 'session-1',
  config_id: 'default',
  origin: 'webchat:FriendMessage:user',
  request: 'fix the parser',
  task_type: 'work',
  status: 'running',
  created_at: '2026-10-17T00:00:00+00:00',
  updated_at: '2026-10-17T00:00:02+00:00',
  error: null,
  artifacts: ['task-1/report.md'],
  delegations: [
    {
      run_id: 'task-1',
      agent_id: 'codex',
      agent_name: 'Codex',
      agent_type: 'codex',
      workspace: 'task-1',
      status: 'running',
      started_at: '2026-10-17T00:00:01+00:00',
      updated_at: '2026-10-17T00:00:02+00:00',
      finished_at: null,
      latest_action: 'shell: pytest -q',
      event_count: 2,
      tool_call_count: 1,
      exit_code: null,
      detail: '',
      usage: { input_tokens: 10 },
      artifacts: [],
      recent_events: [
        {
          type: 'tool_call',
          timestamp: '2026-10-17T00:00:02+00:00',
          summary: 'shell: pytest -q',
          tool: 'shell',
          status: 'running',
        },
      ],
    },
  ],
};

function mountPage() {
  return mountWithVuetify(BtwRunsPage);
}

const summary = {
  ...SESSION,
  delegations: SESSION.delegations.map((run) => ({
    ...run,
    recent_events: [],
  })),
};

function response(...sessions: (typeof SESSION)[]) {
  return { data: { data: { sessions } } };
}

describe('BtwRunsPage', () => {
  beforeEach(() => {
    state.listMock.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('renders the empty state when no work session has run', async () => {
    state.listMock.mockResolvedValue({ data: { data: { sessions: [] } } });
    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.find('.btw-runs-page__empty').exists()).toBe(true);
    expect(wrapper.text()).toContain('No BTW work session has run yet.');
    wrapper.unmount();
  });

  it('renders delegation progress and its normalized timeline', async () => {
    state.listMock
      .mockResolvedValueOnce(response(summary))
      .mockResolvedValueOnce(response(SESSION));
    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.text()).toContain('fix the parser');
    expect(wrapper.text()).toContain('Codex');
    expect(wrapper.text()).toContain('shell: pytest -q');
    expect(wrapper.text()).toContain('2');
    expect(state.listMock).toHaveBeenCalledTimes(1);
    expect(state.listMock).toHaveBeenCalledWith(
      { summary: true },
      expect.objectContaining({
        timeout: 12000,
        signal: expect.any(AbortSignal),
      }),
    );

    await wrapper.find('.btw-runs-page__timeline-toggle').trigger('click');
    await flushPromises();
    expect(state.listMock).toHaveBeenLastCalledWith(
      { config_id: 'default', session_id: 'session-1' },
      expect.anything(),
    );
    expect(wrapper.text()).toContain('tool_call');
    expect(wrapper.text()).toContain('shell: pytest -q');
    wrapper.unmount();
  });

  it('shares a detail request between delegations and refreshes only changed open sessions', async () => {
    vi.useFakeTimers();
    const other = { ...SESSION.delegations[0], run_id: 'task-2' };
    const detail = { ...SESSION, delegations: [...SESSION.delegations, other] };
    const compact = {
      ...summary,
      delegations: [...summary.delegations, { ...other, recent_events: [] }],
    };
    const refreshedEvent = {
      type: 'tool_call',
      timestamp: '2026-10-17T00:00:04+00:00',
      summary: 'shell: pytest --lf',
      tool: 'shell',
      status: 'running',
    };
    const updated_at = '2026-10-17T00:00:05+00:00';
    const refreshed = {
      ...detail,
      updated_at,
      delegations: detail.delegations.map((run) => ({
        ...run,
        recent_events: [refreshedEvent],
      })),
    };
    state.listMock
      .mockResolvedValueOnce(response(compact))
      .mockResolvedValueOnce(response(detail))
      .mockResolvedValueOnce(response(compact))
      .mockResolvedValueOnce(response({ ...compact, updated_at }))
      .mockResolvedValueOnce(response(refreshed))
      .mockResolvedValueOnce(response());
    const wrapper = mountPage();
    await flushPromises();
    for (const button of wrapper.findAll('.btw-runs-page__timeline-toggle')) {
      await button.trigger('click');
      await flushPromises();
    }
    expect(state.listMock).toHaveBeenCalledTimes(2);
    expect(wrapper.findAll('.btw-runs-page__timeline li')).toHaveLength(2);
    expect(wrapper.find('.btw-runs-page__timeline').text()).toContain(
      'shell: pytest -q',
    );
    await vi.advanceTimersByTimeAsync(3000);
    expect(state.listMock).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(3000);
    expect(state.listMock).toHaveBeenCalledTimes(5);
    await flushPromises();
    expect(wrapper.find('.btw-runs-page__timeline').text()).toContain(
      'shell: pytest --lf',
    );
    expect(wrapper.find('.btw-runs-page__timeline').text()).not.toContain(
      'shell: pytest -q',
    );
    await vi.advanceTimersByTimeAsync(3000);
    expect(state.listMock).toHaveBeenCalledTimes(6);
    expect(wrapper.find('.btw-runs-page__empty').exists()).toBe(true);
    wrapper.unmount();
  });

  it('refreshes an open timeline when delegation progress changes at the same timestamp', async () => {
    vi.useFakeTimers();
    const refreshedEvent = {
      type: 'tool_call',
      timestamp: '2026-10-17T00:00:02+00:00',
      summary: 'shell: pytest --lf',
      tool: 'shell',
      status: 'running',
    };
    const progressed = {
      ...summary,
      status: 'completed',
      delegations: [
        {
          ...summary.delegations[0],
          status: 'completed',
          latest_action: 'shell: pytest --lf',
          event_count: 3,
        },
      ],
    };
    const refreshed = {
      ...SESSION,
      status: 'completed',
      delegations: [
        {
          ...SESSION.delegations[0],
          status: 'completed',
          latest_action: 'shell: pytest --lf',
          event_count: 3,
          recent_events: [refreshedEvent],
        },
      ],
    };
    state.listMock
      .mockResolvedValueOnce(response(summary))
      .mockResolvedValueOnce(response(SESSION))
      .mockResolvedValueOnce(response(progressed))
      .mockResolvedValueOnce(response(refreshed));
    const wrapper = mountPage();
    await flushPromises();
    await wrapper.find('.btw-runs-page__timeline-toggle').trigger('click');
    await flushPromises();
    expect(state.listMock).toHaveBeenCalledTimes(2);
    expect(wrapper.find('.btw-runs-page__timeline').text()).toContain(
      'shell: pytest -q',
    );
    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();
    expect(state.listMock).toHaveBeenCalledTimes(4);
    expect(wrapper.find('.btw-runs-page__timeline').text()).toContain(
      'shell: pytest --lf',
    );
    expect(wrapper.find('.btw-runs-page__timeline').text()).not.toContain(
      'shell: pytest -q',
    );
    wrapper.unmount();
  });

  it('aborts collapsed timelines and allows retry when detail disappears or fails', async () => {
    const pending = Promise.withResolvers<unknown>();
    state.listMock
      .mockResolvedValueOnce(response(summary))
      .mockReturnValueOnce(pending.promise)
      .mockResolvedValueOnce(response())
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(response(SESSION));
    const wrapper = mountPage();
    await flushPromises();
    const button = wrapper.get('.btw-runs-page__timeline-toggle');
    await button.trigger('click');
    await button.trigger('click');
    expect(state.listMock.mock.calls[1][1].signal.aborted).toBe(true);
    await button.trigger('click');
    pending.resolve(response(SESSION));
    await flushPromises();
    for (let i = 0; i < 2; i += 1) {
      expect(wrapper.text()).toContain('Could not load the event timeline.');
      expect(wrapper.text()).not.toContain('tool_call');
      await wrapper.get('.btw-runs-page__retry-timeline').trigger('click');
      await flushPromises();
    }
    expect(wrapper.text()).toContain('tool_call');
    wrapper.unmount();
  });

  it('filters profiles and ignores a response after the filter was cleared', async () => {
    const pending = Promise.withResolvers<unknown>();
    const other = { ...summary, config_id: 'other', request: 'other task' };
    state.listMock
      .mockResolvedValueOnce(response(summary, other))
      .mockReturnValueOnce(pending.promise)
      .mockResolvedValueOnce(response(summary, other));
    const wrapper = mountPage();
    await flushPromises();
    const filter = wrapper.getComponent('.btw-runs-page__profile');
    filter.vm.$emit('update:modelValue', 'other');
    await flushPromises();
    expect(state.listMock).toHaveBeenLastCalledWith(
      { summary: true, config_id: 'other' },
      expect.anything(),
    );
    filter.vm.$emit('update:modelValue', null);
    await flushPromises();
    expect(state.listMock.mock.calls[1][1].signal.aborted).toBe(true);
    pending.resolve(response(other));
    await flushPromises();
    expect(wrapper.findAll('.btw-runs-page__session')).toHaveLength(2);
    expect(state.listMock.mock.calls[2][0].config_id).toBeUndefined();
    wrapper.unmount();
  });

  it.each(['idle', 'failed', 'completed'])(
    'backs off %s requests and resumes on manual refresh',
    async (stateName) => {
      vi.useFakeTimers();
      if (stateName === 'failed')
        state.listMock.mockRejectedValue(new Error('offline'));
      else if (stateName === 'idle')
        state.listMock.mockResolvedValue(response());
      else
        state.listMock.mockResolvedValue(
          response({ ...summary, status: 'completed' }),
        );
      const wrapper = mountPage();
      await flushPromises();
      // First minute: 0, 3, 9, 21 and 45 seconds. Next interval is capped at 30.
      await vi.advanceTimersByTimeAsync(74_999);
      expect(state.listMock).toHaveBeenCalledTimes(5);
      await vi.advanceTimersByTimeAsync(1);
      expect(state.listMock).toHaveBeenCalledTimes(6);
      state.listMock.mockResolvedValue(response(summary));
      await wrapper.get('.btw-runs-page__refresh').trigger('click');
      await flushPromises();
      expect(state.listMock).toHaveBeenCalledTimes(7);
      await vi.advanceTimersByTimeAsync(6000);
      expect(state.listMock).toHaveBeenCalledTimes(9);
      wrapper.unmount();
    },
  );

  it('pauses when hidden and aborts pending requests on hide and unmount', async () => {
    vi.useFakeTimers();
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    state.listMock.mockImplementation(() => new Promise(() => {}));
    const wrapper = mountPage();
    await flushPromises();
    await vi.advanceTimersByTimeAsync(6000);
    expect(state.listMock).toHaveBeenCalledTimes(1);
    hidden.mockReturnValue(true);
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(60_000);
    expect(state.listMock).toHaveBeenCalledTimes(1);
    expect(state.listMock.mock.calls[0][1].signal.aborted).toBe(true);
    hidden.mockReturnValue(false);
    document.dispatchEvent(new Event('visibilitychange'));
    expect(state.listMock).toHaveBeenCalledTimes(2);
    wrapper.unmount();
    expect(state.listMock.mock.calls[1][1].signal.aborted).toBe(true);
    document.dispatchEvent(new Event('visibilitychange'));
    expect(state.listMock).toHaveBeenCalledTimes(2);
  });

  it('discovers a task started after the initial empty load', async () => {
    vi.useFakeTimers();
    state.listMock
      .mockResolvedValueOnce({ data: { data: { sessions: [] } } })
      .mockResolvedValueOnce({ data: { data: { sessions: [SESSION] } } });
    const wrapper = mountPage();
    await flushPromises();

    expect(state.listMock).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(3000);
    await flushPromises();

    expect(state.listMock).toHaveBeenCalledTimes(2);
    expect(wrapper.text()).toContain('fix the parser');
    wrapper.unmount();
  });

  it('reports a load failure without dropping the page', async () => {
    state.listMock.mockRejectedValue(new Error('offline'));
    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.text()).toContain('Could not load BTW delegated runs.');
    wrapper.unmount();
  });
});
