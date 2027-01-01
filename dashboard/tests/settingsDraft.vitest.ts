import { ref } from 'vue';
import { expect, it } from 'vitest';
import { useSettingsDraft } from '@/composables/useSettingsDraft';

it('edits during a save survive the response and undo restores the submitted value', () => {
  const settings = useSettingsDraft(ref(['callback_api_base']));
  settings.load({ callback_api_base: '' });
  settings.draft.value.callback_api_base = 'http://localhost:6185';
  const submitted = settings.snapshot();
  settings.draft.value.callback_api_base = 'https://example.org';
  settings.markSaved(submitted);
  expect(settings.draft.value.callback_api_base).toBe('https://example.org');
  expect(settings.modifiedKeys.value.size).toBe(1);
  expect(settings.restartRequired.value).toBe(false);
  settings.discard();
  expect(settings.draft.value.callback_api_base).toBe('http://localhost:6185');
  expect(settings.modifiedKeys.value.size).toBe(0);
});

it('rotating recovery codes counts as a change even when the switch stays on', () => {
  const settings = useSettingsDraft(ref(['dashboard.totp.enable']));
  settings.load({
    dashboard: { totp: { enable: true, recovery_code_hash: 'old' } },
  });
  const totp = (
    settings.draft.value.dashboard as {
      totp: { recovery_code_hash: string };
    }
  ).totp;
  totp.recovery_code_hash = 'new';
  expect([...settings.modifiedKeys.value]).toEqual(['dashboard.totp.enable']);
  settings.discard();
  expect(
    (settings.draft.value.dashboard as { totp: { recovery_code_hash: string } })
      .totp.recovery_code_hash,
  ).toBe('old');
});

it('a pending restart survives unrelated saves until the original value is restored', () => {
  const settings = useSettingsDraft(ref(['http_proxy', 'timezone']));
  settings.load({ http_proxy: '', timezone: 'UTC' });
  settings.draft.value.http_proxy = 'http://localhost:7890';
  expect(settings.restartRequired.value).toBe(false);
  settings.markSaved(settings.snapshot(), true);
  settings.draft.value.timezone = 'Asia/Shanghai';
  settings.markSaved(settings.snapshot(), true);
  expect(settings.restartRequired.value).toBe(true);
  settings.draft.value.http_proxy = '';
  settings.markSaved(settings.snapshot());
  expect(settings.restartRequired.value).toBe(false);
});

it('a lost response is confirmed only if every submitted edit reached the server', () => {
  const settings = useSettingsDraft(ref(['callback_api_base', 'timezone']));
  settings.load({ callback_api_base: 'A', timezone: 'UTC' });
  settings.draft.value.callback_api_base = 'B';
  settings.draft.value.timezone = 'Asia/Shanghai';
  const submitted = settings.snapshot();
  settings.draft.value.callback_api_base = 'C';
  expect(
    settings.wasApplied(submitted, { ...submitted, timezone: 'UTC' }),
  ).toBe(false);
  expect(
    settings.wasApplied(submitted, { ...submitted, unrelated: true }),
  ).toBe(true);
  settings.markSaved(submitted);
  expect(settings.draft.value.callback_api_base).toBe('C');
  settings.discard();
  expect(settings.draft.value.callback_api_base).toBe('B');
});

it('detects nested list changes as unsaved edits', () => {
  const settings = useSettingsDraft(ref(['nested.list']));
  settings.load({ nested: { list: [{ id: 'a' }] } });
  settings.draft.value.nested = { list: [{ id: 'b' }] };
  expect([...settings.modifiedKeys.value]).toEqual(['nested.list']);
  settings.discard();
  expect(settings.modifiedKeys.value.size).toBe(0);
});

it('confirms a committed save when the server response redacts stored secrets', () => {
  const redacted = {
    timezone: 'Asia/Shanghai',
    dashboard: {
      totp: {
        enable: true,
        secret: '__ASTRBOT_REDACTED__',
        recovery_code_hash: '__ASTRBOT_REDACTED__',
      },
    },
  };
  const settings = useSettingsDraft(ref(['timezone', 'dashboard.totp.enable']));
  settings.load({
    timezone: 'UTC',
    dashboard: {
      totp: { enable: false, secret: '', recovery_code_hash: '' },
    },
  });
  settings.draft.value.timezone = 'Asia/Shanghai';
  settings.draft.value.dashboard = {
    totp: {
      enable: true,
      secret: 'new-secret',
      recovery_code_hash: 'new-recovery-hash',
    },
  };
  const submitted = settings.snapshot();

  expect(settings.wasApplied(submitted, redacted)).toBe(true);
  expect(
    settings.wasApplied(submitted, { ...redacted, timezone: 'Europe/Berlin' }),
  ).toBe(false);
});

it('still treats a rotated stored secret as a change against the saved config', () => {
  const settings = useSettingsDraft(ref(['dashboard.totp.enable']));
  settings.load({
    dashboard: {
      totp: {
        enable: true,
        secret: '__ASTRBOT_REDACTED__',
        recovery_code_hash: '__ASTRBOT_REDACTED__',
      },
    },
  });
  settings.draft.value.dashboard = {
    totp: {
      enable: true,
      secret: 'rotated-secret',
      recovery_code_hash: '__ASTRBOT_REDACTED__',
    },
  };
  expect([...settings.modifiedKeys.value]).toEqual(['dashboard.totp.enable']);
});
