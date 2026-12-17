<script setup lang="ts">
import MarketPluginCard from '@/components/extension/MarketPluginCard.vue';
import FloatingActionStack from '@/components/ui/FloatingActionStack.vue';
import PluginSortControl from '@/components/extension/PluginSortControl.vue';
import defaultPluginIcon from '/favicon.svg';
import { computed, ref, watch } from 'vue';
import { normalizeTextInput } from '@/utils/inputValue';
import type { PluginMarketItem, PluginSourceItem } from '@/types/extensions';
import {
  getMarketPluginId,
  toRoutePluginIdParam,
} from '@/utils/marketPluginKey';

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
  pluginMarketData,
  loading_,
  currentPage,
  customSources,
  selectedSource,
  showPluginFullName,
  marketSearch,
  refreshingMarket,
  sortBy,
  sortOrder,
  marketCategoryFilter,
  marketCategoryItems,
  randomPlugins,
  refreshRandomPlugins,
  totalPages,
  paginatedPlugins,
  openInstallDialog,
  handleInstallPlugin,
  openSourceManagerDialog,
  refreshPluginMarket,
} = props.state;

const currentSourceName = computed(() => {
  if (!selectedSource.value) {
    return tm('market.defaultSource');
  }
  const matched = customSources.value.find(
    (s: PluginSourceItem) => s.url === selectedSource.value,
  );
  return matched?.name || tm('market.defaultSource');
});

const marketSortItems = computed(() => [
  { title: tm('sort.default'), value: 'default' },
  { title: tm('sort.stars'), value: 'stars' },
  { title: tm('sort.downloads'), value: 'downloads' },
  { title: tm('sort.author'), value: 'author' },
  { title: tm('sort.updated'), value: 'updated' },
]);

// One scrollable chip row at every width; a toggle expands it into wrapped rows
// when the categories do not fit on a single line.
const hasCategories = computed(() => marketCategoryItems.value.length > 0);

const categoryChipsExpanded = ref(false);
const categoryChipsOverflow = ref(false);
const chipsRowEl = ref<HTMLElement | null>(null);

const measureCategoryChips = () => {
  const el = chipsRowEl.value;
  if (!el) {
    categoryChipsOverflow.value = false;
    return;
  }
  // Only the collapsed row can overflow; keep the toggle visible while expanded.
  if (categoryChipsExpanded.value) return;
  // Use the full row width so the toggle's own width cannot keep it visible.
  categoryChipsOverflow.value =
    el.scrollWidth > (el.parentElement?.clientWidth ?? 0);
};

const chipsToggleVisible = computed(
  () => categoryChipsOverflow.value || categoryChipsExpanded.value,
);

// The chip row hides its scrollbar, so a vertical wheel over it scrolls the row
// horizontally. While the row can scroll it also swallows the wheel, so reaching
// the end does not suddenly scroll the whole page; moving the pointer away gives
// the wheel back to the page.
const onCategoryChipsWheel = (event: WheelEvent) => {
  const el = chipsRowEl.value;
  if (!el || categoryChipsExpanded.value) return;
  const maxScroll = el.scrollWidth - el.clientWidth;
  if (maxScroll <= 0) return;
  if (Math.abs(event.deltaX) >= Math.abs(event.deltaY)) return;

  const delta = event.deltaMode === 1 ? event.deltaY * 16 : event.deltaY;
  el.scrollLeft = Math.max(0, Math.min(maxScroll, el.scrollLeft + delta));
  event.preventDefault();
};

watch(selectedSource, () => {
  categoryChipsExpanded.value = false;
});

watch(
  [marketCategoryItems, activeTab, categoryChipsExpanded],
  measureCategoryChips,
  { flush: 'post' },
);

watch(chipsRowEl, (el, _previous, onCleanup) => {
  if (!el) return;
  const observer = new ResizeObserver(measureCategoryChips);
  observer.observe(el);
  onCleanup(() => {
    observer.disconnect();
  });
});

const openMarketPluginDetail = (plugin: PluginMarketItem) => {
  const pluginId = getMarketPluginId(plugin);
  if (!pluginId) return;
  router.push({
    name: 'ExtensionDetails',
    params: { pluginId: toRoutePluginIdParam(pluginId) },
    hash: '#market',
  });
};
</script>

