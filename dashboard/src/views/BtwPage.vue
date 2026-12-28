<!--
  Everything the BTW dual-loop feature configures, in one place.

  These settings used to sit inside the AI section of the config file page,
  where the work loop's own boundary was easy to miss among the model and
  agent-runner options.  The work loop is a separate execution path with its
  own runtime, its own read-only boundary, and its own coding agents, so it
  gets a page of its own under More Features.
-->
<template>
  <div class="dashboard-page btw-page">
    <v-container fluid class="dashboard-shell pa-4 pa-md-6">
      <div class="dashboard-header">
        <div class="dashboard-header-main">
          <h1 class="dashboard-title">
            {{ tm('btwPage.title') }}
            <ConfigDocsLink docs="dev/astrbot-config.html" />
          </h1>
          <p class="dashboard-subtitle">{{ tm('btwPage.subtitle') }}</p>
        </div>
        <div class="dashboard-header-actions">
          <v-btn
            class="btw-page__save"
            variant="tonal"
            color="primary"
            prepend-icon="mdi-content-save"
            :loading="saving"
            :disabled="!canSave"
            @click="save()"
          >
            {{ saving ? tm('btwPage.saving') : tm('btwPage.save') }}
          </v-btn>
        </div>
      </div>

      <v-card
        v-if="loaded || scopeOptions.length > 1"
        class="btw-page__scope"
        rounded="md"
        variant="outlined"
      >
        <v-select
          :model-value="scope"
          class="btw-page__scope-select"
          :items="scopeOptions"
          :label="tm('btwPage.appliesTo')"
          :hint="tm('btwPage.appliesToHint')"
          persistent-hint
          density="compact"
          variant="outlined"
          @update:model-value="onScopeChange"
        />
      </v-card>

      <v-alert
        v-if="loadFailed"
        class="mb-4"
        density="compact"
        variant="tonal"
        type="error"
      >
        {{ tm('btwPage.loadError') }}
        <template #append>
          <v-btn size="small" variant="text" @click="reloadProfile">
            {{ tm('btwPage.retry') }}
          </v-btn>
        </template>
      </v-alert>

      <v-skeleton-loader v-else-if="!loaded" type="article" />

      <template v-else>
        <div
          v-if="hasUnsavedChanges"
          class="unsaved-banner"
          role="status"
          aria-live="polite"
        >
          <v-icon size="18" color="warning">mdi-alert-circle-outline</v-icon>
          <span class="unsaved-banner-text">
            {{ tm('btwPage.unsavedNotice') }}
          </span>
          <v-btn
            variant="text"
            size="small"
            :disabled="saving"
            @click="discardChanges"
          >
            {{ tm('btwPage.discard') }}
          </v-btn>
        </div>

        <ConfigRevisionConflict
          v-if="revisionConflict"
          @reload="reloadProfile"
        />
        <v-alert
          v-for="error in validationErrors"
          :key="error"
          class="btw-page__validation mb-3"
          density="compact"
          variant="tonal"
          type="error"
        >
          {{ error }}
        </v-alert>

        <AstrBotCoreConfigWrapper
          v-if="hasBtwSections"
          :key="configKey"
          :metadata="btwSections"
          :config-data="configData"
        />
        <v-alert v-else density="compact" variant="tonal" type="warning">
          {{ tm('btwPage.metadataMissing') }}
        </v-alert>
      </template>
    </v-container>

    <v-snackbar v-model="snackbar" :color="snackColor" :timeout="3000">
      {{ snackMessage }}
    </v-snackbar>

    <DashboardStepUpDialog
      v-model="stepUpOpen"
      :loading="stepUpLoading"
      :error-message="stepUpError"
      @confirm="submitStepUp"
      @cancel="cancelStepUp"
    />

    <DashboardTwoFactorDialog
      v-model="twoFactorOpen"
      :error-message="twoFactorError"
      :saving="saving"
      @confirm="confirmTwoFactor"
      @cancel="twoFactorOpen = false"
    />

    <UnsavedChangesConfirmDialog ref="unsavedChangesDialog" />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { onBeforeRouteLeave } from 'vue-router';
import { configProfileApi, type OpenConfig } from '@/api/v1';
import ConfigRevisionConflict from '@/components/config/ConfigRevisionConflict.vue';
import AstrBotCoreConfigWrapper from '@/components/config/AstrBotCoreConfigWrapper.vue';
import ConfigDocsLink from '@/components/shared/ConfigDocsLink.vue';
import DashboardStepUpDialog from '@/components/shared/DashboardStepUpDialog.vue';
import DashboardTwoFactorDialog from '@/components/shared/DashboardTwoFactorDialog.vue';
import UnsavedChangesConfirmDialog from '@/components/config/UnsavedChangesConfirmDialog.vue';
import { useConfigProfileSave } from '@/composables/useConfigProfileSave';
import { useDashboardStepUp } from '@/composables/useDashboardStepUp';
import { useModuleI18n } from '@/i18n/composables';
import { askForConfirmation, useConfirmDialog } from '@/utils/confirmDialog';

