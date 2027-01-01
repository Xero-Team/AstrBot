<template>
  <div class="subagent-page page">
    <header class="page-header">
      <div class="page-header__copy">
        <div class="subagent-page__title-row">
          <h1 class="page-header__title">
            {{ tm('page.title') }}
            <ConfigDocsLink docs="use/subagent.html" />
          </h1>
          <v-chip size="x-small" color="warning" variant="tonal" label>
            {{ tm('page.beta') }}
          </v-chip>
        </div>
        <p class="page-header__subtitle">{{ tm('page.subtitle') }}</p>
      </div>

      <div class="page-header__actions">
        <v-btn
          variant="text"
          color="primary"
          prepend-icon="mdi-refresh"
          :loading="loading"
          @click="reload"
        >
          {{ tm('actions.refresh') }}
        </v-btn>
        <v-btn
          variant="tonal"
          color="primary"
          prepend-icon="mdi-content-save"
          :loading="saving"
          :disabled="saving || loading || !hasLoaded"
          @click="save"
        >
          {{ tm('actions.save') }}
        </v-btn>
      </div>
    </header>

    <div v-if="hasUnsavedChanges" class="unsaved-banner">
      <v-icon size="18" color="warning">mdi-alert-circle-outline</v-icon>
      <span class="unsaved-banner-text">{{
        tm('messages.unsavedChangesNotice')
      }}</span>
    </div>

    <div class="section-heading">
      <div>
        <h2 class="page-section-title">
          {{ tm('section.globalSettings') }}
        </h2>
        <p class="section-subtitle">{{ mainStateDescription }}</p>
      </div>
    </div>

    <div class="form-grid form-grid--two mb-5">
      <div class="surface setting-card">
        <div class="setting-card-head">
          <div>
            <div class="setting-title">{{ tm('switches.enable') }}</div>
            <div class="setting-subtitle">
              {{ tm('switches.enableHint') }}
            </div>
          </div>
          <v-switch
            v-model="cfg.main_enable"
            color="primary"
            hide-details
            inset
            density="comfortable"
            :aria-label="tm('switches.enable')"
          />
        </div>
      </div>

      <div class="surface setting-card">
        <div class="setting-card-head">
          <div>
            <div class="setting-title">{{ tm('switches.dedupe') }}</div>
            <div class="setting-subtitle">
              {{ tm('switches.dedupeHint') }}
            </div>
          </div>
          <v-switch
            v-model="cfg.remove_main_duplicate_tools"
            :disabled="!cfg.main_enable"
            color="primary"
            hide-details
            inset
            density="comfortable"
            :aria-label="tm('switches.dedupe')"
          />
        </div>
      </div>
    </div>

    <div class="section-heading">
      <div>
        <h2 class="page-section-title">{{ tm('section.title') }}</h2>
        <p class="section-subtitle">{{ tm('section.subtitle') }}</p>
      </div>
      <div class="inline-control-row">
        <v-chip
          size="small"
          variant="outlined"
          prepend-icon="mdi-robot-outline"
        >
          {{ cfg.agents.length }}
        </v-chip>
        <v-btn
          color="primary"
          variant="tonal"
          prepend-icon="mdi-plus"
          @click="addAgent"
        >
          {{ tm('actions.add') }}
        </v-btn>
      </div>
    </div>

    <div v-if="cfg.agents.length === 0" class="surface empty-card empty-state">
      <v-icon icon="mdi-robot-off" size="60" />
      <div class="empty-title">{{ tm('empty.title') }}</div>
      <p class="empty-subtitle">{{ tm('empty.subtitle') }}</p>
      <v-btn color="primary" variant="tonal" @click="addAgent">
        {{ tm('empty.action') }}
      </v-btn>
    </div>

    <div v-else class="subagent-list">
      <section
        v-for="(agent, idx) in cfg.agents"
        :key="agent.__key"
        class="surface agent-panel"
      >
        <div class="agent-summary">
          <div class="agent-summary-main">
            <div class="agent-summary-top">
              <v-badge
                dot
                :color="agent.enabled ? 'success' : 'on-surface-variant'"
                inline
              />
              <span class="agent-name">{{
                agent.name || tm('cards.unnamed')
              }}</span>
              <v-chip
                size="x-small"
                variant="tonal"
                :color="agent.enabled ? 'success' : 'default'"
              >
                {{
                  agent.enabled
                    ? tm('cards.statusEnabled')
                    : tm('cards.statusDisabled')
                }}
              </v-chip>
            </div>
            <div class="agent-summary-desc">
              {{ agent.public_description || tm('cards.noDescription') }}
            </div>
          </div>
          <div class="agent-summary-actions">
            <v-btn
              :append-icon="
                isAgentExpanded(agent.__key)
                  ? 'mdi-chevron-up'
                  : 'mdi-chevron-down'
              "
              variant="text"
              color="default"
              density="comfortable"
              @click="toggleAgentExpanded(agent.__key)"
            >
              {{
                isAgentExpanded(agent.__key)
                  ? tm('actions.collapse')
                  : tm('actions.expand')
              }}
            </v-btn>
            <v-switch
              v-model="agent.enabled"
              color="success"
              hide-details
              inset
              density="compact"
              :aria-label="tm('cards.switchLabel')"
            />
            <v-btn
              icon="mdi-delete-outline"
              variant="text"
              color="error"
              density="comfortable"
              :aria-label="tm('actions.delete')"
              @click="removeAgent(idx)"
            />
          </div>
        </div>

        <v-expand-transition>
          <div v-show="isAgentExpanded(agent.__key)" class="agent-edit-grid">
            <section class="surface inner-card">
              <h3 class="page-section-title section-mini-title">
                {{ tm('section.agentSetup') }}
              </h3>
              <div class="form-grid">
                <v-text-field
                  v-model="agent.name"
                  :label="tm('form.nameLabel')"
                  :rules="[
                    (v) => !!v || tm('messages.nameRequired'),
                    (v) =>
                      /^[a-z][a-z0-9_]*$/.test(v) || tm('messages.namePattern'),
                  ]"
                  variant="outlined"
                  density="comfortable"
                  hide-details="auto"
                />

                <div class="selector-wrap">
                  <div class="selector-label">
                    {{ tm('form.providerLabel') }}
                  </div>
                  <div class="selector-card">
                    <ProviderSelector
                      v-model="agent.provider_id"
                      provider-type="chat_completion"
                      variant="outlined"
                      density="comfortable"
                      clearable
                    />
                  </div>
                </div>

                <div class="selector-wrap">
                  <div class="selector-label">
                    {{ tm('form.promptLabel') }}
                  </div>
                  <div class="selector-card">
                    <PromptSelector v-model="agent.prompt_id" />
                  </div>
                </div>

                <v-textarea
                  v-model="agent.public_description"
                  :label="tm('form.descriptionLabel')"
                  variant="outlined"
                  density="comfortable"
                  auto-grow
                  hide-details="auto"
                />
              </div>
            </section>

            <section class="surface inner-card">
              <h3 class="page-section-title section-mini-title">
                {{ tm('cards.promptPreview') }}
              </h3>
              <p class="section-subtitle">{{ tm('cards.previewHint') }}</p>
              <div class="prompt-preview-wrap">
                <PromptQuickPreview
                  :model-value="agent.prompt_id"
                  class="h-100"
                />
              </div>
            </section>
          </div>
        </v-expand-transition>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { onBeforeRouteLeave } from 'vue-router';
