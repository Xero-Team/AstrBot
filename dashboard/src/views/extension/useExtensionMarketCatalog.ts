import { computed, ref } from 'vue';
import type {
  PluginMarketCategory,
  PluginMarketItem,
} from '@/types/extensions';
import {
  getMarketPluginId,
  indexMarketPluginsById,
} from '@/utils/marketPluginKey';
import { buildSearchQuery, matchesPluginSearch } from '@/utils/pluginSearch';
import type { ExtensionTm, SortBy, SortOrder } from './extensionPageTypes';

const RANDOM_PLUGINS_COUNT = 3;
const DISPLAY_ITEMS_PER_PAGE = 9;

interface UseExtensionMarketCatalogOptions {
  tm: ExtensionTm;
  categoryName: (category?: PluginMarketCategory | null) => string;
}

export function useExtensionMarketCatalog(
  options: UseExtensionMarketCatalogOptions,
) {
  const { tm, categoryName } = options;

  const pluginMarketData = ref<PluginMarketItem[]>([]);
  const marketSearch = ref('');
  const debouncedMarketSearch = ref('');
  const refreshingMarket = ref(false);
  const sortBy = ref<SortBy>('default');
  const sortOrder = ref<SortOrder>('desc');
  const randomPluginNames = ref<string[]>([]);
  const marketCategoryFilter = ref('');
  // 分页相关
  const currentPage = ref(1);

  const searchedMarketPlugins = computed(() => {
    const query = buildSearchQuery(debouncedMarketSearch.value);
    if (!query) return pluginMarketData.value;

    return pluginMarketData.value.filter((plugin) =>
      matchesPluginSearch(plugin, query),
    );
  });

  const marketCategoryItems = computed(() => {
    const categories = new Map<
      string,
      { value: string; label: string; order: number; count: number }
    >();

    for (const plugin of pluginMarketData.value) {
      const category = plugin.market_category;
      if (!category) continue;
      if (!categories.has(category.id)) {
        categories.set(category.id, {
          value: category.id,
          label: categoryName(category),
          order: category.order,
          count: 0,
        });
      }
    }

    for (const plugin of searchedMarketPlugins.value) {
      const category = plugin.market_category;
      const item = category && categories.get(category.id);
      if (item) item.count += 1;
    }

    return [
      {
        value: '',
        label: tm('market.categories.all'),
        count: searchedMarketPlugins.value.length,
      },
      ...[...categories.values()].sort(
        (left, right) => left.order - right.order,
      ),
    ];
  });

  // 过滤后的插件市场数据（带搜索）
  const filteredMarketPlugins = computed(() => {
    const targetCategory = marketCategoryFilter.value;
    if (!targetCategory) return searchedMarketPlugins.value;

    return searchedMarketPlugins.value.filter(
      (plugin) => plugin.market_category?.id === targetCategory,
    );
  });

  // 所有插件列表，推荐插件排在前面
  const sortedPlugins = computed(() => {
    const plugins = [...filteredMarketPlugins.value];

    // 根据排序选项排序
    if (sortBy.value === 'stars') {
      // 按 star 数排序
      plugins.sort((a, b) => {
        const starsA = a.stars ?? 0;
        const starsB = b.stars ?? 0;
        return sortOrder.value === 'desc' ? starsB - starsA : starsA - starsB;
      });
    } else if (sortBy.value === 'downloads') {
      plugins.sort((a, b) => {
        const downloadsA = Number(a.download_count) || 0;
        const downloadsB = Number(b.download_count) || 0;
        return sortOrder.value === 'desc'
          ? downloadsB - downloadsA
          : downloadsA - downloadsB;
      });
    } else if (sortBy.value === 'author') {
      // 按作者名字典序排序
      plugins.sort((a, b) => {
        const authorA = String(a.author ?? '').toLowerCase();
        const authorB = String(b.author ?? '').toLowerCase();
        const result = authorA.localeCompare(authorB);
        return sortOrder.value === 'desc' ? -result : result;
      });
    } else if (sortBy.value === 'updated') {
      // 按更新时间排序
      plugins.sort((a, b) => {
        const dateA = a.updated_at ? new Date(a.updated_at).getTime() : 0;
        const dateB = b.updated_at ? new Date(b.updated_at).getTime() : 0;
        return sortOrder.value === 'desc' ? dateB - dateA : dateA - dateB;
      });
    } else {
      // default: 推荐插件排在前面
      const pinned = plugins.filter((plugin) => plugin?.pinned);
      const notPinned = plugins.filter((plugin) => !plugin?.pinned);
      return [...pinned, ...notPinned];
    }

    return plugins;
  });

  const randomPlugins = computed<PluginMarketItem[]>(() => {
    const allPlugins = pluginMarketData.value;
    if (allPlugins.length === 0) return [];

    const pluginsById = indexMarketPluginsById(allPlugins);
    const selected = randomPluginNames.value
      .map((key) => pluginsById.get(key))
      .filter((plugin): plugin is PluginMarketItem => Boolean(plugin));

    if (selected.length > 0) {
      return selected;
    }

    return allPlugins.slice(
      0,
      Math.min(RANDOM_PLUGINS_COUNT, allPlugins.length),
    );
  });

  const shufflePlugins = <T>(plugins: T[]): T[] => {
    const shuffled = [...plugins];
    for (let i = shuffled.length - 1; i > 0; i -= 1) {
      const j = Math.floor(Math.random() * (i + 1));
      [shuffled[i], shuffled[j]] = [shuffled[j], shuffled[i]];
    }
    return shuffled;
  };

  const refreshRandomPlugins = () => {
    const shuffled = shufflePlugins(pluginMarketData.value);
    randomPluginNames.value = shuffled
      .map((plugin) => getMarketPluginId(plugin))
      .filter(Boolean)
      .slice(0, RANDOM_PLUGINS_COUNT);
  };

  const totalPages = computed(() => {
    return Math.ceil(sortedPlugins.value.length / DISPLAY_ITEMS_PER_PAGE);
  });

  const paginatedPlugins = computed(() => {
    const start = (currentPage.value - 1) * DISPLAY_ITEMS_PER_PAGE;
    const end = start + DISPLAY_ITEMS_PER_PAGE;
    return sortedPlugins.value.slice(start, end);
  });

  // 插件市场显示完整插件名称
  const trimExtensionName = () => {
    pluginMarketData.value.forEach((plugin) => {
      if (plugin.name) {
        const name = plugin.name.trim().toLowerCase();
        if (name.startsWith('astrbot_plugin_')) {
          plugin.trimmedName = name.substring(15);
        } else if (name.startsWith('astrbot_') || name.startsWith('astrbot-')) {
          plugin.trimmedName = name.substring(8);
        } else plugin.trimmedName = plugin.name;
      }
    });
  };

  return {
    pluginMarketData,
    marketSearch,
    debouncedMarketSearch,
    refreshingMarket,
    sortBy,
    sortOrder,
    randomPluginNames,
    marketCategoryFilter,
    currentPage,
    searchedMarketPlugins,
    marketCategoryItems,
    filteredMarketPlugins,
    sortedPlugins,
    RANDOM_PLUGINS_COUNT,
    randomPlugins,
    shufflePlugins,
    refreshRandomPlugins,
    displayItemsPerPage: DISPLAY_ITEMS_PER_PAGE,
    totalPages,
    paginatedPlugins,
    trimExtensionName,
  };
}
