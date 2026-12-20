<template>
  <div class="welcome-page">
    <header class="page-header overview-header">
      <div class="page-header__copy">
        <h1 class="page-header__title">
          {{ greetingText }}
          <span class="overview-greeting__emoji" aria-hidden="true">{{
            greetingEmoji
          }}</span>
        </h1>
        <p class="page-header__subtitle">{{ tm('subtitle') }}</p>
      </div>
      <OverviewStatus />
    </header>

    <v-alert v-if="statsFailed" type="warning" variant="tonal" class="mb-4">
      {{ tm('metrics.loadFailed') }}
      <template #append>
        <v-btn variant="text" :loading="statsLoading" @click="loadOverview">
          {{ tm('health.refresh') }}
        </v-btn>
      </template>
    </v-alert>

    <section
      class="metrics-grid"
      :aria-label="tm('metrics.title')"
      :aria-busy="statsLoading"
    >
      <article
        v-for="metric in metrics"
        :key="metric.key"
        class="metric-card"
        :class="`metric-card--${metric.tone}`"
      >
        <div class="metric-icon">
          <v-icon size="24">{{ metric.icon }}</v-icon>
        </div>
        <div class="metric-content">
          <h2 class="metric-label">{{ tm(`metrics.${metric.key}`) }}</h2>
          <div class="metric-value" :title="metric.exact">
            {{ metric.value }}
          </div>
          <div class="metric-comparison">
            <span
              :class="
                metric.direction > 0
                  ? 'text-success'
                  : metric.direction < 0
                    ? 'text-error'
                    : 'text-medium-emphasis'
              "
            >
              <v-icon v-if="metric.direction" size="18">
                {{ metric.direction > 0 ? 'mdi-arrow-up' : 'mdi-arrow-down' }}
              </v-icon>
              {{ metric.change }}
            </span>
            <span class="text-medium-emphasis">
              {{ tm('metrics.vsYesterday') }}
            </span>
          </div>
        </div>
      </article>
    </section>

    <OverviewSystemStats
      :system="overview?.system"
      :system-unavailable="statsFailed"
    />

    <div class="overview-panels">
      <section class="overview-panel surface">
        <div class="panel-header">
          <div class="panel-icon">
            <v-icon size="22">mdi-rocket-launch-outline</v-icon>
          </div>
          <div class="panel-heading">
            <h2 class="page-section-title">{{ tm('onboard.title') }}</h2>
            <p>{{ tm('onboard.subtitle') }}</p>
          </div>
        </div>
        <ol class="onboarding-steps">
          <li
            v-for="(step, index) in onboardingSteps"
            :key="step.key"
            class="onboarding-step"
          >
            <div
              class="step-marker"
              :class="{ 'step-marker--completed': step.completed }"
            >
              <v-icon v-if="step.completed" size="16">mdi-check</v-icon>
              <span v-else>{{ index + 1 }}</span>
            </div>
            <div class="step-copy">
              <h3>{{ tm(`onboard.${step.key}Title`) }}</h3>
              <p>{{ tm(`onboard.${step.key}Desc`) }}</p>
            </div>
            <v-btn
              :color="step.completed ? 'success' : 'primary'"
              variant="tonal"
              rounded="md"
              size="small"
              :prepend-icon="step.completed ? 'mdi-check' : undefined"
              :append-icon="step.completed ? undefined : 'mdi-arrow-right'"
              :loading="step.key === 'step2' && loadingPlatformDialog"
              @click="step.action"
            >
              {{
                tm(step.completed ? 'onboard.completed' : 'onboard.configure')
              }}
            </v-btn>
          </li>
        </ol>
      </section>

      <section class="overview-panel surface">
        <div class="panel-header">
          <div class="panel-icon">
            <v-icon size="22">mdi-book-open-outline</v-icon>
          </div>
          <div class="panel-heading">
            <h2 class="page-section-title">{{ tm('help.title') }}</h2>
            <p>{{ tm('help.subtitle') }}</p>
          </div>
        </div>
        <div class="welcome-help-grid">
          <a
            v-for="item in helpLinks"
            :key="item.path"
            class="welcome-help-tile surface"
            :href="docsHref(item.path, locale)"
            target="_blank"
            rel="noopener noreferrer"
          >
            <v-icon size="28" class="welcome-help-tile__icon">
              {{ item.icon }}
            </v-icon>
            <div class="welcome-help-tile__body">
              <div class="welcome-help-tile__title">
                {{ tm(item.titleKey) }}
              </div>
              <p class="welcome-help-tile__desc">
                {{ tm(item.descKey) }}
              </p>
            </div>
          </a>
        </div>
      </section>
    </div>

    <AddNewPlatform
      v-model:show="showAddPlatformDialog"
      :metadata="platformMetadata"
      :config-data="platformConfigData"
      :request-step-up="requestStepUp"
      @show-toast="handlePlatformToast"
      @refresh-config="loadPlatformConfigBase"
    />
    <ProviderConfigDialog v-model="showProviderDialog" />
    <DashboardStepUpDialog
      v-model="stepUpDialogOpen"
      :loading="stepUpLoading"
      :error-message="stepUpErrorMessage"
      @confirm="submitStepUp"
      @cancel="cancelStepUp"
    />
    <v-dialog v-model="showComputerAccessDialog" max-width="540">
      <v-card>
        <v-card-title class="text-headline-small pa-4 pb-0 pl-6">
          {{ tm('onboard.step3Title') }}
        </v-card-title>
        <v-card-text class="pa-6">
          <p class="text-body-2 text-medium-emphasis mb-5">
            {{ tm('onboard.step3Desc') }}
          </p>
          <v-select
            v-model="computerAccessRuntime"
            :items="computerAccessOptions"
            item-title="title"
            item-value="value"
            :label="tm('onboard.step3SelectLabel')"
            :loading="savingComputerAccess"
            :disabled="savingComputerAccess"
            hide-details
            density="comfortable"
            variant="outlined"
          />
          <v-btn
            variant="text"
            color="primary"
            class="mt-3"
            @click="showComputerAccessHelpDialog = true"
          >
            {{ tm('onboard.learnMore') }}
          </v-btn>
        </v-card-text>
        <v-card-actions class="px-6 pb-4">
          <v-spacer />
          <v-btn
            variant="tonal"
            color="primary"
            @click="showComputerAccessDialog = false"
          >
            {{ tm('onboard.step3HelpClose') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <v-dialog
      v-model="showComputerAccessHelpDialog"
      max-width="640"
      scrollable
      :aria-label="tm('onboard.step3HelpTitle')"
    >
      <v-card class="computer-access-help-dialog">
        <v-card-title class="text-headline-small pa-4 pb-0 pl-6">
          {{ tm('onboard.step3HelpTitle') }}
        </v-card-title>
        <v-card-text class="computer-access-help-dialog__content">
          <ol class="computer-access-help-list">
            <li>{{ tm('onboard.step3HelpItem1') }}</li>
            <li>{{ tm('onboard.step3HelpItem2') }}</li>
            <li>{{ tm('onboard.step3HelpItem3') }}</li>
          </ol>
        </v-card-text>
        <v-card-actions class="px-6 pb-4 computer-access-help-dialog__actions">
          <v-spacer />
          <v-btn
            color="primary"
            variant="text"
            @click="showComputerAccessHelpDialog = false"
          >
            {{ tm('onboard.step3HelpClose') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch, onMounted, onUnmounted } from 'vue';
import OverviewStatus from '@/components/overview/OverviewStatus.vue';
import OverviewSystemStats from '@/components/overview/OverviewSystemStats.vue';
import AddNewPlatform from '@/components/platform/AddNewPlatform.vue';
import ProviderConfigDialog from '@/components/chat/ProviderConfigDialog.vue';
import DashboardStepUpDialog from '@/components/shared/DashboardStepUpDialog.vue';
import {
  configProfileApi,
  providerApi,
  statsApi,
  systemConfigApi,
} from '@/api/v1';
import type { StatsDailyUsage, StatsSystemResources } from '@/api/v1';
import { useDashboardStepUp } from '@/composables/useDashboardStepUp';
import { useI18n, useModuleI18n } from '@/i18n/composables';
import { docsHref } from '@/utils/docsHref';
import { resolveErrorMessage } from '@/utils/errorUtils';
import { runConfigMutationWithStepUp, stepUpHeaders } from '@/utils/stepUp';
import { useToast } from '@/utils/toast';

type StepState = 'pending' | 'completed' | 'skipped';
type ComputerAccessRuntime = 'local' | 'none';

interface ProviderSettings {
  computer_use_runtime?: unknown;
  [key: string]: unknown;
}

interface DefaultConfigPayload {
  provider_settings?: ProviderSettings;
  agent_runner?: {
    runner_type?: string;
    config?: {
      model?: {
        provider_id?: string;
      };
    };
  };
  [key: string]: unknown;
}

interface PlatformConfigPayload {
  platform?: unknown[];
  [key: string]: unknown;
}

interface RuntimeConfigPayload {
  metadata?: Record<string, unknown>;
  config?: PlatformConfigPayload;
}

interface ProviderSourceEntry {
  id?: string;
  provider_type?: string;
  [key: string]: unknown;
}

interface ProviderEntry {
  id?: string;
  enable?: boolean;
  provider_type?: string;
  [key: string]: unknown;
}

interface ProviderTemplatePayload {
  providers?: ProviderEntry[];
  provider_sources?: ProviderSourceEntry[];
}

interface OverviewData {
  daily_usage?: {
    today: StatsDailyUsage;
    yesterday: StatsDailyUsage;
  };
  system?: StatsSystemResources;
}

const { locale } = useI18n();
const { tm } = useModuleI18n('features/welcome');
const { success: showSuccess, error: showError } = useToast();
const {
  dialogOpen: stepUpDialogOpen,
  loading: stepUpLoading,
  errorMessage: stepUpErrorMessage,
  requestStepUp,
  submitStepUp,
  cancelStepUp,
} = useDashboardStepUp();

const helpLinks = [
  {
    path: 'use/config-profiles.html',
    titleKey: 'help.configProfiles',
    descKey: 'help.configProfilesDesc',
    icon: 'mdi-cog-outline',
  },
  {
    path: 'use/group-wake.html',
    titleKey: 'help.groupWake',
    descKey: 'help.groupWakeDesc',
    icon: 'mdi-chat',
  },
  {
    path: 'use/authorization.html',
    titleKey: 'help.authorization',
    descKey: 'help.authorizationDesc',
    icon: 'mdi-shield-account-outline',
  },
  {
    path: 'use/webui.html',
    titleKey: 'help.webui',
    descKey: 'help.webuiDesc',
    icon: 'mdi-book-open-variant',
  },
] as const;

const overview = ref<OverviewData | null>(null);
const statsLoading = ref(false);
const statsFailed = ref(false);
let overviewTimer: ReturnType<typeof setInterval> | undefined;

const showAddPlatformDialog = ref(false);
const showProviderDialog = ref(false);
const showComputerAccessDialog = ref(false);
const showComputerAccessHelpDialog = ref(false);
const loadingPlatformDialog = ref(false);

const platformMetadata = ref<Record<string, unknown>>({});
const platformConfigData = ref<PlatformConfigPayload>({});
const platformCountBeforeOpen = ref(0);
const providerCountBeforeOpen = ref(0);

const platformStepState = ref<StepState>('pending');
const providerStepState = ref<StepState>('pending');
const computerAccessStepState = ref<StepState>('pending');
const computerAccessRuntime = ref<ComputerAccessRuntime>('none');
const savedComputerAccessRuntime = ref<ComputerAccessRuntime>('none');
const savingComputerAccess = ref(false);

function formatMetricValue(
  key: 'tokens' | 'messages' | 'active_sessions',
  current: number | undefined,
): string {
  if (current === undefined) return '—';
  const notation =
    key === 'tokens' && current >= 100000 ? 'compact' : 'standard';
  return new Intl.NumberFormat(locale.value, {
    notation,
    maximumFractionDigits: 2,
  }).format(current);
}

function formatMetricChange(
  current: number | undefined,
  delta: number,
  percentage: number | null,
): string {
  if (current === undefined) return '—';
  if (percentage !== null) {
    const sign = percentage > 0 ? '+' : '';
    return `${sign}${percentage.toLocaleString(locale.value, {
      maximumFractionDigits: 1,
    })}%`;
  }
  return delta > 0 ? tm('metrics.newActivity') : '0%';
}

const metrics = computed(() =>
  [
    {
      key: 'tokens' as const,
      icon: 'mdi-layers-triple-outline',
      tone: 'primary',
    },
    { key: 'messages' as const, icon: 'mdi-chat-outline', tone: 'info' },
    {
      key: 'active_sessions' as const,
      icon: 'mdi-account-multiple-outline',
      tone: 'success',
    },
  ].map((metric) => {
    const current = overview.value?.daily_usage?.today[metric.key];
    const previous = overview.value?.daily_usage?.yesterday[metric.key];
    const delta =
      current !== undefined && previous !== undefined ? current - previous : 0;
    const percentage = previous ? (delta / previous) * 100 : null;
    return {
      ...metric,
      exact: current?.toLocaleString(locale.value),
      value: formatMetricValue(metric.key, current),
      direction: delta === 0 ? 0 : Math.sign(delta),
      change: formatMetricChange(current, delta, percentage),
    };
  }),
);

const onboardingSteps = computed(() => [
  {
    key: 'step1',
    completed: providerStepState.value === 'completed',
    action: () => {
      void openProviderDialog();
    },
  },
  {
    key: 'step2',
    completed: platformStepState.value === 'completed',
    action: () => {
      void openPlatformDialog();
    },
  },
  {
    key: 'step3',
    completed: computerAccessStepState.value === 'completed',
    action: () => {
      showComputerAccessDialog.value = true;
    },
  },
]);

async function loadOverview() {
  if (statsLoading.value) return;
  statsLoading.value = true;
  try {
    const response = await statsApi.get(undefined, 'daily_usage,system');
    if (response.data.status !== 'ok') {
      throw new Error(response.data.message || 'Failed to load overview');
    }
    overview.value = response.data.data;
    statsFailed.value = false;
  } catch (error) {
    statsFailed.value = true;
    console.error('Failed to load overview metrics:', error);
  } finally {
    statsLoading.value = false;
  }
}

const springFestivalDates: Record<number, string> = {
  2025: '01-29',
  2026: '02-17',
  2027: '02-06',
  2028: '01-26',
  2029: '02-13',
  2030: '02-03',
};

function isSpringFestival() {
  const now = new Date();
  const year = now.getFullYear();
  const dateStr = springFestivalDates[year];

  if (!dateStr) return false;

  const [month, day] = dateStr.split('-').map(Number);
  const festivalDate = new Date(year, month - 1, day);

  const start = new Date(festivalDate);
  start.setDate(festivalDate.getDate() - 5);

  const end = new Date(festivalDate);
  end.setDate(festivalDate.getDate() + 5);

  // start of day for comparison
  const nowTime = now.setHours(0, 0, 0, 0);
  const startTime = start.setHours(0, 0, 0, 0);
  const endTime = end.setHours(0, 0, 0, 0);

  return nowTime >= startTime && nowTime <= endTime;
}

function isExactSpringFestivalDay() {
  const now = new Date();
  const year = now.getFullYear();
  const dateStr = springFestivalDates[year];

  if (!dateStr) return false;

  const [month, day] = dateStr.split('-').map(Number);
  const festivalDate = new Date(year, month - 1, day);

  const nowTime = new Date(now).setHours(0, 0, 0, 0);
  const festivalTime = festivalDate.setHours(0, 0, 0, 0);

  return nowTime === festivalTime;
}

const greetingEmoji = computed(() => {
  if (isExactSpringFestivalDay()) {
    return '🧨';
  }
  const hour = new Date().getHours();
  if (hour >= 0 && hour < 5) {
    return '😴';
  }
  return '👋';
});

const greetingText = computed(() => {
  if (isSpringFestival()) {
    return tm('greeting.newYear');
  }
  const hour = new Date().getHours();
  if (hour < 12) return tm('greeting.morning');
  if (hour < 18) return tm('greeting.afternoon');
  return tm('greeting.evening');
});

async function loadPlatformConfigBase() {
  const res = await systemConfigApi.runtime();
  const payload = (res.data.data || {}) as RuntimeConfigPayload;
  platformMetadata.value = payload.metadata || {};
  platformConfigData.value = payload.config || {};
}

async function fetchDefaultConfig(): Promise<DefaultConfigPayload> {
  const res = await configProfileApi.get('default');
  const payload = res.data?.data as
    { config?: DefaultConfigPayload } | undefined;
  return payload?.config || {};
}

function getChatProvidersFromTemplatePayload(payload: ProviderTemplatePayload) {
  const providers = payload?.providers || [];
  return providers.filter(
    (provider) => provider.provider_type === 'chat_completion',
  );
}

async function fetchChatProviders() {
  const response = await providerApi.schema();
  if (response.data.status !== 'ok') {
    throw new Error(response.data.message || tm('onboard.providerLoadFailed'));
  }
  return getChatProvidersFromTemplatePayload(response.data.data);
}

function pickDefaultProviderId(providers: ProviderEntry[]) {
  if (!providers.length) return '';
  const enabledProvider = providers.find(
    (provider) => provider.enable !== false,
  );
  return (enabledProvider || providers[0]).id || '';
}

async function syncDefaultConfigProviderIfNeeded() {
  const providers = await fetchChatProviders();
  if (!providers.length) return;

  const targetProviderId = pickDefaultProviderId(providers);
  if (!targetProviderId) return;

  const configData = await fetchDefaultConfig();
  if (configData?.agent_runner?.runner_type !== 'local') {
    return;
  }
  const modelConfig = configData.agent_runner.config?.model;
  if (!modelConfig) return;

  if (modelConfig.provider_id === targetProviderId) return;

  modelConfig.provider_id = targetProviderId;

  const updateRes = await runConfigMutationWithStepUp(
    (stepUp) =>
      configProfileApi.update(
        'default',
        configData,
        stepUp ? { headers: stepUpHeaders(stepUp) } : undefined,
      ),
    'default',
    requestStepUp,
  );
  if (!updateRes) {
    return;
  }
  if (updateRes.data.status !== 'ok') {
    throw new Error(
      updateRes.data.message || tm('onboard.providerUpdateFailed'),
    );
  }

  showSuccess(tm('onboard.providerDefaultUpdated', { id: targetProviderId }));
}

function normalizeComputerAccessRuntime(
  runtime: unknown,
): ComputerAccessRuntime {
  return runtime === 'local' ? 'local' : 'none';
}

function syncComputerAccessRuntime(configData: DefaultConfigPayload) {
  const providerSettings = configData?.provider_settings || {};
  const currentRuntime = providerSettings?.computer_use_runtime;
  const normalizedRuntime = normalizeComputerAccessRuntime(currentRuntime);

  computerAccessRuntime.value = normalizedRuntime;
  savedComputerAccessRuntime.value = normalizedRuntime;
  computerAccessStepState.value =
    currentRuntime === 'local' || currentRuntime === 'none'
      ? 'completed'
      : 'pending';
}

const computerAccessOptions = computed(() => [
  { title: tm('onboard.step3Allow'), value: 'local' },
  { title: tm('onboard.step3Deny'), value: 'none' },
]);

async function saveComputerAccessRuntime() {
  savingComputerAccess.value = true;
  try {
    const configData = await fetchDefaultConfig();
    if (!configData.provider_settings) {
      configData.provider_settings = {};
    }

    configData.provider_settings.computer_use_runtime =
      computerAccessRuntime.value;

    const updateRes = await runConfigMutationWithStepUp(
      (stepUp) =>
        configProfileApi.update(
          'default',
          configData,
          stepUp ? { headers: stepUpHeaders(stepUp) } : undefined,
        ),
      'default',
      requestStepUp,
    );
    if (!updateRes) {
      computerAccessRuntime.value = savedComputerAccessRuntime.value;
      return;
    }
    if (updateRes.data.status !== 'ok') {
      throw new Error(
        updateRes.data.message || tm('onboard.computerAccessUpdateFailed'),
      );
    }

    savedComputerAccessRuntime.value = computerAccessRuntime.value;
    computerAccessStepState.value = 'completed';
    showSuccess(
      tm(
        computerAccessRuntime.value === 'local'
          ? 'onboard.computerAccessAllowed'
          : 'onboard.computerAccessDenied',
      ),
    );
  } catch (err: unknown) {
    computerAccessRuntime.value = savedComputerAccessRuntime.value;
    showError(
      resolveErrorMessage(err, tm('onboard.computerAccessUpdateFailed')),
    );
  } finally {
    savingComputerAccess.value = false;
  }
}

onMounted(async () => {
  void loadOverview();
  overviewTimer = setInterval(() => {
    if (!document.hidden) void loadOverview();
  }, 30000);

  try {
    await loadPlatformConfigBase();
    if ((platformConfigData.value.platform || []).length > 0) {
      platformStepState.value = 'completed';
    }
  } catch (e) {
    console.error(e);
  }

  try {
    const providers = await fetchChatProviders();
    if (providers.length > 0) {
      providerStepState.value = 'completed';
    }
  } catch (e) {
    console.error(e);
  }

  try {
    const defaultConfig = await fetchDefaultConfig();
    syncComputerAccessRuntime(defaultConfig);
  } catch (e) {
    console.error(e);
  }
});

onUnmounted(() => {
  if (overviewTimer) clearInterval(overviewTimer);
});

function handlePlatformToast({
  message,
  type,
}: {
  message: string;
  type: 'success' | 'error';
}) {
  if (type === 'error') {
    showError(message);
    return;
  }
  showSuccess(message);
}

async function openPlatformDialog() {
  loadingPlatformDialog.value = true;
  try {
    await loadPlatformConfigBase();
    platformCountBeforeOpen.value = (
      platformConfigData.value.platform || []
    ).length;
    showAddPlatformDialog.value = true;
  } catch (err: unknown) {
    showError(resolveErrorMessage(err, tm('onboard.platformLoadFailed')));
  } finally {
    loadingPlatformDialog.value = false;
  }
}

async function openProviderDialog() {
  try {
    const providers = await fetchChatProviders();
    providerCountBeforeOpen.value = providers.length;
    showProviderDialog.value = true;
  } catch (err: unknown) {
    showError(resolveErrorMessage(err, tm('onboard.providerLoadFailed')));
  }
}

watch(showAddPlatformDialog, async (visible, wasVisible) => {
  if (!wasVisible || visible) return;
  try {
    await loadPlatformConfigBase();
    const newCount = (platformConfigData.value.platform || []).length;
    if (newCount > platformCountBeforeOpen.value) {
      platformStepState.value = 'completed';
    }
  } catch (err: unknown) {
    showError(resolveErrorMessage(err, tm('onboard.platformLoadFailed')));
  }
});

watch(showProviderDialog, async (visible, wasVisible) => {
  if (!wasVisible || visible) return;
  try {
    const providers = await fetchChatProviders();
    if (providers.length > providerCountBeforeOpen.value) {
      providerStepState.value = 'completed';
      await syncDefaultConfigProviderIfNeeded();
    }
  } catch (err: unknown) {
    showError(resolveErrorMessage(err, tm('onboard.providerUpdateFailed')));
  }
});

watch(computerAccessRuntime, async (value, oldValue) => {
  if (value === oldValue) return;
  if (value === savedComputerAccessRuntime.value) return;
  if (savingComputerAccess.value) return;

  try {
    await saveComputerAccessRuntime();
  } catch {
    computerAccessRuntime.value = savedComputerAccessRuntime.value;
  }
});
</script>

<style scoped>
.welcome-page {
  max-width: 1560px;
  margin: 0 auto;
}

.overview-header {
  align-items: flex-start;
}

.overview-greeting__emoji {
  display: inline-block;
  margin-inline-start: 4px;
}

.metrics-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--astrbot-space-4);
  margin-bottom: var(--astrbot-space-4);
}

.metric-card {
  --metric-color: var(--v-theme-primary);
  display: flex;
  align-items: flex-start;
  gap: var(--astrbot-space-4);
  padding: var(--astrbot-space-4);
  border: 1px solid rgb(var(--v-theme-outline-variant));
  border-radius: 8px;
  background: rgba(var(--metric-color), 0.07);
}

.metric-card--info {
  --metric-color: var(--v-theme-info);
}

.metric-card--success {
  --metric-color: var(--v-theme-success);
}

.metric-icon,
.panel-icon {
  display: grid;
  place-items: center;
  flex-shrink: 0;
  width: 44px;
  height: 44px;
  border-radius: 50%;
  background: rgba(var(--metric-color, var(--v-theme-primary)), 0.09);
  color: rgb(var(--metric-color, var(--v-theme-primary)));
}

.metric-content {
  min-width: 0;
}

.metric-label {
  font-size: 14px;
  font-weight: 600;
  line-height: 1.5;
}

.metric-value {
  font-size: clamp(26px, 2.4vw, 30px);
  line-height: 1.25;
  font-weight: 700;
  margin: 6px 0;
  letter-spacing: -1px;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}

.metric-comparison {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 13px;
}

.overview-panels {
  display: grid;
  grid-template-columns: 1.08fr 1fr;
  gap: var(--astrbot-space-4);
}

.overview-panel {
  min-width: 0;
  padding: var(--astrbot-space-4);
}

.panel-header {
  display: flex;
  align-items: center;
  gap: var(--astrbot-space-3);
  margin-bottom: var(--astrbot-space-4);
}

.panel-heading {
  flex: 1;
  min-width: 0;
}

.panel-heading p,
.step-copy p {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 13px;
  line-height: 1.6;
  margin: 4px 0 0;
}

.panel-icon {
  width: 40px;
  height: 40px;
  color: rgb(var(--v-theme-primary));
}

.onboarding-steps {
  list-style: none;
  padding: 0;
  margin: 0;
}

.onboarding-step {
  position: relative;
  display: flex;
  align-items: center;
  gap: var(--astrbot-space-3);
  padding: 10px 0;
  min-height: 66px;
}

.onboarding-step:not(:last-child)::after {
  position: absolute;
  content: '';
  top: calc(50% + 13px);
  bottom: calc(-50% + 13px);
  left: 13px;
  width: 2px;
  background: rgb(var(--v-theme-outline-variant));
}

.step-marker {
  display: grid;
  place-items: center;
  flex-shrink: 0;
  width: 28px;
  height: 28px;
  border-radius: 50%;
  color: rgb(var(--v-theme-on-primary));
  background: rgb(var(--v-theme-primary));
  font-size: 13px;
  z-index: 1;
}

.step-marker--completed {
  background: rgb(var(--v-theme-success));
  color: rgb(var(--v-theme-on-success));
}

.step-copy {
  flex: 1;
  min-width: 0;
}

.step-copy h3 {
  font-size: 14px;
  line-height: 1.5;
  font-weight: 600;
}

.onboarding-step .v-btn {
  flex-shrink: 0;
  font-size: 12px;
  letter-spacing: 0;
}

.welcome-help-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--astrbot-space-3);
}