import { subagentApi } from '@/api/v1';
import ConfigDocsLink from '@/components/shared/ConfigDocsLink.vue';
import PromptQuickPreview from '@/components/shared/PromptQuickPreview.vue';
import PromptSelector from '@/components/shared/PromptSelector.vue';
import ProviderSelector from '@/components/shared/ProviderSelector.vue';
import { useModuleI18n } from '@/i18n/composables';
import { askForConfirmation, useConfirmDialog } from '@/utils/confirmDialog';
import { useToast } from '@/utils/toast';

type SubAgentItem = {
  __key: string;
  name: string;
  prompt_id: string;
  public_description: string;
  enabled: boolean;
  provider_id?: string;
};

type SubAgentConfig = {
  main_enable: boolean;
  remove_main_duplicate_tools: boolean;
  agents: SubAgentItem[];
};

type RawSubAgentItem = Partial<Omit<SubAgentItem, '__key'>> &
  Record<string, unknown>;

type RawSubAgentConfig = {
  main_enable?: unknown;
  remove_main_duplicate_tools?: unknown;
  agents?: unknown;
};

const { tm } = useModuleI18n('features/subagent');
const confirmDialog = useConfirmDialog();

const loading = ref(false);
const saving = ref(false);

const expandedAgents = ref<Record<string, boolean>>({});
const initialSnapshot = ref('');
const hasLoaded = ref(false);