defineOptions({ name: 'BtwPage' });

/** The id the backend uses for the profile that is the running configuration. */
const SYSTEM_SCOPE = 'default';

interface UnsavedChangesDialogExposed {
  open: (options: {
    title: string;
    message: string;
    confirmHint: string;
    cancelHint: string;
    closeHint: string;
  }) => Promise<boolean | 'close'>;
}

const { tm } = useModuleI18n('features/config');
const { tm: tmMetadata } = useModuleI18n('features/config-metadata');
const confirmDialog = useConfirmDialog();
const unsavedChangesDialog = ref<UnsavedChangesDialogExposed | null>(null);

const {
  dialogOpen: stepUpOpen,
  loading: stepUpLoading,
  errorMessage: stepUpError,
  requestStepUp,
  submitStepUp,
  cancelStepUp,
} = useDashboardStepUp();

const scope = ref<string>(SYSTEM_SCOPE);
const scopeOptions = ref<{ title: string; value: string }[]>([
  { title: tm('configSelection.defaultConfig'), value: SYSTEM_SCOPE },
]);

/** Remounts the editor after a reload so it re-reads the new value. */
const configKey = ref(0);

const {
  configData,
  metadata,
  loaded,
  canSave,
  revisionConflict,
  validationErrors,
  loadFailed,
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
} = useConfigProfileSave({
  tm,
  requestStepUp,
  validate: validateBtw,
  getCurrentScope: () => scope.value,
  messages: {
    success: 'btwPage.saveSuccess',
    error: 'btwPage.saveError',
    twoFactorRejected: 'btwPage.twoFactorRejected',
  },
});

const btwMetadata = computed(
  () => asRecord(asRecord(metadata.value?.ai_group)?.metadata)?.btw,
);

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function savedBtw(): Record<string, unknown> | null {
  try {
    const saved = asRecord(JSON.parse(savedSnapshot.value || '{}'));
    return asRecord(saved?.btw);
  } catch {
    return null;
  }
}

function validateBtw(config: OpenConfig): string[] {
  const btw = asRecord(config.btw);
  const baselineBtw = savedBtw();
  const threshold = asRecord(btw?.classifier)?.confidence_threshold;
  const concurrent = asRecord(btw?.work_loop)?.max_concurrent;
  const retention = asRecord(btw?.work_session)?.max_age_seconds;
  const validCount = (value: unknown) =>
    typeof value === 'number' &&
    Number.isInteger(value) &&
    value > 0 &&
    value <= 2147483647;
  const unchanged = (value: unknown, section: string, key: string) => {
    const baselineSection = asRecord(baselineBtw?.[section]);
    if (!baselineSection || !(key in baselineSection)) return false;
    const baseline = baselineSection[key];
    return typeof value === typeof baseline && value === baseline;
  };
  const errors: string[] = [];
  if (
    threshold !== undefined &&
    !unchanged(threshold, 'classifier', 'confidence_threshold') &&
    !(typeof threshold === 'number' && threshold >= 0 && threshold <= 1)
  ) {
    errors.push(tm('btwPage.invalidThreshold'));
  }
  if (
    concurrent !== undefined &&
    !unchanged(concurrent, 'work_loop', 'max_concurrent') &&
    !validCount(concurrent)
  ) {
    errors.push(tm('btwPage.invalidConcurrency'));
  }
  if (
    retention !== undefined &&
    !unchanged(retention, 'work_session', 'max_age_seconds') &&
    !validCount(retention)
  ) {
    errors.push(tm('btwPage.invalidRetention'));
  }
  return errors;
}

/** Remount the editor after a load so it re-reads the loaded profile. */
async function reloadProfile() {
  if (await loadProfile()) configKey.value += 1;
}

interface BtwCategory {
  key: string;
  icon: string;
  labelKey: string;
  hintKey: string;
  matches: (selector: string) => boolean;
}

/**
 * The page reads one flat `btw` group; these categories fold it into the same
 * section/card layout the config page uses. Item selectors stay authoritative,
 * so a new `btw.*` key still renders under the fallback category.
 */
const BTW_CATEGORIES: BtwCategory[] = [
  {
    key: 'general',
    icon: 'mdi-tune-variant',
    labelKey: 'btw_page.general',
    hintKey: 'btw_page.generalHint',
    matches: (selector) => selector === 'btw.enabled',
  },
  {
    key: 'conversation_loop',
    icon: 'mdi-message-text-outline',
    labelKey: 'btw_page.conversationLoop',
    hintKey: 'btw_page.conversationLoopHint',
    matches: (selector) => selector.startsWith('btw.conversation_loop.'),
  },
  {
    key: 'work_loop',
    icon: 'mdi-briefcase-outline',
    labelKey: 'btw_page.workLoop',
    hintKey: 'btw_page.workLoopHint',
    matches: (selector) =>
      selector.startsWith('btw.work_loop.') ||
      selector.startsWith('btw.work_session.'),
  },
  {
    key: 'classifier',
    icon: 'mdi-call-split',
    labelKey: 'btw_page.classifier',
    hintKey: 'btw_page.classifierHint',
    matches: (selector) => selector.startsWith('btw.classifier.'),
  },
  {
    key: 'routes',
    icon: 'mdi-source-branch',
    labelKey: 'btw_page.routes',
    hintKey: 'btw_page.routesHint',
    matches: (selector) => selector.endsWith('_routes'),
  },
  {
    key: 'other',
    icon: 'mdi-dots-horizontal',
    labelKey: 'btw_page.other',
    hintKey: 'btw_page.otherHint',
    matches: () => true,
  },
];