.welcome-help-tile {
  display: flex;
  align-items: flex-start;
  gap: var(--astrbot-space-3);
  padding: var(--astrbot-space-4);
  color: inherit;
  text-decoration: none;
}

.welcome-help-tile:hover {
  background: rgb(var(--v-theme-extension-surface));
}

.welcome-help-tile:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
}

.welcome-help-tile__icon {
  flex-shrink: 0;
  color: rgb(var(--v-theme-primary));
}

.welcome-help-tile__body {
  min-width: 0;
}

.welcome-help-tile__title {
  color: rgb(var(--v-theme-on-surface));
  font-size: 16px;
  font-weight: 600;
  line-height: 24px;
}

.welcome-help-tile__desc {
  margin: var(--astrbot-space-1) 0 0;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 14px;
  line-height: 20px;
}

.computer-access-help-list {
  margin: 0;
  padding-left: 1.25rem;
}

.computer-access-help-dialog {
  display: flex;
  flex-direction: column;
  max-height: min(80vh, 560px);
}

.computer-access-help-dialog__content {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}

.computer-access-help-dialog__actions {
  flex: 0 0 auto;
}

@media (max-width: 1200px) {
  .overview-panels {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 960px) {
  .welcome-help-grid {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 700px) {
  .overview-header {
    flex-direction: column;
    align-items: flex-start;
    gap: var(--astrbot-space-3);
  }

  .metrics-grid {
    grid-template-columns: 1fr;
    gap: var(--astrbot-space-3);
  }

  .metric-card {
    padding: var(--astrbot-space-3);
    gap: var(--astrbot-space-3);
  }

  .panel-header {
    flex-wrap: wrap;
  }

  .onboarding-step {
    display: grid;
    grid-template-columns: 28px minmax(0, 1fr);
    gap: 8px 12px;
    padding-block: 12px;
  }

  .onboarding-step .v-btn {
    grid-column: 2;
    justify-self: start;
  }

  .onboarding-step:not(:last-child)::after {
    top: 40px;
    bottom: -12px;
  }
}
</style>