const { toast: showToast } = useToast();

function toast(
  message: string,
  color: 'success' | 'error' | 'warning' = 'success',
) {
  showToast(message, color);
}

const cfg = ref<SubAgentConfig>({
  main_enable: false,
  remove_main_duplicate_tools: false,
  agents: [],
});

const mainStateDescription = computed(() =>
  cfg.value.main_enable
    ? tm('description.enabled')
    : tm('description.disabled'),
);

const hasUnsavedChanges = computed(
  () => hasLoaded.value && serializeConfig(cfg.value) !== initialSnapshot.value,
);

function normalizeConfig(raw: RawSubAgentConfig): SubAgentConfig {
  const main_enable = Boolean(raw?.main_enable);
  const remove_main_duplicate_tools = Boolean(raw?.remove_main_duplicate_tools);
  const agentsRaw = Array.isArray(raw?.agents)
    ? (raw.agents as RawSubAgentItem[])
    : [];

  const agents: SubAgentItem[] = agentsRaw.map((a, i) => ({
    __key: `${Date.now()}_${i}_${Math.random().toString(16).slice(2)}`,
    name: (a?.name ?? '').toString(),
    prompt_id: (a?.prompt_id ?? '').toString(),
    public_description: (a?.public_description ?? '').toString(),
    enabled: a?.enabled !== false,
    provider_id: a?.provider_id ?? undefined,
  }));

  return { main_enable, remove_main_duplicate_tools, agents };
}

function serializeConfig(config: SubAgentConfig): string {
  return JSON.stringify({
    main_enable: config.main_enable,
    remove_main_duplicate_tools: config.remove_main_duplicate_tools,
    agents: config.agents.map((agent) => ({
      name: agent.name,
      prompt_id: agent.prompt_id,
      public_description: agent.public_description,
      enabled: agent.enabled,
      provider_id: agent.provider_id ?? null,
    })),
  });
}

async function loadConfig() {
  loading.value = true;
  try {
    const res = await subagentApi.getConfig();
    if (res.data.status === 'ok') {
      cfg.value = normalizeConfig(res.data.data);
      expandedAgents.value = Object.fromEntries(
        cfg.value.agents.map((agent) => [agent.__key, false]),
      );
      initialSnapshot.value = serializeConfig(cfg.value);
      hasLoaded.value = true;
    } else {
      toast(res.data.message || tm('messages.loadConfigFailed'), 'error');
    }
  } catch {
    toast(tm('messages.loadConfigFailed'), 'error');
  } finally {
    loading.value = false;
  }
}

function addAgent() {
  const key = `${Date.now()}_${Math.random().toString(16).slice(2)}`;
  cfg.value.agents.push({
    __key: key,
    name: '',
    prompt_id: '',
    public_description: '',
    enabled: true,
    provider_id: undefined,
  });
  expandedAgents.value[key] = false;
}

function removeAgent(idx: number) {
  const [removed] = cfg.value.agents.splice(idx, 1);
  if (removed) {
    delete expandedAgents.value[removed.__key];
  }
}

function isAgentExpanded(key: string): boolean {
  return expandedAgents.value[key] !== false;
}

function toggleAgentExpanded(key: string) {
  expandedAgents.value[key] = !isAgentExpanded(key);
}

function validateBeforeSave(): boolean {
  const nameRe = /^[a-z][a-z0-9_]{0,63}$/;
  const seen = new Set<string>();

  for (const agent of cfg.value.agents) {
    const name = (agent.name || '').trim();
    if (!name) {
      toast(tm('messages.nameMissing'), 'warning');
      return false;
    }
    if (!nameRe.test(name)) {
      toast(tm('messages.nameInvalid'), 'warning');
      return false;
    }
    if (seen.has(name)) {
      toast(tm('messages.nameDuplicate', { name }), 'warning');
      return false;
    }
    seen.add(name);
    if (!agent.prompt_id) {
      toast(tm('messages.promptMissing', { name }), 'warning');
      return false;
    }
  }

  return true;
}

