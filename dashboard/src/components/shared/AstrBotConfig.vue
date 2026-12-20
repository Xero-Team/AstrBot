<script setup lang="ts">
import { LazyMonacoEditor as VueMonacoEditor } from './LazyMonacoEditor';
import { ref, computed, watch } from 'vue';
import ConfigItemRenderer from './ConfigItemRenderer.vue';
import ConfigDefaultReset from './ConfigDefaultReset.vue';
import TemplateListEditor from './TemplateListEditor.vue';
import { useI18n, useModuleI18n } from '@/i18n/composables';
import { useConfigTextResolver } from '@/composables/useConfigTextResolver';
import { useToast } from '@/utils/toast';
import {
  FOLD_STATE_PREFIX,
  readFoldState,
  writeFoldState,
} from '@/utils/configFoldState';
import { providerApi } from '@/api/v1';

const props = defineProps({
  metadata: {
    type: Object,
    required: true,
  },
  iterable: {
    type: Object,
    required: true,
  },
  metadataKey: {
    type: String,
    required: true,
  },
  pluginName: {
    type: String,
    default: '',
  },
  pluginI18n: {
    type: Object,
    default: () => ({}),
  },
  pathPrefix: {
    type: String,
    default: '',
  },
  isEditing: {
    type: Boolean,
    default: false,
  },
  enableDefaultReset: {
    type: Boolean,
    default: false,
  },
  fieldLinks: {
    type: Object,
    default: () => ({}),
  },
  // Opt-in: only the plugin config editor turns group folding on. Provider and
  // platform editors share this component and keep their flat rendering.
  foldable: {
    type: Boolean,
    default: false,
  },
  // The plugin config dialog already names the config in its title, so the root
  // section header (which only repeats that name) is suppressed there.
  showSectionHeader: {
    type: Boolean,
    default: true,
  },
});

const { t } = useI18n();
const { getRaw } = useModuleI18n('features/config-metadata');
const { translateIfKey, resolveConfigText } = useConfigTextResolver(props);
const currentConfigPath = computed(() => props.pathPrefix || props.metadataKey);

interface ConfigItemMeta {
  type?: string;
  hint?: string;
  description?: string;
  collapsed?: boolean;
  condition?: Record<string, unknown>;
  invisible?: boolean;
  obvious_hint?: boolean;
  templates?: Record<string, unknown>;
  editor_mode?: unknown;
  editor_theme?: string;
  editor_language?: string;
  [key: string]: unknown;
}

const metadataMeta = computed<ConfigItemMeta | undefined>(
  () =>
    (props.metadata?.[props.metadataKey] as ConfigItemMeta | undefined) ??
    undefined,
);

const filteredIterable = computed(() => {
  if (!props.iterable) return {};
  const { hint, ...rest } = props.iterable;
  return rest;
});

const providerHint = computed(() => {
  const hint = props.iterable?.hint;
  if (typeof hint !== 'string' || !hint) return '';

  if (
    hint === 'provider_group.provider.openai_embedding.hint' ||
    hint === 'provider_group.provider.gemini_embedding.hint'
  ) {
    return '';
  }

  return hint;
});

const getItemHint = (itemKey: string, itemMeta?: ConfigItemMeta): string => {
  if (itemMeta?.hint) return itemMeta.hint;

  if (itemKey !== 'embedding_api_base') return '';

  const providerType = props.iterable?.type;
  if (providerType === 'openai_embedding') {
    return getRaw('provider_group.provider.openai_embedding.hint')
      ? 'provider_group.provider.openai_embedding.hint'
      : '';
  }
  if (providerType === 'gemini_embedding') {
    return getRaw('provider_group.provider.gemini_embedding.hint')
      ? 'provider_group.provider.gemini_embedding.hint'
      : '';
  }

  return '';
};

const dialog = ref(false);
const currentEditingKey = ref('');
const currentEditingLanguage = ref('json');
const currentEditingTheme = ref('vs-light');
let currentEditingKeyIterable: Record<string, string> = {};
const loadingEmbeddingDim = ref(false);

