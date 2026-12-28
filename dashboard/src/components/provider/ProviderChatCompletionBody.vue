<template>
  <div v-if="selectedProviderSource" class="provider-config-shell">
    <div class="provider-config-header">
      <div class="provider-config-identity">
        <v-avatar size="42" rounded="md" class="provider-config-avatar">
          <v-img
            v-if="selectedProviderSource?.provider"
            :src="resolveSourceIcon(selectedProviderSource)"
            :class="{
              'provider-icon--monochrome': isMonochromeSourceIcon(
                selectedProviderSource,
              ),
            }"
            alt=""
            width="28"
            height="28"
          />
          <v-icon v-else size="24">mdi-creation</v-icon>
        </v-avatar>
        <div class="provider-config-headline">
          <div class="provider-config-title">{{ title }}</div>
          <div class="provider-config-subtitle" :title="subtitle">
            {{ subtitle || 'N/A' }}
          </div>
        </div>
      </div>

      <div class="provider-config-actions">
        <v-btn
          color="primary"
          prepend-icon="mdi-content-save-outline"
          :loading="savingSource"
          :disabled="!isSourceModified"
          :aria-label="tm('providerSources.save')"
          :title="tm('providerSources.save')"
          variant="tonal"
          rounded="md"
          @click="emit('save')"
        >
          {{ tm('providerSources.save') }}
        </v-btn>
      </div>
    </div>

    <v-divider></v-divider>

    <div class="provider-config-body">
      <section class="provider-section config-form">
        <div class="provider-section-head">
          <div class="provider-section-title">
            {{ tm('providers.settings') }}
          </div>
        </div>
        <AstrBotConfig
          v-if="basicSourceConfig"
          :iterable="basicSourceConfig"
          :metadata="providerSourceSchema"
          :field-links="providerSourceFieldLinks"
          metadata-key="provider"
          :is-editing="true"
        />
      </section>

      <v-divider v-if="advancedSourceConfig"></v-divider>

      <section v-if="advancedSourceConfig" class="provider-section config-form">
        <div class="provider-section-head">
          <div class="provider-section-title">
            {{ tm('providerSources.advancedConfig') }}
          </div>
        </div>
        <AstrBotConfig
          :iterable="advancedSourceConfig"
          :metadata="providerSourceSchema"
          metadata-key="provider"
          :is-editing="true"
        />
      </section>

      <v-divider></v-divider>

      <section class="provider-section provider-section--models">
        <ProviderModelsPanel
          v-model:model-search="modelSearchProxy"
          :entries="entries"
          :available-count="availableCount"
          :loading-models="loadingModels"
          :is-source-modified="isSourceModified"
          :supports-image-input="supportsImageInput"
          :supports-audio-input="supportsAudioInput"
          :supports-tool-call="supportsToolCall"
          :supports-reasoning="supportsReasoning"
          :format-context-limit="formatContextLimit"
          :saving-providers="savingProviders"
          :testing-providers="testingProviders"
          :tm="tm"
          @fetch-models="emit('fetch-models')"
          @open-manual-model="emit('open-manual-model')"
          @open-provider-edit="emit('open-provider-edit', $event)"
          @toggle-provider-enable="emit('toggle-provider-enable', $event)"
          @test-provider="emit('test-provider', $event)"
          @delete-provider="emit('delete-provider', $event)"
          @add-model-provider="emit('add-model-provider', $event)"
        />
      </section>
    </div>
  </div>

  <div v-else class="provider-empty-state">
    <v-icon size="48" color="on-surface-variant"
      >mdi-cursor-default-click</v-icon
    >
    <p class="mt-2">{{ tm('providerSources.selectHint') }}</p>
  </div>
</template>

<script setup lang="ts">
import { computed, type PropType } from 'vue';
import AstrBotConfig from '@/components/shared/AstrBotConfig.vue';
import ProviderModelsPanel from '@/components/provider/ProviderModelsPanel.vue';
import { normalizeTextInput } from '@/utils/inputValue';
import type { ProviderModelMetadata } from '@/utils/providerMetadata';

