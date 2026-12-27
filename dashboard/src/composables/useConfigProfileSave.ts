import { computed, ref } from 'vue';
import { configProfileApi, type OpenConfig } from '@/api/v1';
import { useModuleI18n } from '@/i18n/composables';
import {
  runConfigMutationWithStepUp,
  profileUpdateHeaders,
  type RequestDashboardStepUp,
} from '@/utils/stepUp';

interface ConfigSaveMessages {
  success: string;
  error: string;
  twoFactorRejected: string;
}

interface UseConfigProfileSaveOptions {
  tm: (key: string, params?: Record<string, string | number>) => string;
  requestStepUp: RequestDashboardStepUp;
  getCurrentScope: () => string;
  validate?: (config: OpenConfig) => string[];
  messages: ConfigSaveMessages;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/** Small settings dialogs read a fresh snapshot before applying a single edit. */
export function useDefaultProfileUpdate<T extends OpenConfig>(
  requestStepUp: RequestDashboardStepUp,
) {
  const { tm } = useModuleI18n('features/config');

  async function read() {
    const response = await configProfileApi.get<T>('default');
    const profile = response.data?.data;
    if (
      response.data?.status !== 'ok' ||
      !profile?.revision ||
      !profile.config
    ) {
      throw new Error(tm('messages.loadError'));
    }
    return profile;
  }

  async function update(config: T, revision: string) {
    const response = await runConfigMutationWithStepUp(
      (stepUp) =>
        configProfileApi.update('default', config, {
          headers: profileUpdateHeaders(revision, stepUp),
          validateStatus: (status) =>
            (status >= 200 && status < 300) || status === 409,
        }),
      'default',
      requestStepUp,
    );
    if (
      response?.status === 409 &&
      response.data.data?.revision_conflict === true
    ) {
      throw new Error(tm('profileConflict.retry'));
    }
    return response;
  }

  return { read, update };
}

export function useConfigProfileSave(options: UseConfigProfileSaveOptions) {
  const configData = ref<OpenConfig>({});
  const metadata = ref<OpenConfig>({});
  const loadedScope = ref<string>();
  const loaded = computed(
    () => loadedScope.value === options.getCurrentScope(),
  );
  const loadFailed = ref(false);
  const revisionConflict = ref(false);
  let revision = '';
  let loadSequence = 0;
  const savedSnapshot = ref('');
  const saving = ref(false);
  const twoFactorOpen = ref(false);
  const twoFactorError = ref('');
  const snackbar = ref(false);
  const snackMessage = ref('');
  const snackColor = ref<'success' | 'error'>('success');

  function showSnack(message: string, color: 'success' | 'error') {
    snackMessage.value = message;
    snackColor.value = color;
    snackbar.value = true;
  }

  function snapshot(value: OpenConfig) {
    return JSON.stringify(value ?? {});
  }

  async function loadProfile() {
    const target = options.getCurrentScope();
    const sequence = ++loadSequence;
    loadedScope.value = undefined;
    loadFailed.value = false;
    revisionConflict.value = false;
    twoFactorOpen.value = false;
    try {
      const response = await configProfileApi.get(target);
      // A second request can even select the original profile again.
      if (sequence !== loadSequence || target !== options.getCurrentScope())
        return;
      const payload = asRecord(response.data?.data);
      const config = asRecord(payload?.config);
      const version = payload?.revision;
      if (
        response.data?.status !== 'ok' ||
        !config ||
        typeof version !== 'string' ||
        !version
      ) {
        loadFailed.value = true;
        return;
      }
      configData.value = config;
      metadata.value = asRecord(payload?.metadata) ?? {};
      revision = version;
      savedSnapshot.value = snapshot(config);
      loadedScope.value = target;
    } catch {
      if (sequence === loadSequence) loadFailed.value = true;
    }
  }

  const hasUnsavedChanges = computed(
    () => loaded.value && snapshot(configData.value) !== savedSnapshot.value,
  );
  const validationErrors = computed(
    () => options.validate?.(configData.value) ?? [],
  );
  const canSave = computed(
    () =>
      hasUnsavedChanges.value &&
      !saving.value &&
      !revisionConflict.value &&
      !validationErrors.value.length,
  );

  async function saveProfile(
    target: string,
    twoFactorCode = '',
  ): Promise<boolean> {
    if (!canSave.value || target !== loadedScope.value) return false;
    const sequence = loadSequence;
    saving.value = true;
    const submittedSnapshot = snapshot(configData.value);
    const submittedConfig = JSON.parse(submittedSnapshot) as OpenConfig;
    const submittedRevision = revision;

    try {
      const response = await runConfigMutationWithStepUp(
        (stepUp) => {
          const headers: Record<string, string> = profileUpdateHeaders(
            submittedRevision,
            stepUp,
          );
          if (twoFactorCode) headers['X-2FA-Code'] = twoFactorCode;
          const requestConfig = {
            headers,
            validateStatus: (status: number) =>
              (status >= 200 && status < 300) ||
              status === 401 ||
              status === 409,
          };
          return configProfileApi.update(
            target,
            submittedConfig,
            requestConfig,
          );
        },
        target,
        options.requestStepUp,
      );
      if (!response || sequence !== loadSequence) return false;

      const payload = asRecord(response.data?.data);
      if (response.status === 409 && payload?.revision_conflict === true) {
        twoFactorOpen.value = false;
        revisionConflict.value = true;
        return false;
      }
      if (response.status === 401 && payload?.totp_required === true) {
        twoFactorError.value = twoFactorCode
          ? options.tm(options.messages.twoFactorRejected)
          : '';
        twoFactorOpen.value = true;
        return false;
      }

      if (
        response.data?.status === 'ok' &&
        typeof payload?.revision === 'string' &&
        payload.revision
      ) {
        twoFactorOpen.value = false;
        twoFactorError.value = '';
        revision = payload.revision;
        savedSnapshot.value = submittedSnapshot;
        showSnack(
          response.data?.message || options.tm(options.messages.success),
          'success',
        );
        return true;
      }
      showSnack(
        response.data?.message || options.tm(options.messages.error),
        'error',
      );
      return false;
    } catch {
      if (sequence === loadSequence)
        showSnack(options.tm(options.messages.error), 'error');
      return false;
    } finally {
      saving.value = false;
    }
  }

  function confirmTwoFactor(code: string) {
    twoFactorError.value = '';
    void saveProfile(options.getCurrentScope(), code);
  }

  return {
    configData,
    metadata,
    loaded,
    loadFailed,
    revisionConflict,
    validationErrors,
    canSave,
    savedSnapshot,
    saving,
    twoFactorOpen,
    twoFactorError,
    snackbar,
    snackMessage,
    snackColor,
    loadProfile,
    hasUnsavedChanges,
    saveProfile,
    confirmTwoFactor,
  };
}