function openEditorDialog(
  key: string,
  value: Record<string, string>,
  theme?: string,
  language?: string,
) {
  currentEditingKey.value = key;
  currentEditingLanguage.value = language || 'json';
  currentEditingTheme.value = theme || 'vs-light';
  currentEditingKeyIterable = value;
  dialog.value = true;
}

function saveEditedContent() {
  dialog.value = false;
}

async function getEmbeddingDimensions(providerConfig: Record<string, unknown>) {
  if (loadingEmbeddingDim.value) return;

  loadingEmbeddingDim.value = true;
  try {
    const providerId = String(providerConfig?.id || '');
    if (!providerId) {
      useToast().error('缺少提供商 ID');
      return;
    }
    const response = await providerApi.embeddingDimension(
      providerId,
      providerConfig,
    );

    if (
      response.data.status !== 'error' &&
      response.data.data?.embedding_dimensions
    ) {
      providerConfig.embedding_dimensions =
        response.data.data.embedding_dimensions;
      useToast().success(
        `获取成功: ${response.data.data.embedding_dimensions}`,
      );
    } else {
      useToast().error(response.data.message as string);
    }
  } catch {
    useToast().error('获取嵌入维度失败');
  } finally {
    loadingEmbeddingDim.value = false;
  }
}

function getValueBySelector(
  obj: Record<string, unknown>,
  selector: string,
): unknown {
  const keys = selector.split('.');
  let current: unknown = obj;
  for (const key of keys) {
    if (current && typeof current === 'object' && key in current) {
      current = (current as Record<string, unknown>)[key];
    } else {
      return undefined;
    }
  }
  return current;
}

function shouldShowItem(
  itemMeta: ConfigItemMeta | undefined,
  _itemKey: string,
): boolean {
  if (!itemMeta?.condition) {
    return true;
  }
  for (const [conditionKey, expectedValue] of Object.entries(
    itemMeta.condition,
  )) {
    const actualValue = getValueBySelector(props.iterable, conditionKey);
    if (actualValue !== expectedValue) {
      return false;
    }
  }
  return true;
}

function getItemPath(key: string): string {
  return props.pathPrefix ? `${props.pathPrefix}.${key}` : key;
}

function hasVisibleItemsAfter(
  items: Record<string, unknown>,
  currentIndex: number,
): boolean {
  const itemEntries = Object.entries(items);

  // 检查当前索引之后是否还有可见的配置项
  for (let i = currentIndex + 1; i < itemEntries.length; i++) {
    const [itemKey, _itemValue] = itemEntries[i];
    const itemMeta = props.metadata[props.metadataKey].items[itemKey];
    if (!itemMeta?.invisible && shouldShowItem(itemMeta, itemKey)) {
      return true;
    }
  }

  return false;
}

// Object groups are foldable only when the caller opts in via `foldable` (the plugin
// config editor); provider and platform editors keep their flat rendering. The root
// config object never folds, so the dialog title keeps behaving as before. The schema's
// `collapsed: true` only decides the initial state, and toggling is remembered for
// this page instance only, so reopening the page follows the schema.
const isFoldable = computed(
  () =>
    props.foldable &&
    Boolean(props.pathPrefix) &&
    metadataMeta.value?.type === 'object',
);
const foldStateKey = computed(
  () => `${FOLD_STATE_PREFIX}${props.pluginName}:${currentConfigPath.value}`,
);

// The schema default only seeds the state; a remembered toggle always wins.
const isFolded = ref(
  readFoldState(foldStateKey.value) ?? metadataMeta.value?.collapsed === true,
);
// A hidden header leaves no control to expand the body, so suppression must also
// force the body visible.
const isSectionCollapsed = computed(
  () => props.showSectionHeader && isFoldable.value && isFolded.value,
);

// This instance is reused when another config is rendered (switching providers, platforms
// or plugins) and when a reloaded plugin ships a new schema, so both the group identity
// and its declared default have to re-seed the state.
watch(
  () =>
    [foldStateKey.value, metadataMeta.value?.collapsed === true] as [
      string,
      boolean,
    ],
  ([key, collapsed]) => {
    isFolded.value = readFoldState(key) ?? collapsed;
  },
);

