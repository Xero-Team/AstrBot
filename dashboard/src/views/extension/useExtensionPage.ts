import { commandApi } from '@/api/v1';
import { useI18n, useModuleI18n } from '@/i18n/composables';
import type { ToastColor } from '@/stores/toast';
import { useCommonStore } from '@/stores/common';
import { usePluginSources } from './usePluginSources';
import { resolveErrorMessage } from '@/utils/errorUtils';
import { logger } from '@/utils/logger';
import { getValidHashTab, replaceTabRoute } from '@/utils/hashRouteTabs';
import { usePluginI18n } from '@/utils/pluginI18n';
import {
  hasPluginInstallLink,
  parsePluginInstallLink,
  PLUGIN_INSTALL_QUERY_KEYS,
} from '@/utils/pluginInstallLink';
import { useDashboardStepUp } from '@/composables/useDashboardStepUp';
import { toRoutePluginIdParam } from '@/utils/marketPluginKey';
import { normalizeStr, toInitials, toPinyinText } from '@/utils/pluginSearch';
import { onMounted, onUnmounted, reactive, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import {
  getPlatformDisplayList,
  normalizePlatformList,
} from './extensionPageHelpers';
import type { ExtensionTab, PluginRouteInfo } from './extensionPageTypes';
import { useExtensionInstallFlow } from './useExtensionInstallFlow';
import { useExtensionInstalledPlugins } from './useExtensionInstalledPlugins';
import { useExtensionMarketCatalog } from './useExtensionMarketCatalog';
import { useExtensionPluginConfig } from './useExtensionPluginConfig';
import { useExtensionSourceBinding } from './useExtensionSourceBinding';
import { useExtensionUpdateFlow } from './useExtensionUpdateFlow';

export const useExtensionPage = () => {
  const commonStore = useCommonStore();
  const { t } = useI18n();
  const { tm, getRaw } = useModuleI18n('features/extension');
  const { categoryName } = usePluginI18n();
  const router = useRouter();
  const route = useRoute();
  const {
    dialogOpen: stepUpDialogOpen,
    loading: stepUpLoading,
    errorMessage: stepUpErrorMessage,
    requestStepUp,
    submitStepUp,
    cancelStepUp,
  } = useDashboardStepUp();

  const requestPluginInstallStepUp = async (): Promise<string> => {
    const token = await requestStepUp({
      action: 'extension.plugin_install',
      resourceType: 'dashboard-api',
      resourceId: 'post-plugin',
    });
    if (!token) throw new Error('Plugin installation authorization cancelled.');
    return token;
  };

  const snack_message = ref('');
  const snack_show = ref(false);
  const snack_success = ref<ToastColor>('success');
  const toast = (message: unknown, success: ToastColor, _duration?: number) => {
    snack_message.value =
      typeof message === 'string'
        ? message
        : resolveErrorMessage(message, String(message ?? ''));
    snack_show.value = true;
    snack_success.value = success;
  };

  const fileInput = ref<HTMLInputElement | null>(null);
  const showPluginFullName = ref(false);
  const validTabs = [
    'installed',
    'market',
    'mcp',
    'skills',
    'components',
  ] as const;
  const activeTab = ref<ExtensionTab>('installed');
  const isValidTab = (tab: string): tab is ExtensionTab =>
    validTabs.includes(tab as ExtensionTab);
  const getLocationHash = () => route.hash || '';
  const extractTabFromHash = (hash: string): ExtensionTab | null => {
    const tab = getValidHashTab(hash, validTabs);
    return tab && isValidTab(tab) ? tab : null;
  };
  const syncTabFromHash = (hash: string) => {
    const tab = extractTabFromHash(hash);
    if (tab) {
      activeTab.value = tab;
      return true;
    }
    return false;
  };

  // 检查指令冲突并提示
  const conflictDialog = reactive({
    show: false,
    count: 0,
  });
  const checkAndPromptConflicts = async () => {
    try {
      const res = await commandApi.list();
      if (res.data.status === 'ok') {
        const conflicts = res.data.data.summary?.conflicts || 0;
        if (conflicts > 0) {
          conflictDialog.count = conflicts;
          conflictDialog.show = true;
        }
      }
    } catch (err) {
      logger.debug('Failed to check command conflicts:', err);
    }
  };
  const handleConflictConfirm = () => {
    activeTab.value = 'components';
  };

  const marketCatalog = useExtensionMarketCatalog({ tm, categoryName });
  const installedPlugins = useExtensionInstalledPlugins({
    tm,
    toast,
    pluginMarketData: marketCatalog.pluginMarketData,
  });

  const pluginSources = usePluginSources({
    tm,
    toast,
    refreshPluginMarket: () => refreshPluginMarket(),
  });

  const loadMarketPlugins = async (forceRefresh = false) => {
    const source = pluginSources.selectedSource.value;
    const data = await commonStore.getPluginCollections(forceRefresh, source);
    if (source !== pluginSources.selectedSource.value) return false;

    marketCatalog.pluginMarketData.value = data;
    marketCatalog.trimExtensionName();
    installedPlugins.checkAlreadyInstalled();
    installedPlugins.checkUpdate();
    marketCatalog.refreshRandomPlugins();
    return source === pluginSources.selectedSource.value;
  };

  // 刷新插件市场数据
  const refreshPluginMarket = async () => {
    marketCatalog.refreshingMarket.value = true;
    installedPlugins.loading_.value = true;
    try {
      // 强制刷新插件市场数据
      if (!(await loadMarketPlugins(true))) return;
      marketCatalog.currentPage.value = 1; // 重置到第一页

      toast(tm('messages.refreshSuccess'), 'success');
    } catch (err) {
      toast(`${tm('messages.refreshFailed')} ${err}`, 'error');
    } finally {
      marketCatalog.refreshingMarket.value = false;
      installedPlugins.loading_.value = false;
    }
  };

  const readmeDialog = reactive({
    show: false,
    pluginName: '',
    repoUrl: null as string | null,
  });

  // 插件更新日志对话框（复用 ReadmeDialog）
  const changelogDialog = reactive({
    show: false,
    pluginName: '',
    repoUrl: null as string | null,
  });

  const viewReadme = (plugin: PluginRouteInfo) => {
    readmeDialog.pluginName = plugin.name;
    readmeDialog.repoUrl = plugin.repo ?? null;
    readmeDialog.show = true;
  };

  // 查看更新日志
  const viewChangelog = (plugin: PluginRouteInfo) => {
    changelogDialog.pluginName = plugin.name;
    changelogDialog.repoUrl = plugin.repo ?? null;
    changelogDialog.show = true;
  };

  const showPluginInfo = (plugin: { name?: string } | null | undefined) => {
    if (!plugin?.name) return;
    void router.push({
      name: 'ExtensionDetails',
      params: { pluginId: toRoutePluginIdParam(plugin.name) },
      hash: '#plugin-components',
    });
  };

  const sourceBinding = useExtensionSourceBinding({
    tm,
    toast,
    commonStore,
    customSources: pluginSources.customSources,
    loadCustomSources: pluginSources.loadCustomSources,
    getExtensions: installedPlugins.getExtensions,
    checkAlreadyInstalled: installedPlugins.checkAlreadyInstalled,
    checkUpdate: installedPlugins.checkUpdate,
    updateExtension: (extensionName, options) =>
      updateFlow.updateExtension(extensionName, options),
  });

  const updateFlow = useExtensionUpdateFlow({
    tm,
    toast,
    pluginMarketData: marketCatalog.pluginMarketData,
    extension_data: installedPlugins.extension_data,
    updatableExtensions: installedPlugins.updatableExtensions,
    getExtensions: installedPlugins.getExtensions,
    getInstalledExtension: installedPlugins.getInstalledExtension,
    requestPluginInstallStepUp,
    openPluginSourceBindingDialog: sourceBinding.openPluginSourceBindingDialog,
  });

  const pluginConfig = useExtensionPluginConfig({
    tm,
    toast,
    getExtensions: installedPlugins.getExtensions,
    checkAndPromptConflicts,
  });

  const installFlow = useExtensionInstallFlow({
    tm,
    toast,
    commonStore,
    pluginMarketData: marketCatalog.pluginMarketData,
    customSources: pluginSources.customSources,
    selectedSource: pluginSources.selectedSource,
    getExtensions: installedPlugins.getExtensions,
    checkAlreadyInstalled: installedPlugins.checkAlreadyInstalled,
    checkUpdate: installedPlugins.checkUpdate,
    requestPluginInstallStepUp,
    viewReadme,
    checkAndPromptConflicts,
  });

  watch(
    [() => route.fullPath, installFlow.installSubmitting],
    async () => {
      if (installFlow.installSubmitting.value || !hasPluginInstallLink(route)) {
        return;
      }
      const { path, hash } = route;
      const link = parsePluginInstallLink(route.query);
      const query = { ...route.query };
      for (const key of PLUGIN_INSTALL_QUERY_KEYS) delete query[key];
      if (await router.replace({ path, query, hash })) return;
      if (route.path !== path) return;
      if (link.error) {
        installFlow.closeInstallDialog();
        toast(tm(link.error), 'error');
        return;
      }

      installFlow.resetInstallDialogState();
      installFlow.cancelDangerInstall();
      if (link.repository) {
        installFlow.extension_url.value = link.repository;
        installFlow.uploadTab.value = 'url';
      } else {
        installFlow.marketInstallLink.value = {
          pluginId: link.pluginId || '',
          registryUrl: link.registryUrl ?? null,
          needsSource: false,
          loading: false,
          saving: false,
          error: '',
        };
      }
      installFlow.dialog.value = true;
      if (installFlow.marketInstallLink.value) {
        await installFlow.resolveMarketInstallLink();
      }
    },
    { immediate: true },
  );

  // 生命周期
  onMounted(async () => {
    if (!syncTabFromHash(getLocationHash()) && !hasPluginInstallLink(route)) {
      await replaceTabRoute(router, route, activeTab.value);
    }
    installedPlugins.loading_.value = true;
    try {
      await installedPlugins.getExtensions({ withLoading: false });

      // 加载自定义插件源
      await pluginSources.loadCustomSources();

      // 检查是否有 open_config 参数
      const plugin_name = Array.isArray(route.query.open_config)
        ? route.query.open_config[0]
        : route.query.open_config;
      if (plugin_name) {
        logger.log(`Opening config for plugin: ${plugin_name}`);
        void pluginConfig.openExtensionConfig(plugin_name);
      }

      await loadMarketPlugins();
    } catch (err) {
      toast(`${tm('messages.getMarketDataFailed')} ${err}`, 'error');
    } finally {
      installedPlugins.loading_.value = false;
    }
  });

  // 处理语言切换事件，重新加载插件配置以获取插件的 i18n 数据
  const handleLocaleChange = () => {
    // 如果配置对话框是打开的，重新加载当前插件的配置
    if (
      pluginConfig.configDialog.value &&
      pluginConfig.currentConfigPlugin.value
    ) {
      void pluginConfig.openExtensionConfig(
        pluginConfig.currentConfigPlugin.value,
      );
    }
  };

  // 监听语言切换事件
  window.addEventListener('astrbot-locale-changed', handleLocaleChange);

  // 清理事件监听器
  onUnmounted(() => {
    window.removeEventListener('astrbot-locale-changed', handleLocaleChange);
    installFlow.marketInstallLink.value = null;
  });

  // 搜索防抖处理
  let searchDebounceTimer: ReturnType<typeof setTimeout> | null = null;
  watch(marketCatalog.marketSearch, (newVal) => {
    if (searchDebounceTimer) {
      clearTimeout(searchDebounceTimer);
    }

    searchDebounceTimer = setTimeout(() => {
      marketCatalog.debouncedMarketSearch.value = newVal;
      // 搜索时重置到第一页
      marketCatalog.currentPage.value = 1;
    }, 300); // 300ms 防抖延迟
  });

  watch(installFlow.dialog, (dialogOpen) => {
    if (!dialogOpen) {
      installFlow.selectedMarketInstallPlugin.value = null;
    }
  });

  watch(
    () => route.hash,
    (newHash) => {
      const tab = extractTabFromHash(newHash);
      if (tab && tab !== activeTab.value) {
        activeTab.value = tab;
      }
    },
  );

  watch(activeTab, (newTab) => {
    if (!isValidTab(newTab)) return;
    if (route.hash === `#${newTab}`) return;
    void replaceTabRoute(router, route, newTab);
  });

  watch(pluginSources.selectedSource, () => {
    marketCatalog.marketCategoryFilter.value = '';
    marketCatalog.pluginMarketData.value = [];
  });

  watch(marketCatalog.marketCategoryFilter, () => {
    if (activeTab.value === 'market') {
      marketCatalog.currentPage.value = 1;
    }
  });

  watch(marketCatalog.marketCategoryItems, (newItems) => {
    if (
      !newItems.some(
        (item) => item.value === marketCatalog.marketCategoryFilter.value,
      )
    ) {
      marketCatalog.marketCategoryFilter.value = '';
    }
  });

  return {
    commonStore,
    t,
    tm,
    getRaw,
    router,
    route,
    conflictDialog,
    checkAndPromptConflicts,
    handleConflictConfirm,
    fileInput,
    activeTab,
    validTabs,
    isValidTab,
    getLocationHash,
    extractTabFromHash,
    syncTabFromHash,
    extension_data: installedPlugins.extension_data,
    snack_message,
    snack_show,
    snack_success,
    configDialog: pluginConfig.configDialog,
    configLoading: pluginConfig.configLoading,
    configLoadError: pluginConfig.configLoadError,
    configSubmitting: pluginConfig.configSubmitting,
    canSaveConfig: pluginConfig.canSaveConfig,
    extension_config: pluginConfig.extension_config,
    pluginMarketData: marketCatalog.pluginMarketData,
    curr_namespace: pluginConfig.curr_namespace,
    updatingAll: updateFlow.updatingAll,
    updateSubmitting: updateFlow.updateSubmitting,
    readmeDialog,
    updateConfirmDialog: updateFlow.updateConfirmDialog,
    sourceBindingDialog: sourceBinding.sourceBindingDialog,
    selectedSourceBindingCandidate:
      sourceBinding.selectedSourceBindingCandidate,
    updateAllConfirmDialog: updateFlow.updateAllConfirmDialog,
    updateAllError: updateFlow.updateAllError,
    changelogDialog,
    pluginSearch: installedPlugins.pluginSearch,
    loading_: installedPlugins.loading_,
    currentPage: marketCatalog.currentPage,
    marketCategoryFilter: marketCatalog.marketCategoryFilter,
    marketCategoryItems: marketCatalog.marketCategoryItems,
    dangerConfirmDialog: installFlow.dangerConfirmDialog,
    selectedDangerPlugin: installFlow.selectedDangerPlugin,
    selectedMarketInstallPlugin: installFlow.selectedMarketInstallPlugin,
    marketInstallLink: installFlow.marketInstallLink,
    installSubmitting: installFlow.installSubmitting,
    resolveMarketInstallLink: installFlow.resolveMarketInstallLink,
    showUninstallDialog: updateFlow.showUninstallDialog,
    uninstallTarget: updateFlow.uninstallTarget,
    showSourceDialog: pluginSources.showSourceDialog,
    showSourceManagerDialog: pluginSources.showSourceManagerDialog,
    sourceName: pluginSources.sourceName,
    sourceUrl: pluginSources.sourceUrl,
    customSources: pluginSources.customSources,
    selectedSource: pluginSources.selectedSource,
    showRemoveSourceDialog: pluginSources.showRemoveSourceDialog,
    sourceToRemove: pluginSources.sourceToRemove,
    editingSource: pluginSources.editingSource,
    originalSourceUrl: pluginSources.originalSourceUrl,
    extension_url: installFlow.extension_url,
    dialog: installFlow.dialog,
    upload_file: installFlow.upload_file,
    uploadTab: installFlow.uploadTab,
    showPluginFullName,
    marketSearch: marketCatalog.marketSearch,
    debouncedMarketSearch: marketCatalog.debouncedMarketSearch,
    refreshingMarket: marketCatalog.refreshingMarket,
    sortBy: marketCatalog.sortBy,
    sortOrder: marketCatalog.sortOrder,
    randomPluginNames: marketCatalog.randomPluginNames,
    normalizeStr,
    toPinyinText,
    toInitials,
    filteredExtensions: installedPlugins.filteredExtensions,
    filteredPlugins: installedPlugins.filteredPlugins,
    filteredMarketPlugins: marketCatalog.filteredMarketPlugins,
    sortedPlugins: marketCatalog.sortedPlugins,
    RANDOM_PLUGINS_COUNT: marketCatalog.RANDOM_PLUGINS_COUNT,
    randomPlugins: marketCatalog.randomPlugins,
    shufflePlugins: marketCatalog.shufflePlugins,
    refreshRandomPlugins: marketCatalog.refreshRandomPlugins,
    displayItemsPerPage: marketCatalog.displayItemsPerPage,
    totalPages: marketCatalog.totalPages,
    paginatedPlugins: marketCatalog.paginatedPlugins,
    updatableExtensions: installedPlugins.updatableExtensions,
    toast,
    getExtensions: installedPlugins.getExtensions,
    reloadFailedPlugin: installedPlugins.reloadFailedPlugin,
    checkUpdate: installedPlugins.checkUpdate,
    uninstallExtension: updateFlow.uninstallExtension,
    requestUninstallPlugin: updateFlow.requestUninstallPlugin,
    handleUninstallConfirm: updateFlow.handleUninstallConfirm,
    updateExtension: updateFlow.updateExtension,
    confirmUpdatePlugin: updateFlow.confirmUpdatePlugin,
    showUpdateAllConfirm: updateFlow.showUpdateAllConfirm,
    updateAllExtensions: updateFlow.updateAllExtensions,
    pluginOn: pluginConfig.pluginOn,
    pluginOff: pluginConfig.pluginOff,
    openExtensionConfig: pluginConfig.openExtensionConfig,
    updateConfig: pluginConfig.updateConfig,
    updatePluginLogLevel: pluginConfig.updatePluginLogLevel,
    pluginLogLevelSaving: pluginConfig.pluginLogLevelSaving,
    showPluginInfo,
    reloadPlugin: pluginConfig.reloadPlugin,
    viewReadme,
    viewChangelog,
    openInstallDialog: installFlow.openInstallDialog,
    closeInstallDialog: installFlow.closeInstallDialog,
    handleInstallPlugin: installFlow.handleInstallPlugin,
    confirmDangerInstall: installFlow.confirmDangerInstall,
    cancelDangerInstall: installFlow.cancelDangerInstall,
    loadCustomSources: pluginSources.loadCustomSources,
    saveCustomSources: pluginSources.saveCustomSources,
    addCustomSource: pluginSources.addCustomSource,
    openSourceManagerDialog: pluginSources.openSourceManagerDialog,
    selectPluginSource: pluginSources.selectPluginSource,
    sourceSelectItems: pluginSources.sourceSelectItems,
    editCustomSource: pluginSources.editCustomSource,
    removeCustomSource: pluginSources.removeCustomSource,
    confirmRemoveSource: pluginSources.confirmRemoveSource,
    saveCustomSource: pluginSources.saveCustomSource,
    openPluginSourceBindingDialog: sourceBinding.openPluginSourceBindingDialog,
    closePluginSourceBindingDialog:
      sourceBinding.closePluginSourceBindingDialog,
    confirmPluginSourceBinding: sourceBinding.confirmPluginSourceBinding,
    trimExtensionName: marketCatalog.trimExtensionName,
    checkAlreadyInstalled: installedPlugins.checkAlreadyInstalled,
    newExtension: installFlow.newExtension,
    normalizePlatformList,
    getPlatformDisplayList,
    resolveSelectedInstallPlugin: installFlow.resolveSelectedInstallPlugin,
    selectedInstallPlugin: installFlow.selectedInstallPlugin,
    selectedInstallDownloadUrl: installFlow.selectedInstallDownloadUrl,
    selectedInstallSourceUrl: installFlow.selectedInstallSourceUrl,
    installUsesGithubSource: installFlow.installUsesGithubSource,
    selectedUpdateExtension: updateFlow.selectedUpdateExtension,
    selectedUpdateMarketPlugin: updateFlow.selectedUpdateMarketPlugin,
    selectedUpdateDownloadUrl: updateFlow.selectedUpdateDownloadUrl,
    selectedUpdateSourceUrl: updateFlow.selectedUpdateSourceUrl,
    updateUsesGithubSource: updateFlow.updateUsesGithubSource,
    stepUpDialogOpen,
    stepUpLoading,
    stepUpErrorMessage,
    submitStepUp,
    cancelStepUp,
    refreshPluginMarket,
    handleLocaleChange,
    searchDebounceTimer,
  };
};
