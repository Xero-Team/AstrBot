<script setup lang="ts">
import ConfigDocsLink from '@/components/shared/ConfigDocsLink.vue';
import ExtensionCard from '@/components/shared/ExtensionCard.vue';
import FloatingActionStack from '@/components/ui/FloatingActionStack.vue';
import { normalizeTextInput } from '@/utils/inputValue';
import { toRoutePluginIdParam } from '@/utils/marketPluginKey';
import type { InstalledPlugin } from '@/types/extensions';
import {
  readPinnedExtensions,
  writePinnedExtensions,
} from './extensionPreferenceStorage';
import { computed, ref, watch } from 'vue';

const props = defineProps({
  state: {
    type: Object,
    required: true,
  },
});

const {
  tm,
  router,
  activeTab,
  updatingAll,
  pluginSearch,
  filteredPlugins,
  sourceBindingDialog,
  selectedSourceBindingCandidate,
  reloadFailedPlugin,
  uninstallExtension,
  updateExtension,
  showUpdateAllConfirm,
  pluginOn,
  pluginOff,
  openExtensionConfig,
  showPluginInfo,
  reloadPlugin,
  viewReadme,
  viewChangelog,
  openInstallDialog,
  closePluginSourceBindingDialog,
  confirmPluginSourceBinding,
} = props.state;

const openPluginDetail = (extension: InstalledPlugin) => {
  if (!extension?.name || extension.failed) return;
  router.push({
    name: 'ExtensionDetails',
    params: { pluginId: toRoutePluginIdParam(extension.name) },
    hash: '#installed',
  });
};

const pinnedExtensionNames = ref(readPinnedExtensions());
const failedPlugins = computed(() =>
  filteredPlugins.value.filter(
    (extension: InstalledPlugin) => extension.failed,
  ),
);

const pinnedExtensionOrder = computed(() => {
  const order = new Map();
  pinnedExtensionNames.value.forEach((name, index) => {
    order.set(name, index);
  });
  return order;
});

const sortedInstalledPlugins = computed(() => {
  const order = pinnedExtensionOrder.value;
  // Plugins with an available update lead the grid, then the user's pins.
  return [...filteredPlugins.value].sort((a, b) => {
    const updateDiff = Number(!a?.has_update) - Number(!b?.has_update);
    if (updateDiff !== 0) {
      return updateDiff;
    }

    const aIndex = order.has(a?.name)
      ? order.get(a.name)
      : Number.POSITIVE_INFINITY;
    const bIndex = order.has(b?.name)
      ? order.get(b.name)
      : Number.POSITIVE_INFINITY;

    return aIndex === bIndex ? 0 : aIndex - bIndex;
  });
});

watch(
  pinnedExtensionNames,
  (names) => {
    writePinnedExtensions(names);
  },
  { deep: true },
);

const isPinnedExtension = (extension: InstalledPlugin) => {
  const name = extension?.name;
  return Boolean(name) && pinnedExtensionOrder.value.has(name);
};

const togglePinnedExtension = (extension: InstalledPlugin) => {
  const name = extension?.name;
  if (!name) return;

  const next = pinnedExtensionNames.value.filter((item) => item !== name);
  if (next.length === pinnedExtensionNames.value.length) {
    next.unshift(name);
  }
  pinnedExtensionNames.value = next;
};
</script>