function toggleSection() {
  if (!isFoldable.value) {
    return;
  }
  isFolded.value = !isFolded.value;
  writeFoldState(foldStateKey.value, isFolded.value);
}
</script>

<template>
  <div class="astrbot-config-root">
    <div
      v-if="
        showSectionHeader &&
        iterable &&
        metadata[metadataKey]?.type === 'object'
      "
      class="config-section"
      :class="{ 'config-section--folded': isSectionCollapsed }"
    >
      <div
        class="config-section-head"
        :class="{ 'config-section-head--foldable': isFoldable }"
        :role="isFoldable ? 'button' : undefined"
        :tabindex="isFoldable ? 0 : undefined"
        :aria-expanded="isFoldable ? !isSectionCollapsed : undefined"
        :title="
          isFoldable
            ? isSectionCollapsed
              ? t('core.common.expand')
              : t('core.common.collapse')
            : undefined
        "
        @click="toggleSection"
        @keydown.enter.prevent="toggleSection"
        @keydown.space.prevent="toggleSection"
      >
        <v-icon
          v-if="isFoldable"
          size="18"
          class="config-section-head__chevron"
        >
          {{ isSectionCollapsed ? 'mdi-chevron-right' : 'mdi-chevron-down' }}
        </v-icon>
        <div class="config-section-head__text">
          <v-list-item-title class="config-title">
            {{
              resolveConfigText(
                currentConfigPath,
                'description',
                metadata[metadataKey]?.description,
              )
            }}
            <span class="metadata-key">({{ metadataKey }})</span>
          </v-list-item-title>
          <v-list-item-subtitle class="config-hint">
            <span
              v-if="
                metadata[metadataKey]?.obvious_hint &&
                metadata[metadataKey]?.hint
              "
              class="important-hint"
              >‼️</span
            >
            {{
              resolveConfigText(
                currentConfigPath,
                'hint',
                metadata[metadataKey]?.hint,
              )
            }}
          </v-list-item-subtitle>
        </div>
      </div>
    </div>

    <v-expand-transition>
      <v-card-text v-show="!isSectionCollapsed" class="px-0 py-1">
        <!-- Object Type Configuration -->
        <div
          v-if="
            metadata[metadataKey]?.type === 'object' ||
            metadata[metadataKey]?.config_template
          "
          class="object-config"
        >
          <!-- Provider-level hint -->
          <v-alert
            v-if="providerHint"
            type="info"
            variant="tonal"
            class="mb-4"
            border="start"
            density="compact"
          >
            {{ translateIfKey(providerHint) }}
          </v-alert>

          <div
            v-for="(val, key, index) in filteredIterable"
            :key="key"
            class="config-item"
          >
            <!-- Nested Object -->
            <div
              v-if="metadata[metadataKey].items[key]?.type === 'object'"
              class="nested-object"
            >
              <div
                v-if="
                  metadata[metadataKey].items[key] &&
                  !metadata[metadataKey].items[key]?.invisible &&
                  shouldShowItem(metadata[metadataKey].items[key], key)
                "
                class="nested-container"
              >
                <ConfigDefaultReset
                  :model-value="iterable[key]"
                  :item-meta="metadata[metadataKey].items[key]"
                  :enabled="enableDefaultReset"
                  @reset="iterable[key] = $event"
                >
                  <v-expand-transition>
                    <AstrBotConfig
                      :metadata="metadata[metadataKey].items"
                      :iterable="iterable[key]"
                      :metadata-key="key"
                      :plugin-name="pluginName"
                      :plugin-i18n="pluginI18n"
                      :path-prefix="getItemPath(key)"
                      :enable-default-reset="enableDefaultReset"
                      :foldable="foldable"
                    >
                    </AstrBotConfig>
                  </v-expand-transition>
                </ConfigDefaultReset>
              </div>
            </div>

            <!-- Template List -->
            <div
              v-else-if="
                metadata[metadataKey].items[key]?.type === 'template_list'
              "
              class="nested-object w-100"
            >
              <div
                v-if="
                  !metadata[metadataKey].items[key]?.invisible &&
                  shouldShowItem(metadata[metadataKey].items[key], key)
                "
                class="nested-container"
              >
                <div class="config-section mb-2">
                  <v-list-item-title class="config-title">
                    <span v-if="metadata[metadataKey].items[key]?.description">
                      {{
                        resolveConfigText(
                          getItemPath(key),
                          'description',
                          metadata[metadataKey].items[key]?.description,
                        )
                      }}
                      <span class="property-key">({{ key }})</span>
                    </span>
                    <span v-else>{{ key }}</span>
                  </v-list-item-title>
                  <v-list-item-subtitle class="config-hint">
                    <span
                      v-if="
                        metadata[metadataKey].items[key]?.obvious_hint &&
                        metadata[metadataKey].items[key]?.hint
                      "
                      class="important-hint"
                      >‼️</span
                    >
                    {{
                      resolveConfigText(
                        getItemPath(key),
                        'hint',
                        metadata[metadataKey].items[key]?.hint,
                      )
                    }}
                  </v-list-item-subtitle>
                </div>
                <ConfigDefaultReset
                  :model-value="iterable[key]"
                  :item-meta="metadata[metadataKey].items[key]"
                  :enabled="enableDefaultReset"
                  @reset="iterable[key] = $event"
                >
                  <TemplateListEditor
                    v-model="iterable[key]"
                    :templates="
                      metadata[metadataKey].items[key]?.templates || {}
                    "
                    :plugin-name="pluginName"
                    :plugin-i18n="pluginI18n"
                    :config-path="getItemPath(key)"
                    class="config-field"
                  />
                </ConfigDefaultReset>
              </div>
            </div>

            <!-- Regular Property -->
            <template v-else>
              <v-row
                v-if="
                  !metadata[metadataKey].items[key]?.invisible &&
                  shouldShowItem(metadata[metadataKey].items[key], key)
                "
                class="config-row"
              >
                <v-col cols="12" sm="6" class="property-info">
                  <v-list-item density="compact">
                    <v-list-item-title class="property-name">
                      <span
                        v-if="metadata[metadataKey].items[key]?.description"
                      >
                        {{
                          resolveConfigText(
                            getItemPath(key),
                            'description',
                            metadata[metadataKey].items[key]?.description,
                          )
                        }}
                        <span class="property-key">({{ key }})</span>
                      </span>
                      <span v-else>{{ key }}</span>
                    </v-list-item-title>

                    <v-list-item-subtitle class="property-hint">
                      <span
                        :class="{
                          'property-hint__content--linked': fieldLinks[key],
                        }"
                      >
                        <span
                          v-if="
                            metadata[metadataKey].items[key]?.obvious_hint &&
                            getItemHint(key, metadata[metadataKey].items[key])
                          "
                          class="important-hint"
                          >‼️</span
                        >
                        <span>{{
                          resolveConfigText(
                            getItemPath(key),
                            'hint',
                            getItemHint(key, metadata[metadataKey].items[key]),
                          )
                        }}</span>
                        <a
                          v-if="fieldLinks[key]"
                          class="property-link"
                          :href="fieldLinks[key].href"
                          target="_blank"
                          rel="noopener noreferrer"
                          @click.stop
                          >{{ fieldLinks[key].label }}</a
                        >
                      </span>
                    </v-list-item-subtitle>
                  </v-list-item>
                </v-col>

                <v-col cols="12" sm="6" class="config-input">
                  <ConfigDefaultReset
                    :model-value="iterable[key]"
                    :item-meta="metadata[metadataKey].items[key]"
                    :enabled="enableDefaultReset"
                    @reset="iterable[key] = $event"
                  >
                    <ConfigItemRenderer
                      v-model="iterable[key]"
                      :item-meta="metadata[metadataKey].items[key] || null"
                      :plugin-name="pluginName"
                      :plugin-i18n="pluginI18n"
                      :config-key="getItemPath(key)"
                      :loading="loadingEmbeddingDim"
                      :show-fullscreen-btn="
                        !!metadata[metadataKey].items[key]?.editor_mode
                      "
                      @get-embedding-dim="getEmbeddingDimensions(iterable)"
                      @open-fullscreen="
                        openEditorDialog(
                          key,
                          iterable,
                          metadata[metadataKey].items[key]?.editor_theme,
                          metadata[metadataKey].items[key]?.editor_language,
                        )
                      "
                    />
                  </ConfigDefaultReset>
                </v-col>
              </v-row>

              <v-divider
                v-if="
                  hasVisibleItemsAfter(filteredIterable, index) &&
                  !metadata[metadataKey].items[key]?.invisible &&
                  shouldShowItem(metadata[metadataKey].items[key], key)
                "
                class="config-divider"
              ></v-divider>
            </template>
          </div>
        </div>

        <!-- Simple Value Configuration -->
        <div v-else class="simple-config">
          <v-row class="config-row">
            <v-col cols="12" sm="7" class="property-info">
              <v-list-item density="compact">
                <v-list-item-title class="property-name">
                  {{
                    resolveConfigText(
                      getItemPath(metadataKey),
                      'description',
                      metadata[metadataKey]?.description,
                    )
                  }}
                  <span class="property-key">({{ metadataKey }})</span>
                </v-list-item-title>

                <v-list-item-subtitle class="property-hint">
                  <span
                    v-if="
                      metadata[metadataKey]?.obvious_hint &&
                      metadata[metadataKey]?.hint
                    "
                    class="important-hint"
                    >‼️</span
                  >
                  {{
                    resolveConfigText(
                      getItemPath(metadataKey),
                      'hint',
                      metadata[metadataKey]?.hint,
                    )
                  }}
                </v-list-item-subtitle>
              </v-list-item>
            </v-col>

            <v-col cols="12" sm="5" class="config-input">
              <ConfigDefaultReset
                :model-value="iterable[metadataKey]"
                :item-meta="metadata[metadataKey]"
                :enabled="enableDefaultReset"
                @reset="iterable[metadataKey] = $event"
              >
                <TemplateListEditor
                  v-if="
                    metadata[metadataKey]?.type === 'template_list' &&
                    !metadata[metadataKey]?.invisible
                  "
                  v-model="iterable[metadataKey]"
                  :templates="metadata[metadataKey]?.templates || {}"
                  :plugin-name="pluginName"
                  :plugin-i18n="pluginI18n"
                  :config-path="getItemPath(metadataKey)"
                  class="config-field"
                />
                <ConfigItemRenderer
                  v-else
                  v-model="iterable[metadataKey]"
                  :item-meta="metadata[metadataKey]"
                  :plugin-name="pluginName"
                  :plugin-i18n="pluginI18n"
                  :config-key="getItemPath(metadataKey)"
                />
              </ConfigDefaultReset>
            </v-col>
          </v-row>

          <v-divider class="my-2 config-divider"></v-divider>
        </div>
      </v-card-text>
    </v-expand-transition>

    <!-- Full Screen Editor Dialog -->
    <v-dialog
      v-model="dialog"
      fullscreen
      transition="dialog-bottom-transition"
      scrollable
      :aria-label="t('core.common.editor.editingTitle')"
    >
      <v-card>
        <v-toolbar color="primary">
          <v-btn
            icon
            :aria-label="t('core.common.close')"
            @click="dialog = false"
          >
            <v-icon>mdi-close</v-icon>
          </v-btn>
          <v-toolbar-title
            >{{ t('core.common.editor.editingTitle') }} -
            {{ currentEditingKey }}</v-toolbar-title
          >
          <v-spacer></v-spacer>
          <v-toolbar-items>
            <v-btn variant="text" @click="saveEditedContent">{{
              t('core.common.save')
            }}</v-btn>
          </v-toolbar-items>
        </v-toolbar>
        <v-card-text class="pa-0">
          <VueMonacoEditor
            v-model:value="currentEditingKeyIterable[currentEditingKey]"
            :theme="currentEditingTheme"
            :language="currentEditingLanguage"
            class="config-fullscreen-editor"
          >
          </VueMonacoEditor>
        </v-card-text>
      </v-card>
    </v-dialog>
  </div>