async function save() {
  if (saving.value || loading.value) return;
  if (!hasLoaded.value) {
    toast(tm('messages.loadConfigFailed'), 'error');
    return;
  }
  if (!validateBeforeSave()) return;
  saving.value = true;
  try {
    const payload = {
      main_enable: cfg.value.main_enable,
      remove_main_duplicate_tools: cfg.value.remove_main_duplicate_tools,
      agents: cfg.value.agents.map((agent) => ({
        name: agent.name,
        prompt_id: agent.prompt_id,
        public_description: agent.public_description,
        enabled: agent.enabled,
        provider_id: agent.provider_id,
      })),
    };

    const res = await subagentApi.updateConfig(payload);
    if (res.data.status === 'ok') {
      initialSnapshot.value = serializeConfig(cfg.value);
      hasLoaded.value = true;
      toast(res.data.message || tm('messages.saveSuccess'), 'success');
    } else {
      toast(res.data.message || tm('messages.saveFailed'), 'error');
    }
  } catch {
    toast(tm('messages.saveFailed'), 'error');
  } finally {
    saving.value = false;
  }
}

async function reload() {
  if (hasUnsavedChanges.value) {
    const confirmed = await askForConfirmation(
      tm('messages.unsavedChangesReloadConfirm'),
      confirmDialog,
    );
    if (!confirmed) {
      return;
    }
  }
  await loadConfig();
}

async function confirmLeaveIfNeeded(): Promise<boolean> {
  if (!hasUnsavedChanges.value) {
    return true;
  }

  return askForConfirmation(
    tm('messages.unsavedChangesLeaveConfirm'),
    confirmDialog,
  );
}

function handleBeforeUnload(event: BeforeUnloadEvent) {
  if (!hasUnsavedChanges.value) {
    return;
  }

  event.preventDefault();
  event.returnValue = true;
}

onMounted(() => {
  window.addEventListener('beforeunload', handleBeforeUnload);
  void reload();
});

onBeforeUnmount(() => {
  window.removeEventListener('beforeunload', handleBeforeUnload);
});

onBeforeRouteLeave(async () => {
  return confirmLeaveIfNeeded();
});
</script>

<style scoped>
.subagent-page__title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--astrbot-space-2);
}

.section-heading {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--astrbot-space-4);
  margin-bottom: var(--astrbot-space-4);
}

.section-subtitle {
  margin: var(--astrbot-space-1) 0 0;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 13px;
  line-height: 1.6;
}

.form-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: var(--astrbot-space-4);
}

.form-grid--two {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.setting-card {
  padding: var(--astrbot-space-4);
}

.setting-card-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
}

.setting-title {
  font-size: 16px;
  font-weight: 600;
  line-height: 24px;
}

.setting-subtitle {
  margin-top: var(--astrbot-space-2);
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 13px;
  line-height: 18px;
}

.empty-card {
  min-height: 280px;
  align-content: center;
}

.empty-title {
  font-size: 18px;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.empty-subtitle {
  margin: 0;
}

.subagent-list {
  display: grid;
  gap: 16px;
}

.agent-panel {
  display: grid;
  gap: var(--astrbot-space-4);
  padding: var(--astrbot-space-4);
}

.agent-summary {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  width: 100%;
}

.agent-summary-main {
  min-width: 0;
  flex: 1;
}

.agent-summary-top {
  display: flex;
  align-items: center;
  gap: var(--astrbot-space-2);
  min-width: 0;
}

.agent-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 18px;
  font-weight: 600;
  line-height: 24px;
}

.agent-summary-desc {
  margin-top: 8px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 13px;
  line-height: 18px;
}

.agent-summary-actions {
  display: flex;
  align-items: center;
  gap: var(--astrbot-space-2);
  flex-shrink: 0;
}

.agent-edit-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--astrbot-space-4);
}

.inner-card {
  min-width: 0;
  padding: var(--astrbot-space-4);
}

.section-mini-title {
  margin-bottom: var(--astrbot-space-2);
}

.selector-wrap {
  display: grid;
  gap: 8px;
}

.selector-label {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 13px;
  font-weight: 500;
}

.selector-card {
  border: 1px solid rgb(var(--v-theme-outline-variant));
  border-radius: 8px;
  padding: var(--astrbot-space-3);
  background: rgb(var(--v-theme-surface));
}

.prompt-preview-wrap {
  min-height: 320px;
}

@media (max-width: 1080px) {
  .agent-edit-grid,
  .form-grid--two {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 900px) {
  .section-heading,
  .setting-card-head,
  .agent-summary {
    flex-direction: column;
    align-items: flex-start;
  }
}
</style>