interface ProviderSourceItem {
  id?: string;
  api_base?: string;
  provider?: string;
  [key: string]: unknown;
}

interface ProviderItem {
  id?: string;
  model?: string;
  enable?: boolean;
  modalities?: string[];
  [key: string]: unknown;
}

interface ConfiguredModelEntry {
  type: 'configured';
  provider: ProviderItem;
  metadata: ProviderModelMetadata | null;
  hasModelMetadata?: boolean;
}

interface AvailableModelEntry {
  type: 'available';
  model: string;
  metadata: ProviderModelMetadata | null;
  hasModelMetadata?: boolean;
}

type MergedModelEntry = ConfiguredModelEntry | AvailableModelEntry;

interface FieldLink {
  label: string;
  href: string;
}

type SupportsCapability = (
  meta: ProviderModelMetadata | null | undefined,
) => boolean;

const props = defineProps({
  selectedProviderSource: {
    type: Object as PropType<ProviderSourceItem | null>,
    default: null,
  },
  title: {
    type: String,
    default: '',
  },
  subtitle: {
    type: String,
    default: '',
  },
  basicSourceConfig: {
    type: Object as PropType<Record<string, unknown> | null>,
    default: null,
  },
  advancedSourceConfig: {
    type: Object as PropType<Record<string, unknown> | null>,
    default: null,
  },
  providerSourceSchema: {
    type: Object as PropType<Record<string, unknown>>,
    default: () => ({}),
  },
  providerSourceFieldLinks: {
    type: Object as PropType<Record<string, FieldLink | undefined>>,
    default: () => ({}),
  },
  modelSearch: {
    type: String,
    default: '',
  },
  entries: {
    type: Array as PropType<MergedModelEntry[]>,
    default: () => [],
  },
  availableCount: {
    type: Number,
    default: 0,
  },
  loadingModels: {
    type: Boolean,
    default: false,
  },
  savingSource: {
    type: Boolean,
    default: false,
  },
  isSourceModified: {
    type: Boolean,
    default: false,
  },
  supportsImageInput: {
    type: Function as PropType<SupportsCapability>,
    required: true,
  },
  supportsAudioInput: {
    type: Function as PropType<SupportsCapability>,
    required: true,
  },
  supportsToolCall: {
    type: Function as PropType<SupportsCapability>,
    required: true,
  },
  supportsReasoning: {
    type: Function as PropType<SupportsCapability>,
    required: true,
  },
  formatContextLimit: {
    type: Function as PropType<
      (meta: ProviderModelMetadata | null | undefined) => string
    >,
    required: true,
  },
  savingProviders: {
    type: Array as PropType<string[]>,
    default: () => [],
  },
  testingProviders: {
    type: Array as PropType<string[]>,
    default: () => [],
  },
  tm: {
    type: Function as PropType<
      (key: string, params?: Record<string, string | number>) => string
    >,
    required: true,
  },
  resolveSourceIcon: {
    type: Function as PropType<
      (source: ProviderSourceItem | null | undefined) => string
    >,
    required: true,
  },
  isMonochromeSourceIcon: {
    type: Function as PropType<
      (source: ProviderSourceItem | null | undefined) => boolean
    >,
    required: true,
  },
});

const emit = defineEmits([
  'update:modelSearch',
  'save',
  'fetch-models',
  'open-manual-model',
  'open-provider-edit',
  'toggle-provider-enable',
  'test-provider',
  'delete-provider',
  'add-model-provider',
]);

const modelSearchProxy = computed({
  get: () => props.modelSearch,
  set: (val) => void emit('update:modelSearch', normalizeTextInput(val)),
});
</script>

<style scoped src="@/styles/provider-config.css"></style>

<style scoped src="@/styles/config-form.css"></style>