</template>

<style lang="scss" scoped>
@use './config-editor' as config-editor;

@include config-editor.config-editor-shared;

.config-fullscreen-editor {
  height: calc(100dvh - 64px);
}

.config-section {
  margin-bottom: 12px;
  transition: margin-bottom 0.3s cubic-bezier(0.4, 0, 0.2, 1);
}

.config-section-head {
  display: flex;
  align-items: flex-start;
  gap: 4px;
}

/* The hover highlight is painted by a pseudo-element, so the header keeps its natural
   layout. The block reaches into the padding of its container, which publishes it as
   --config-group-inset, and follows the container's inner corner radius published as
   --config-group-radius, so the clipped edge and the rounded corners never leave a
   hairline. */
.config-section-head--foldable {
  position: relative;
  isolation: isolate;
  cursor: pointer;
  user-select: none;
}

.config-section-head--foldable::before {
  content: '';
  position: absolute;
  z-index: -1;
  /* The same block in both states: it starts at the container padding and ends a few px
     past it, which is the empty space above the first row of an expanded group. */
  inset: calc(-1 * var(--config-group-inset, 0px))
    calc(-1 * var(--config-group-inset, 0px))
    calc(-1 * (var(--config-group-inset, 0px) + 4px));
  border-radius: var(--config-group-radius, 0px) var(--config-group-radius, 0px)
    0 0;
  background-color: transparent;
  pointer-events: none;
  transition: background-color 0.2s ease;
}