<template>
  <div v-show="activeTab === 'market'">
    <div class="market-page-header page-header">
      <div class="market-page-header__title-row">
        <h2 class="page-header__title">{{ tm('tabs.market') }}</h2>

        <v-tooltip location="top" :text="tm('market.sourceManagement')">
          <template #activator="{ props: activatorProps }">
            <v-btn
              v-bind="activatorProps"
              variant="tonal"
              rounded="md"
              color="primary"
              class="market-source-button"
              @click="openSourceManagerDialog"
            >
              <v-icon size="18" class="mr-1">mdi-source-branch</v-icon>
              <span class="market-source-name text-truncate">
                {{ currentSourceName }}
              </span>
            </v-btn>
          </template>
        </v-tooltip>

        <v-tooltip location="top" :text="tm('market.refresh')">
          <template #activator="{ props: refreshProps }">
            <v-btn
              v-bind="refreshProps"
              icon
              variant="text"
              size="small"
              :loading="loading_ || refreshingMarket"
              :disabled="loading_ || refreshingMarket"
              :aria-label="tm('market.refresh')"
              @click="refreshPluginMarket"
            >
              <v-icon>mdi-refresh</v-icon>
            </v-btn>
          </template>
        </v-tooltip>
      </div>

      <v-text-field
        :model-value="marketSearch"
        class="market-search control-search"
        density="compact"
        :label="tm('search.marketPlaceholder')"
        prepend-inner-icon="mdi-magnify"
        clearable
        variant="solo-filled"
        flat
        hide-details
        single-line
        @update:model-value="marketSearch = normalizeTextInput($event)"
      >
      </v-text-field>

      <div class="market-safety-note">
        <v-icon size="16" class="mr-1">mdi-alert-outline</v-icon>
        <span>{{ tm('market.sourceSafetyWarning') }}</span>
      </div>
    </div>

    <div class="mt-4">
      <div class="market-category-row">
        <div
          v-if="hasCategories"
          class="market-category-chips"
          :class="{ 'is-expanded': categoryChipsExpanded }"
        >
          <div
            id="market-category-filters"
            ref="chipsRowEl"
            class="market-category-chips-scroll"
            role="group"
            :aria-label="tm('market.category')"
            @wheel="onCategoryChipsWheel"
          >
            <button
              v-for="item in marketCategoryItems"
              :key="item.value"
              type="button"
              class="market-category-chip"
              :class="{ 'is-active': marketCategoryFilter === item.value }"
              :aria-pressed="marketCategoryFilter === item.value"
              @click="marketCategoryFilter = item.value"
            >
              {{ item.label }}
              <span class="market-category-chip-count">{{ item.count }}</span>
            </button>
          </div>
          <v-btn
            v-if="chipsToggleVisible"
            icon
            size="x-small"
            variant="text"
            class="market-category-chips-toggle"
            aria-controls="market-category-filters"
            :aria-expanded="categoryChipsExpanded"
            :aria-label="
              categoryChipsExpanded
                ? tm('market.collapseCategories')
                : tm('market.expandCategories')
            "
            @click="categoryChipsExpanded = !categoryChipsExpanded"
          >
            <v-icon size="18">
              {{
                categoryChipsExpanded ? 'mdi-chevron-up' : 'mdi-chevron-down'
              }}
            </v-icon>
          </v-btn>
        </div>

        <div class="market-category-row-sort">
          <PluginSortControl
            class="market-sort-control"
            v-model="sortBy"
            :items="marketSortItems"
            :label="tm('sort.by')"
            :order="sortOrder"
            :ascending-label="tm('sort.ascending')"
            :descending-label="tm('sort.descending')"
            :show-order="sortBy !== 'default'"
            @update:order="sortOrder = $event"
          />
        </div>
      </div>

      <v-row class="market-plugin-grid" density="comfortable">
        <v-col
          v-for="plugin in paginatedPlugins"
          :key="getMarketPluginId(plugin) || plugin.name"
          cols="12"
          md="6"
          lg="4"
          class="pb-2"
        >
          <MarketPluginCard
            :plugin="plugin"
            :default-plugin-icon="defaultPluginIcon"
            :show-plugin-full-name="showPluginFullName"
            @install="handleInstallPlugin"
            @open="openMarketPluginDetail"
          />
        </v-col>
      </v-row>

      <div v-if="totalPages > 1" class="d-flex justify-center mt-4">
        <v-pagination
          v-model="currentPage"
          :length="totalPages"
          :total-visible="7"
          size="small"
        ></v-pagination>
      </div>

      <v-expand-transition>
        <div v-if="randomPlugins.length > 0">
          <div class="market-section-header mt-4 mb-2">
            <h2 class="page-section-title">
              {{ tm('market.randomPlugins') }}
            </h2>
            <v-btn
              color="primary"
              variant="tonal"
              prepend-icon="mdi-shuffle-variant"
              :disabled="pluginMarketData.length === 0"
              @click="refreshRandomPlugins"
            >
              {{ tm('buttons.reshuffle') }}
            </v-btn>
          </div>

          <v-row class="mb-6" density="comfortable">
            <v-col
              v-for="plugin in randomPlugins"
              :key="getMarketPluginId(plugin) || plugin.name"
              cols="12"
              lg="4"
              class="pb-2"
            >
              <MarketPluginCard
                :plugin="plugin"
                :default-plugin-icon="defaultPluginIcon"
                :show-plugin-full-name="showPluginFullName"
                @install="handleInstallPlugin"
                @open="openMarketPluginDetail"
              />
            </v-col>
          </v-row>
        </div>
      </v-expand-transition>
    </div>

    <FloatingActionStack :label="tm('market.installPlugin')">
      <v-tooltip :text="tm('market.installPlugin')" location="left">
        <template #activator="{ props: tooltipProps }">
          <v-btn
            v-bind="tooltipProps"
            :aria-label="tm('market.installPlugin')"
            color="primary"
            icon="mdi-plus"
            variant="elevated"
            @click="openInstallDialog"
          />
        </template>
      </v-tooltip>
    </FloatingActionStack>
  </div>
