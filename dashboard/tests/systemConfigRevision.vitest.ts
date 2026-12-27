import { flushPromises } from '@vue/test-utils';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import Settings from '@/views/Settings.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const api = vi.hoisted(() => ({ get: vi.fn(), update: vi.fn() }));
vi.mock('@/api/v1', () => ({
  systemConfigApi: api,
  apiKeyApi: {
    list: vi.fn().mockResolvedValue({ data: { status: 'ok', data: [] } }),
  },
}));

function snapshot(revision: string) {
  const system = { items: { timezone: { type: 'string' } } };
  const metadata = { system_group: { metadata: { system } } };
  const config = { timezone: 'UTC', btw: { enabled: true } };
  return { data: { status: 'ok', data: { config, metadata, revision } } };
}

async function mountSettings() {
  const wrapper = mountWithVuetify(Settings, {
    global: {
      provide: { $confirm: vi.fn().mockResolvedValue(true) },
      stubs: {
        AstrBotConfigV4: {
          props: ['iterable'],
          template: '<input class="timezone" v-model="iterable.timezone" />',
        },
        DashboardAppearanceSettings: true,
        BackupDialog: true,
        DashboardTwoFactorDialog: true,
        SidebarCustomizer: true,
        WaitingForRestart: true,
        ProxySelector: true,
        PypiMirrorSelector: true,
        StorageCleanupPanel: true,
        LogExportButton: true,
      },
    },
  });
  await flushPromises();
  return wrapper;
}

beforeEach(() => {
  vi.useFakeTimers();
  api.get
    .mockReset()
    .mockResolvedValueOnce(snapshot('initial'))
    .mockResolvedValue(snapshot('clock-only'));
  api.update
    .mockReset()
    .mockResolvedValue({ data: { status: 'ok', data: { revision: 'saved' } } });
});

afterEach(() => {
  vi.useRealTimers();
});

it('keeps newer edits and ignores the clock-only read between autosaves', async () => {
  const pending = Promise.withResolvers<unknown>();
  api.update.mockReturnValueOnce(pending.promise);
  const wrapper = await mountSettings();
  const input = wrapper.get('.timezone');
  await input.setValue('Asia/Shanghai');
  await vi.advanceTimersByTimeAsync(700);
  expect(api.update).toHaveBeenCalledWith(
    expect.objectContaining({ timezone: 'Asia/Shanghai' }),
    expect.objectContaining({ headers: { 'X-Config-Revision': 'initial' } }),
  );
  await input.setValue('Asia/Tokyo');
  pending.resolve({ data: { status: 'ok', data: { revision: 'next' } } });
  await flushPromises();
  await vi.advanceTimersByTimeAsync(700);
  expect(api.get).toHaveBeenCalledTimes(3);
  expect(api.update).toHaveBeenLastCalledWith(
    expect.objectContaining({ timezone: 'Asia/Tokyo' }),
    expect.objectContaining({ headers: { 'X-Config-Revision': 'next' } }),
  );
  wrapper.unmount();
});

it('retains the revision through 2FA and pauses conflicting autosaves until confirmed reload', async () => {
  api.update
    .mockResolvedValueOnce({
      status: 401,
      data: { status: 'error', data: { totp_required: true } },
    })
    .mockResolvedValueOnce({
      status: 409,
      data: { status: 'error', data: { revision_conflict: true } },
    });
  const wrapper = await mountSettings();
  await wrapper.get('.timezone').setValue('Asia/Shanghai');
  await vi.advanceTimersByTimeAsync(700);
  wrapper
    .getComponent({ name: 'DashboardTwoFactorDialog' })
    .vm.$emit('confirm', '123456');
  await flushPromises();
  expect(api.update).toHaveBeenLastCalledWith(
    expect.anything(),
    expect.objectContaining({
      headers: { 'X-Config-Revision': 'initial', 'X-2FA-Code': '123456' },
    }),
  );
  expect(wrapper.text()).toContain('This profile changed elsewhere');
  expect((wrapper.get('.timezone').element as HTMLInputElement).value).toBe(
    'Asia/Shanghai',
  );
  await wrapper.get('.timezone').setValue('Asia/Tokyo');
  await vi.advanceTimersByTimeAsync(3000);
  expect(api.update).toHaveBeenCalledTimes(2);
  api.get.mockResolvedValueOnce(snapshot('fresh'));
  await wrapper.get('.settings-main .v-alert button').trigger('click');
  await flushPromises();
  expect(wrapper.text()).not.toContain('This profile changed elsewhere');
  await wrapper.get('.timezone').setValue('Asia/Tokyo');
  await vi.advanceTimersByTimeAsync(700);
  expect(api.update).toHaveBeenLastCalledWith(
    expect.anything(),
    expect.objectContaining({ headers: { 'X-Config-Revision': 'fresh' } }),
  );
  wrapper.unmount();
});
