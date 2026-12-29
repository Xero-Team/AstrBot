import { computed, reactive, ref, type Ref } from 'vue';
import { pluginApi } from '@/api/v1';
import type { InstalledPlugin, PluginMarketItem } from '@/types/extensions';
import { resolveErrorMessage } from '@/utils/errorUtils';
import {
  buildSearchQuery,
  matchesPluginSearch,
  normalizeStr,
} from '@/utils/pluginSearch';
import {
  hasBoundInstallSource,
  normalizeInstallUrl,
} from './extensionPageHelpers';
import type { ExtensionTm, ExtensionToast } from './extensionPageTypes';

interface UseExtensionInstalledPluginsOptions {
  tm: ExtensionTm;
  toast: ExtensionToast;
  pluginMarketData: Ref<PluginMarketItem[]>;
}

export function useExtensionInstalledPlugins(
  options: UseExtensionInstalledPluginsOptions,
) {
  const { tm, toast, pluginMarketData } = options;

  const extension_data = reactive<{
    data: InstalledPlugin[];
    message: '';
  }>({
    data: [],
    message: '',
  });
  const pluginSearch = ref('');
  const loading_ = ref(false);

  // 过滤要显示的插件
  const filteredExtensions = computed(() => {
    const data = Array.isArray(extension_data?.data) ? extension_data.data : [];
    return data;
  });

  const compareInstalledPluginNames = (
    left: InstalledPlugin,
    right: InstalledPlugin,
  ) =>
    normalizeStr(left?.name ?? '').localeCompare(
      normalizeStr(right?.name ?? ''),
      undefined,
      {
        sensitivity: 'base',
      },
    );

  const compareInstalledFallback = (
    left: { plugin: InstalledPlugin; index: number },
    right: { plugin: InstalledPlugin; index: number },
  ) => {
    const reservedDiff =
      Number(Boolean(left.plugin?.reserved)) -
      Number(Boolean(right.plugin?.reserved));
    if (reservedDiff !== 0) {
      return reservedDiff;
    }

    const nameCompare = compareInstalledPluginNames(left.plugin, right.plugin);
    return nameCompare !== 0 ? nameCompare : left.index - right.index;
  };

  const sortInstalledPlugins = (plugins: InstalledPlugin[]) => {
    return plugins
      .map((plugin, index) => ({
        plugin,
        index,
      }))
      .sort(compareInstalledFallback)
      .map((item) => item.plugin);
  };

  // 通过搜索过滤插件
  const filteredPlugins = computed(() => {
    const query = buildSearchQuery(pluginSearch.value);
    const filtered = query
      ? filteredExtensions.value.filter((plugin) =>
          matchesPluginSearch(plugin, query),
        )
      : filteredExtensions.value;

    return sortInstalledPlugins(filtered);
  });

  const updatableExtensions = computed(() =>
    filteredExtensions.value.filter(
      (ext) => ext.has_update && (!ext.failed || hasBoundInstallSource(ext)),
    ),
  );

  const getExtensions = async ({ withLoading = true } = {}) => {
    if (withLoading) {
      loading_.value = true;
    }
    try {
      const res = await pluginApi.list();
      Object.assign(extension_data, res.data);

      if (pluginMarketData.value.length > 0) {
        checkAlreadyInstalled();
        checkUpdate();
      }
    } catch (err) {
      toast(err, 'error');
    } finally {
      if (withLoading) {
        loading_.value = false;
      }
    }
  };

  const reloadFailedPlugin = async (dirName: string) => {
    if (!dirName) return;

    try {
      const res = await pluginApi.reloadFailed(dirName);
      if (res.data.status === 'error') {
        toast(res.data.message || tm('messages.reloadFailed'), 'error');
        await getExtensions({ withLoading: false });
        return;
      }
      toast(res.data.message || tm('messages.reloadSuccess'), 'success');
      await getExtensions();
    } catch (err) {
      toast(resolveErrorMessage(err, tm('messages.reloadFailed')), 'error');
    }
  };

  const getInstalledExtension = (
    extensionName: string,
    failedDirName: string | null = null,
  ): InstalledPlugin | null =>
    filteredExtensions.value.find((extension) =>
      failedDirName
        ? extension.failed && extension.root_dir_name === failedDirName
        : !extension.failed && extension.name === extensionName,
    ) || null;

  const checkUpdate = () => {
    const onlinePluginsMap = new Map();
    const onlinePluginsNameMap = new Map();

    pluginMarketData.value.forEach((plugin) => {
      if (plugin.repo) {
        onlinePluginsMap.set(
          normalizeInstallUrl(plugin.repo).toLowerCase(),
          plugin,
        );
      }
      const normalizedName = normalizeStr(plugin.name);
      onlinePluginsNameMap.set(normalizedName, plugin);
    });

    const data = filteredExtensions.value;

    data.forEach((extension) => {
      const repoKey = extension.repo
        ? normalizeInstallUrl(extension.repo).toLowerCase()
        : undefined;
      const onlinePlugin = repoKey ? onlinePluginsMap.get(repoKey) : null;

      // 使用 marketplace_name 进行市场匹配（后端已统一为减号格式）
      const normalizedExtensionName = normalizeStr(extension.marketplace_name);
      const onlinePluginByName = onlinePluginsNameMap.get(
        normalizedExtensionName,
      );

      const matchedPlugin = repoKey ? onlinePlugin : onlinePluginByName;

      if (matchedPlugin) {
        extension.online_version = matchedPlugin.version;
        extension.has_update =
          extension.version !== matchedPlugin.version &&
          matchedPlugin.version !== tm('status.unknown');
      } else {
        extension.online_version = '';
        extension.has_update = false;
      }
    });
  };

  const backfillInstalledMetadata = (
    plugin: PluginMarketItem,
    matchedInstalled: InstalledPlugin,
  ) => {
    // 兜底：市场源未提供字段时，回填本地已安装插件中的元数据，便于在市场页直接展示
    if (
      (!Array.isArray(plugin.support_platforms) ||
        plugin.support_platforms.length === 0) &&
      Array.isArray(matchedInstalled.support_platforms)
    ) {
      plugin.support_platforms = matchedInstalled.support_platforms;
    }
    if (!plugin.astrbot_version && matchedInstalled.astrbot_version) {
      plugin.astrbot_version = matchedInstalled.astrbot_version;
    }
  };

  const checkAlreadyInstalled = () => {
    const data = filteredExtensions.value;
    // 使用 marketplace_name 进行市场匹配（后端已统一为减号格式）
    // 创建映射用于查询已安装插件的详细信息
    const installedByRepo = new Map(
      data
        .filter((ext) => ext.repo)
        .map((ext) => [normalizeInstallUrl(ext.repo).toLowerCase(), ext]),
    );
    const installedByName = new Map(
      data
        .filter((ext) => !ext.repo)
        .map((ext) => [normalizeStr(ext.marketplace_name || ext.name), ext]),
    );

    for (let i = 0; i < pluginMarketData.value.length; i++) {
      const plugin = pluginMarketData.value[i];
      const repoKey = plugin.repo
        ? normalizeInstallUrl(plugin.repo).toLowerCase()
        : undefined;
      const matchedInstalled =
        (repoKey && installedByRepo.get(repoKey)) ||
        installedByName.get(normalizeStr(plugin.name));

      if (matchedInstalled) {
        backfillInstalledMetadata(plugin, matchedInstalled);
      }

      plugin.installed = Boolean(matchedInstalled);
    }

    const installed = pluginMarketData.value.filter(
      (plugin) => plugin.installed,
    );
    const notInstalled = pluginMarketData.value.filter(
      (plugin) => !plugin.installed,
    );
    pluginMarketData.value = notInstalled.concat(installed);
  };

  return {
    extension_data,
    pluginSearch,
    loading_,
    filteredExtensions,
    filteredPlugins,
    updatableExtensions,
    getExtensions,
    reloadFailedPlugin,
    getInstalledExtension,
    checkUpdate,
    checkAlreadyInstalled,
  };
}