</template>

<style scoped>
.market-page-header {
  align-items: flex-start;
}

.market-page-header__title-row {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.market-source-button {
  max-width: 260px;
}

.market-source-name {
  max-width: 180px;
}

.market-safety-note {
  display: flex;
  align-items: center;
  gap: 4px;
  margin-top: 8px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 13px;
  line-height: 18px;
}

.market-section-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.market-plugin-grid {
  min-height: 416px;
}

.market-sort-control {
  flex-wrap: wrap;
}

.market-category-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}

.market-category-row-sort {
  flex: 0 0 auto;
  margin-left: auto;
}

.market-category-chips {
  flex: 1 1 auto;
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.market-category-chips-scroll {
  flex: 1 1 auto;
  display: flex;
  gap: 6px;
  min-width: 0;
  overflow-x: auto;
  /* Pointer scrolling works through the wheel handler, so no scrollbar. */
  scrollbar-width: none;
  -ms-overflow-style: none;
}

.market-category-chips-scroll::-webkit-scrollbar {
  display: none;
}

.market-category-chips.is-expanded .market-category-chips-scroll {
  flex-wrap: wrap;
  overflow: visible;
}

.market-category-chips.is-expanded .market-category-chip {
  max-width: 100%;
  white-space: normal;
  overflow-wrap: anywhere;
}

.market-category-chip {
  flex: 0 0 auto;
  padding: 4px 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.16);
  border-radius: 999px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.75);
  font-size: 0.8125rem;
  white-space: nowrap;
  cursor: pointer;
}

.market-category-chip:hover {
  background: rgba(var(--v-theme-on-surface), 0.05);
}

.market-category-chip:focus-visible {
  outline: 2px solid rgb(var(--v-theme-on-surface));
  outline-offset: -2px;
}

.market-category-chip.is-active {
  border-color: rgb(var(--v-theme-primary));
  background: rgb(var(--v-theme-primary));
  color: rgb(var(--v-theme-on-primary));
  font-weight: 600;
}

.market-category-chip-count {
  margin-left: 2px;
  opacity: 0.7;
}

.market-category-chips-toggle {
  flex: 0 0 auto;
}

@media (max-width: 600px) {
  .market-page-header__title-row {
    width: 100%;
  }

  .market-search {
    width: 100%;
  }

  /* Small screens: categories keep the first line to themselves and the sort
     control drops to a second line, keeping its natural width. */
  .market-category-row {
    align-items: center;
    flex-wrap: wrap;
    column-gap: 6px;
    row-gap: 12px;
  }

  .market-category-chips {
    flex: 1 1 100%;
  }

  .market-category-row-sort {
    flex: 0 0 auto;
    margin-left: 0;
  }

  .market-category-row-sort :deep(.plugin-sort-control) {
    flex-wrap: nowrap;
  }
}
</style>