<template>
  <div v-show="activeTab === 'installed'">
    <div class="page-header">
      <h2 class="page-header__title">
        {{ tm('titles.installedAstrBotPlugins') }}
        <ConfigDocsLink docs="use/plugin.html" />
      </h2>

      <div class="inline-control-row">
        <v-text-field
          :model-value="pluginSearch"
          density="compact"
          :label="tm('search.placeholder')"
          prepend-inner-icon="mdi-magnify"
          clearable
          variant="solo-filled"
          flat
          hide-details
          single-line
          class="control-search"
          @update:model-value="pluginSearch = normalizeTextInput($event)"
        >
        </v-text-field>
      </div>
    </div>

    <v-card
      v-if="failedPlugins.length > 0"
      class="mb-4"
      variant="tonal"
      color="warning"
    >
      <v-card-title class="d-flex align-center">
        <v-icon color="warning" class="mr-2">mdi-alert-circle</v-icon>
        {{ tm('failedPlugins.title', { count: failedPlugins.length }) }}
      </v-card-title>
      <v-card-text class="pt-0">
        <div class="text-body-2 mb-3">
          {{ tm('failedPlugins.hint') }}
        </div>
        <v-table density="compact">
          <thead>
            <tr>
              <th>{{ tm('failedPlugins.columns.plugin') }}</th>
              <th>{{ tm('failedPlugins.columns.error') }}</th>
              <th class="text-right">{{ tm('buttons.actions') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="plugin in failedPlugins" :key="plugin.root_dir_name">
              <td>
                <div class="font-weight-medium">
                  {{ plugin.display_name || plugin.name }}
                </div>
                <div class="text-caption text-medium-emphasis">
                  {{ plugin.root_dir_name }}
                </div>
              </td>
              <td class="failed-plugin-error-cell">
                <div
                  class="text-caption text-medium-emphasis truncate-two-lines"
                >
                  {{ plugin.error || tm('status.unknown') }}
                </div>
              </td>
              <td class="text-right">
                <v-btn
                  v-if="plugin.has_update"
                  size="small"
                  variant="tonal"
                  color="primary"
                  class="mr-2"
                  prepend-icon="mdi-update"
                  @click="
                    updateExtension(plugin.name, {
                      failedDirName: plugin.root_dir_name,
                    })
                  "
                >
                  {{ tm('buttons.update') }}
                </v-btn>
                <v-btn
                  size="small"
                  variant="tonal"
                  color="primary"
                  class="mr-2"
                  prepend-icon="mdi-refresh"
                  @click="reloadFailedPlugin(plugin.root_dir_name)"
                >
                  {{ tm('buttons.reload') }}
                </v-btn>
                <v-btn
                  size="small"
                  variant="tonal"
                  color="error"
                  prepend-icon="mdi-delete"
                  :disabled="plugin.reserved"
                  @click="
                    uninstallExtension(plugin.name, false, plugin.root_dir_name)
                  "
                >
                  {{ tm('buttons.uninstall') }}
                </v-btn>
              </td>
            </tr>
          </tbody>
        </v-table>
      </v-card-text>
    </v-card>

    <v-fade-transition hide-on-leave>
      <div>
        <v-row v-if="sortedInstalledPlugins.length === 0" class="text-center">
          <v-col cols="12" class="pa-2">
            <v-icon size="64" color="info" class="mb-4"
              >mdi-puzzle-outline</v-icon
            >
            <div class="text-title-medium mb-2">
              {{ tm('empty.noPlugins') }}
            </div>
            <div class="text-body-1 mb-4">
              {{ tm('empty.noPluginsDesc') }}
            </div>
          </v-col>
        </v-row>

        <v-row>
          <v-col
            v-for="extension in sortedInstalledPlugins"
            :key="
              extension.failed
                ? `failed:${extension.root_dir_name}`
                : extension.name
            "
            cols="12"
            md="6"
            class="pb-2"
          >
            <ExtensionCard
              :extension="extension"
              :is-pinned="isPinnedExtension(extension)"
              class="surface--extension"
              @click="openPluginDetail(extension)"
              @toggle-pin="togglePinnedExtension(extension)"
              @configure="openExtensionConfig(extension.name)"
              @uninstall="
                (ext, options) =>
                  uninstallExtension(
                    ext.name,
                    options,
                    ext.failed ? ext.root_dir_name : null,
                  )
              "
              @update="
                updateExtension(extension.name, {
                  failedDirName: extension.failed
                    ? extension.root_dir_name
                    : null,
                })
              "
              @reload="
                extension.failed
                  ? reloadFailedPlugin(extension.root_dir_name)
                  : reloadPlugin(extension.name)
              "
              @toggle-activation="
                extension.activated ? pluginOff(extension) : pluginOn(extension)
              "
              @view-handlers="showPluginInfo(extension)"
              @view-readme="viewReadme(extension)"
              @view-changelog="viewChangelog(extension)"
            >
            </ExtensionCard>
          </v-col>
        </v-row>
      </div>
    </v-fade-transition>

    <v-dialog v-model="sourceBindingDialog.show" max-width="680">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6 d-flex align-center">
          {{
            sourceBindingDialog.pendingUpdate
              ? tm('dialogs.sourceBinding.selectTitle')
              : tm('dialogs.sourceBinding.title')
          }}
        </v-card-title>
        <v-card-text>
          <div
            v-if="sourceBindingDialog.extension"
            class="text-body-2 text-medium-emphasis mb-3"
          >
            {{
              sourceBindingDialog.extension.display_name ||
              sourceBindingDialog.extension.name
            }}
          </div>

          <v-progress-linear
            v-if="sourceBindingDialog.loading"
            color="primary"
            indeterminate
          />

          <v-alert
            v-else-if="sourceBindingDialog.candidates.length === 0"
            type="info"
            variant="tonal"
            density="comfortable"
          >
            {{ tm('dialogs.sourceBinding.noCandidates') }}
          </v-alert>

          <v-radio-group
            v-else
            v-model="sourceBindingDialog.selectedKey"
            hide-details
          >
            <v-radio
              v-for="candidate in sourceBindingDialog.candidates"
              :key="candidate.key"
              :value="candidate.key"
              color="primary"
            >
              <template #label>
                <div class="py-2">
                  <div class="font-weight-medium">
                    {{ candidate.registry_name }}
                  </div>
                  <div class="text-caption text-medium-emphasis">
                    {{ candidate.repo }}
                  </div>
                </div>
              </template>
            </v-radio>
          </v-radio-group>
          <div
            v-if="selectedSourceBindingCandidate"
            class="text-caption text-medium-emphasis mt-2"
          >
            <div>
              {{ tm('dialogs.sourceBinding.installDestination') }}:
              {{
                selectedSourceBindingCandidate.download_url ||
                selectedSourceBindingCandidate.repo
              }}
            </div>
            <div v-if="selectedSourceBindingCandidate.version">
              {{ tm('table.headers.version') }}:
              {{ selectedSourceBindingCandidate.version }}
            </div>
          </div>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="closePluginSourceBindingDialog">
            {{ tm('buttons.cancel') }}
          </v-btn>
          <v-btn
            color="primary"
            variant="tonal"
            :loading="sourceBindingDialog.saving"
            :disabled="
              sourceBindingDialog.loading ||
              sourceBindingDialog.candidates.length === 0 ||
              !sourceBindingDialog.selectedKey
            "
            @click="confirmPluginSourceBinding"
          >
            {{
              sourceBindingDialog.pendingUpdate
                ? tm('dialogs.sourceBinding.confirmAndContinue')
                : tm('dialogs.sourceBinding.confirm')
            }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <FloatingActionStack :label="tm('buttons.actions')">
      <v-tooltip :text="tm('market.installPlugin')" location="left">
        <template #activator="{ props: installTooltipProps }">
          <v-btn
            v-bind="installTooltipProps"
            :aria-label="tm('market.installPlugin')"
            color="primary"
            icon="mdi-plus"
            variant="elevated"
            @click="openInstallDialog"
          />
        </template>
      </v-tooltip>

      <v-tooltip :text="tm('buttons.updateAll')" location="left">
        <template #activator="{ props: updateTooltipProps }">
          <v-btn
            v-bind="updateTooltipProps"
            :aria-label="tm('buttons.updateAll')"
            color="secondary"
            icon="mdi-update"
            variant="elevated"
            :loading="updatingAll"
            @click="showUpdateAllConfirm"
          />
        </template>
      </v-tooltip>
    </FloatingActionStack>
  </div>
</template>

<style scoped>
.failed-plugin-error-cell {
  max-width: 520px;
}
</style>
