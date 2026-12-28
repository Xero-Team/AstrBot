import { flushPromises } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import OverviewStatus from '@/components/overview/OverviewStatus.vue';
import OverviewSystemStats from '@/components/overview/OverviewSystemStats.vue';
import WelcomePage from '@/views/WelcomePage.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const testState = vi.hoisted(() => ({
  statsGetMock: vi.fn(),
  botStatsMock: vi.fn(),
  providerSchemaMock: vi.fn(),
  configProfileGetMock: vi.fn(),
  configProfileUpdateMock: vi.fn(),
  systemConfigRuntimeMock: vi.fn(),
  routerPushMock: vi.fn(),
  toastSuccessMock: vi.fn(),
  toastErrorMock: vi.fn(),
}));

vi.mock('vue-router', async () => {
  const actual =
    await vi.importActual<typeof import('vue-router')>('vue-router');
  return {
    ...actual,
    useRouter: () => ({
      push: testState.routerPushMock,
      replace: vi.fn(),
    }),
    useRoute: () => ({ query: {} }),
  };
});

vi.mock('@/api/v1', () => ({
  statsApi: { get: testState.statsGetMock },
  botApi: { stats: testState.botStatsMock },
  providerApi: { schema: testState.providerSchemaMock },
  configProfileApi: {
    get: testState.configProfileGetMock,
    update: testState.configProfileUpdateMock,
  },
  systemConfigApi: { runtime: testState.systemConfigRuntimeMock },
}));

vi.mock('@/utils/toast', () => ({
  useToast: () => ({
    success: testState.toastSuccessMock,
    error: testState.toastErrorMock,
  }),
}));

vi.mock('@/components/platform/AddNewPlatform.vue', () => ({
  default: {
    name: 'AddNewPlatform',
    props: ['show', 'metadata', 'configData', 'requestStepUp'],
    template: '<div class="add-platform-stub"></div>',
  },
}));

vi.mock('@/components/chat/ProviderConfigDialog.vue', () => ({
  default: {
    props: ['modelValue'],
    template: '<div class="provider-config-dialog-stub"></div>',
  },
}));

const overviewData = {
  daily_usage: {
    today: { tokens: 125000, messages: 12, active_sessions: 2 },
    yesterday: { tokens: 100000, messages: 15, active_sessions: 2 },
  },
  system: {
    uptime_seconds: 90061,
    cpu_percent: 12.5,
    memory: { used: 2 * 1024 ** 3, total: 8 * 1024 ** 3, percent: 25 },
    disk: {
      used: 10 * 1024 ** 3,
      total: 20 * 1024 ** 3,
      percent: 50,
    },
  },
};