const btwSections = computed<Record<string, Record<string, unknown>>>(() => {
  const items = asRecord(asRecord(btwMetadata.value)?.items);
  if (!items) return {};

  const buckets = new Map<string, Record<string, unknown>>(
    BTW_CATEGORIES.map((category) => [category.key, {}]),
  );
  for (const [selector, itemMeta] of Object.entries(items)) {
    const category = BTW_CATEGORIES.find((entry) => entry.matches(selector));
    buckets.get(category?.key ?? 'other')![selector] = itemMeta;
  }

  const sections: Record<string, Record<string, unknown>> = {};
  for (const category of BTW_CATEGORIES) {
    const categoryItems = buckets.get(category.key)!;
    if (Object.keys(categoryItems).length === 0) continue;
    sections[category.key] = {
      label: tmMetadata(category.labelKey),
      icon: category.icon,
      metadata: {
        [category.key]: {
          type: 'object',
          description: category.hintKey,
          items: categoryItems,
        },
      },
    };
  }
  return sections;
});

const hasBtwSections = computed(
  () => Object.keys(btwSections.value).length > 0,
);

async function loadProfiles() {
  try {
    const response = await configProfileApi.list();
    const payload = asRecord(response.data?.data);
    const items = Array.isArray(payload?.info_list) ? payload.info_list : [];
    const named = items
      .map((item) => asRecord(item))
      .filter((item): item is Record<string, unknown> => item !== null)
      .map((item) => ({
        id: String(item.id ?? ''),
        name: String(item.name ?? item.id ?? ''),
      }))
      .filter((item) => item.id && item.id !== SYSTEM_SCOPE);
    scopeOptions.value = [
      { title: tm('configSelection.defaultConfig'), value: SYSTEM_SCOPE },
      ...named.map((item) => ({ title: item.name, value: item.id })),
    ];
  } catch {
    // The list is a convenience: the default profile is always editable.
  }
}

async function loadAll() {
  await loadProfiles();
  await reloadProfile();
}

/** Restore the last saved profile, dropping edits made since. */
function discardChanges() {
  if (!hasUnsavedChanges.value) return;
  configData.value = JSON.parse(savedSnapshot.value) as OpenConfig;
  configKey.value += 1;
}

async function save(twoFactorCode = '') {
  if (saving.value) return;
  await saveProfile(scope.value, twoFactorCode);
}

function createUnsavedChangesDialogOptions(message: string) {
  return {
    title: tm('unsavedChangesWarning.dialogTitle'),
    message,
    confirmHint: `${tm('unsavedChangesWarning.options.saveAndSwitch')}:${tm('unsavedChangesWarning.options.confirm')}`,
    cancelHint: `${tm('unsavedChangesWarning.options.discardAndSwitch')}:${tm('unsavedChangesWarning.options.cancel')}`,
    closeHint: `${tm('unsavedChangesWarning.options.closeCard')}:"x"`,
  };
}

async function openUnsavedChangesDialog(message: string) {
  return (
    (await unsavedChangesDialog.value?.open(
      createUnsavedChangesDialogOptions(message),
    )) ?? false
  );
}

/**
 * Point the page at another profile, without losing edits made in this one.
 *
 * The select is bound one way on purpose: it stays on the profile being
 * edited until this decides to move, so declining the prompt needs no undo.
 */
async function onScopeChange(next: unknown) {
  const target = typeof next === 'string' ? next : '';
  if (!target || target === scope.value) return;

  if (!hasUnsavedChanges.value) {
    scope.value = target;
    await reloadProfile();
    return;
  }

  const previous = scope.value;
  const saveAndSwitch = await openUnsavedChangesDialog(
    tm('unsavedChangesWarning.switchConfig'),
  );
  if (saveAndSwitch === 'close' || scope.value !== previous) return;
  if (
    saveAndSwitch &&
    (!(await saveProfile(previous)) || hasUnsavedChanges.value)
  ) {
    return;
  }

  scope.value = target;
  await reloadProfile();
}

onBeforeRouteLeave(async () => {
  if (!hasUnsavedChanges.value) return true;
  // Staying is the safe answer: what is unsaved is the work loop's boundary.
  return askForConfirmation(
    `${tm('btwPage.unsavedTitle')}\n\n${tm('btwPage.unsavedMessage')}`,
    confirmDialog,
  );
});

onMounted(loadAll);
</script>

<style scoped>
@import '@/styles/dashboard-shell.css';

.btw-page__scope {
  max-width: 420px;
  padding: var(--astrbot-space-4);
  margin-bottom: var(--astrbot-space-4);
}
</style>