.config-section-head--foldable:hover::before {
  background-color: rgba(var(--v-theme-on-surface), 0.045);
}

/* A folded group has no body, so its wrapper must not leave a strip below it. */
.config-section--folded {
  margin-bottom: 0;
}

/* A folded group has no body, so the container clips the block's overshoot and rounds its
   corners instead of the block doing it itself. */
.config-section--folded .config-section-head--foldable::before {
  border-radius: 0;
}

.config-section-head--foldable:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
}

.config-section-head__chevron {
  margin-top: 4px;
  color: var(--v-theme-on-surface-variant);
  flex-shrink: 0;
}

.config-section-head__text {
  flex: 1;
  min-width: 0;
}

.nested-container {
  /* Publish the padding so nested fold headers can make their hover highlight reach
     the border, and clip that highlight to the rounded corners. */
  --config-group-inset: 12px;
  /* Inner radius: the 8px outer radius minus the 1px border. */
  --config-group-radius: 7px;
  overflow: hidden;
}

.config-title {
  font-weight: 600;
  font-size: 1rem;
  color: var(--v-theme-on-surface);
}

.config-hint {
  font-size: 0.75rem;
  color: var(--v-theme-on-surface-variant);
  margin-top: 2px;
}

.metadata-key,
.property-key {
  font-size: 0.85em;
  opacity: 0.7;
  font-weight: normal;
  display: none;
}

.config-item {
  margin-bottom: 2px;
}

.config-row {
  margin: 0;
  align-items: center;
  padding: 4px 8px;
  border-radius: 4px;
}

.property-name {
  font-size: 0.875rem;
  font-weight: 600;
  color: var(--v-theme-on-surface);
}

.property-link {
  color: rgb(var(--v-theme-primary));
  font-size: 0.75rem;
  font-weight: 500;
  text-decoration: none;
  white-space: nowrap;
}

.property-link:hover {
  text-decoration: underline;
}

.property-hint__content--linked {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  white-space: nowrap;
}

.config-divider {
  border-color: rgba(0, 0, 0, 0.05);
  margin: 0px 16px;
}

@media (max-width: 600px) {
  .nested-object {
    padding-left: 8px;
  }

  .config-row {
    padding: 8px 0;
  }

  .property-info {
    padding: 4px 4px;
  }

  .property-info :deep(.v-list-item) {
    padding-inline: 0;
  }

  .type-indicator,
  .config-input {
    padding: 4px;
  }

  .config-divider {
    display: none;
  }
}
</style>