describe('overview page', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    testState.statsGetMock.mockResolvedValue({
      data: { status: 'ok', data: overviewData },
    });
    testState.botStatsMock.mockResolvedValue({
      data: { status: 'ok', data: { platforms: [] } },
    });
    testState.providerSchemaMock.mockResolvedValue({
      data: { status: 'ok', data: { providers: [] } },
    });
    testState.configProfileGetMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          revision: 'r1',
          config: {
            provider_settings: { computer_use_runtime: 'none' },
          },
        },
      },
    });
    testState.systemConfigRuntimeMock.mockResolvedValue({
      data: { data: { config: { platform: [] }, metadata: {} } },
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('loads daily usage and system resources for the overview', async () => {
    const wrapper = mountWithVuetify(WelcomePage);
    await flushPromises();

    expect(testState.statsGetMock).toHaveBeenCalledWith(
      undefined,
      'daily_usage,system',
    );
    expect(wrapper.text()).toContain('125K');
    expect(wrapper.text()).toContain('12');
    expect(wrapper.text()).toContain('12.5%');
    expect(wrapper.text()).toContain('1d 1h');
    expect(wrapper.text()).toContain('2 / 8 GiB (25%)');
    expect(wrapper.text()).toContain('10 / 20 GiB (50%)');

    const messagesCard = wrapper
      .findAll('.metric-card')
      .find((card) => card.find('.metric-label').text() === 'Messages today');
    expect(messagesCard).toBeDefined();
    const messagesComparison = messagesCard!.find('.metric-comparison span');
    expect(messagesComparison.classes()).toContain('text-error');
    expect(messagesComparison.classes()).not.toContain('text-success');

    wrapper.unmount();
  });

  it('uses the revision read immediately before saving the computer access choice', async () => {
    const wrapper = mountWithVuetify(WelcomePage);
    await flushPromises();
    testState.configProfileGetMock.mockResolvedValueOnce({
      data: { status: 'ok', data: { config: {}, revision: 'new' } },
    });
    testState.configProfileUpdateMock.mockResolvedValueOnce({
      status: 409,
      data: { status: 'error', data: { revision_conflict: true } },
    });
    await wrapper.findAll('.onboarding-step')[2].get('button').trigger('click');
    await flushPromises();
    wrapper
      .getComponent({ name: 'VSelect' })
      .vm.$emit('update:modelValue', 'local');
    await flushPromises();
    expect(testState.configProfileUpdateMock).toHaveBeenCalledWith(
      'default',
      { provider_settings: { computer_use_runtime: 'local' } },
      expect.objectContaining({ headers: { 'X-Config-Revision': 'new' } }),
    );
    expect(testState.toastErrorMock).toHaveBeenCalledWith(
      expect.stringContaining('This profile changed elsewhere'),
    );
    wrapper.unmount();
  });

  it('keeps the overview visible and offers retry when usage loading fails', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    testState.statsGetMock.mockRejectedValueOnce(new Error('offline'));

    const wrapper = mountWithVuetify(WelcomePage);
    await flushPromises();

    expect(wrapper.text()).toContain('Unable to load usage');
    expect(wrapper.text()).toContain('—');
    expect(wrapper.find('.system-metric').attributes('title')).toBe(
      'Resource usage is unavailable. Refresh the page to try again.',
    );

    testState.statsGetMock.mockResolvedValueOnce({
      data: { status: 'ok', data: overviewData },
    });
    await wrapper.find('.v-alert button').trigger('click');
    await flushPromises();

    expect(wrapper.text()).not.toContain('Unable to load usage');
    expect(wrapper.text()).toContain('125K');
    expect(errorSpy).toHaveBeenCalledWith(
      'Failed to load overview metrics:',
      expect.any(Error),
    );

    wrapper.unmount();
  });

  it('shows bot health issues in the status dialog', async () => {
    testState.botStatsMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          platforms: [
            {
              id: 'qq-main',
              type: 'aiocqhttp',
              display_name: 'QQ',
              status: 'error',
              error_count: 2,
              last_error: {
                message: 'connect refused',
                timestamp: '2026-11-12T10:00:00Z',
                traceback: 'Traceback line',
              },
            },
          ],
        },
      },
    });

    const wrapper = mountWithVuetify(OverviewStatus);
    await flushPromises();

    expect(wrapper.text()).toContain('1 issues');
    await wrapper.find('.overview-status').trigger('click');
    await flushPromises();

    expect(document.body.textContent).toContain('Bot health');
    expect(document.body.textContent).toContain('connect refused');
    expect(document.body.textContent).toContain('Traceback line');

    wrapper.unmount();
  });

  it('marks bot status unavailable when the status request fails', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    testState.botStatsMock.mockRejectedValueOnce(new Error('offline'));

    const wrapper = mountWithVuetify(OverviewStatus);
    await flushPromises();

    expect(wrapper.text()).toContain('Status unavailable');
    expect(errorSpy).toHaveBeenCalledWith(
      'Failed to load overview bot status:',
      expect.any(Error),
    );

    wrapper.unmount();
  });

  it('renders system metrics and their unavailable placeholder', async () => {
    const wrapper = mountWithVuetify(OverviewSystemStats, {
      props: { system: overviewData.system },
    });

    expect(wrapper.text()).toContain('System status');
    expect(wrapper.text()).toContain('12.5%');
    expect(wrapper.text()).toContain('2 / 8 GiB (25%)');

    await wrapper.setProps({ systemUnavailable: true });
    expect(wrapper.text()).toContain('—');
    expect(wrapper.text()).not.toContain('12.5%');

    await wrapper.setProps({ system: undefined, systemUnavailable: false });
    expect(wrapper.text()).toContain('—');

    wrapper.unmount();
  });
});
