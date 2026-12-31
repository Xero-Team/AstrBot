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
          props: ['iterable', 'modifiedKeys'],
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
  api.get
    .mockReset()
    .mockResolvedValueOnce(snapshot('initial'))
    .mockResolvedValue(snapshot('fresh'));
  api.update.mockReset().mockResolvedValue({
    data: {
      status: 'ok',
      data: { revision: 'saved', restart_required: false },
    },
  });
});

afterEach(() => {
  vi.useRealTimers();
});

it('keeps newer edits during a save and sends the new revision on the next manual save', async () => {
  const pending = Promise.withResolvers<unknown>();
  api.update.mockReturnValueOnce(pending.promise);
  const wrapper = await mountSettings();
  const input = wrapper.get('.timezone');
  await input.setValue('Asia/Shanghai');
  await wrapper
    .get('button[aria-keyshortcuts="Control+S Meta+S"]')
    .trigger('click');
  await flushPromises();
  expect(api.update).toHaveBeenCalledWith(
    expect.objectContaining({ timezone: 'Asia/Shanghai' }),
    expect.objectContaining({ headers: { 'X-Config-Revision': 'initial' } }),
  );
  await input.setValue('Asia/Tokyo');
  pending.resolve({
    data: {
      status: 'ok',
      data: { revision: 'next', restart_required: false },
    },
  });
  await flushPromises();
  expect((wrapper.get('.timezone').element as HTMLInputElement).value).toBe(
    'Asia/Tokyo',
  );
  expect(api.get).toHaveBeenCalledTimes(1);
  expect(api.update).toHaveBeenCalledTimes(1);
  expect(wrapper.find('.settings-bar').exists()).toBe(true);

  await wrapper
    .get('button[aria-keyshortcuts="Control+S Meta+S"]')
    .trigger('click');
  await flushPromises();
  expect(api.update).toHaveBeenLastCalledWith(
    expect.objectContaining({ timezone: 'Asia/Tokyo' }),
    expect.objectContaining({ headers: { 'X-Config-Revision': 'next' } }),
  );
  wrapper.unmount();
});

it('retains the revision through 2FA and pauses conflicting saves until confirmed reload', async () => {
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
  await wrapper
    .get('button[aria-keyshortcuts="Control+S Meta+S"]')
    .trigger('click');
  await flushPromises();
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
  await wrapper.get('.settings-main .v-alert button').trigger('click');
  await flushPromises();
  expect(wrapper.text()).not.toContain('This profile changed elsewhere');
  await wrapper.get('.timezone').setValue('Asia/Tokyo');
  await wrapper
    .get('button[aria-keyshortcuts="Control+S Meta+S"]')
    .trigger('click');
  await flushPromises();
  expect(api.update).toHaveBeenLastCalledWith(
    expect.anything(),
    expect.objectContaining({ headers: { 'X-Config-Revision': 'fresh' } }),
  );
  wrapper.unmount();
});

it('discards local edits and restores the last saved snapshot', async () => {
  const wrapper = await mountSettings();
  await wrapper.get('.timezone').setValue('Asia/Shanghai');
  expect(wrapper.find('.settings-bar').exists()).toBe(true);
  const discard = wrapper
    .findAll('.settings-bar button')
    .find((button) => button.text().includes('Discard'));
  expect(discard).toBeTruthy();
  await discard!.trigger('click');
  await flushPromises();
  expect((wrapper.get('.timezone').element as HTMLInputElement).value).toBe(
    'UTC',
  );
  expect(wrapper.find('.settings-bar').exists()).toBe(false);
  wrapper.unmount();
});
