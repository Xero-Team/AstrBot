import { commandApi, pluginApi } from '@/api/v1';
import { useI18n, useModuleI18n } from '@/i18n/composables';
import type { ToastColor } from '@/stores/toast';
import { useCommonStore } from '@/stores/common';
import type { InstalledPlugin, PluginMarketItem } from '@/types/extensions';
import { usePluginSources } from './usePluginSources';
import { resolveErrorMessage } from '@/utils/errorUtils';
import { getValidHashTab, replaceTabRoute } from '@/utils/hashRouteTabs';
import { getPlatformDisplayName } from '@/utils/platformUtils';
import { usePluginI18n } from '@/utils/pluginI18n';
import {
  hasPluginInstallLink,
  parsePluginInstallLink,
  PLUGIN_INSTALL_QUERY_KEYS,
} from '@/utils/pluginInstallLink';
import { useDashboardStepUp } from '@/composables/useDashboardStepUp';
import {
  getMarketPluginId,
  indexMarketPluginsById,
  toRoutePluginIdParam,
} from '@/utils/marketPluginKey';
import {
  buildSearchQuery,
  matchesPluginSearch,
  normalizeStr,
  toInitials,
  toPinyinText,
} from '@/utils/pluginSearch';
import { stripTrailingSlashes } from '@/utils/text';
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { logger } from '@/utils/logger';

type ExtensionTab = 'installed' | 'market' | 'mcp' | 'skills' | 'components';
type UploadTab = 'file' | 'url';
type SortBy = 'default' | 'stars' | 'downloads' | 'author' | 'updated';
type SortOrder = 'desc' | 'asc';
type PluginLogLevel = 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR' | 'CRITICAL';

const PLUGIN_LOG_LEVELS: readonly PluginLogLevel[] = [
  'DEBUG',
  'INFO',
  'WARNING',
  'ERROR',
  'CRITICAL',
];

interface UninstallTarget {
  kind: 'normal' | 'failed';
  id: string;
}

interface UninstallOptions {
  deleteConfig?: boolean;
  deleteData?: boolean;
  skipConfirm?: boolean;
}

interface PluginConfigState {
  metadata: Record<string, unknown> | null;
  config: Record<string, unknown>;
  i18n: Record<string, unknown>;
  log_level: PluginLogLevel | null;
}

interface MarketInstallLinkState {
  pluginId: string;
  registryUrl: string | null;
  needsSource: boolean;
  loading: boolean;
  saving: boolean;
  error: string;
}

interface PluginRouteInfo {
  name: string;
  repo?: string | null;
}

interface InstallResponseData {
  status?: string;
  message?: string | null;
  data?: Record<string, unknown>;
}

interface PendingPluginUpdate {
  extensionName: string;
  failedDirName: string | null;
}

type PluginSourceBindingInstallMethod = 'market' | 'github';

interface PluginSourceBindingCandidate {
  key: string;
  install_method: PluginSourceBindingInstallMethod;
  registry_url: string | null;
  registry_name: string;
  market_plugin_id: string;
  repo: string;
  download_url: string;
  version: string;
}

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

  const fileInput = ref<HTMLInputElement | null>(null);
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
  const extension_data = reactive<{
    data: InstalledPlugin[];
    message: '';
  }>({
    data: [],
    message: '',
  });

  const snack_message = ref('');
  const snack_show = ref(false);
  const snack_success = ref<ToastColor>('success');
  const configDialog = ref(false);
  const configLoading = ref(false);
  const configLoadError = ref('');
  const configSubmitting = ref(false);
  let configLoadGeneration = 0;
  const extension_config = reactive<PluginConfigState>({
    metadata: null,
    config: {},
    i18n: {},
    log_level: null,
  });
  const canSaveConfig = computed(
    () =>
      configDialog.value &&
      !configLoading.value &&
      !configLoadError.value &&
      Boolean(extension_config.metadata) &&
      !configSubmitting.value,
  );
  const pluginLogLevelSaving = ref(false);
  const pluginMarketData = ref<PluginMarketItem[]>([]);
  const curr_namespace = ref('');
  const currentConfigPlugin = ref('');
  const updatingAll = ref(false);
  const updateAllError = ref('');
  const updateSubmitting = ref(false);

  const readmeDialog = reactive({
    show: false,
    pluginName: '',
    repoUrl: null as string | null,
  });

  const updateConfirmDialog = reactive({
    show: false,
    extensionName: '',
    failedDirName: null as string | null,
    force: false,
  });

  const sourceBindingDialog = reactive({
    show: false,
    loading: false,
    saving: false,
    extension: null as InstalledPlugin | null,
    candidates: [] as PluginSourceBindingCandidate[],
    selectedKey: '',
    pendingUpdate: null as PendingPluginUpdate | null,
  });

  // 更新全部插件确认对话框
  const updateAllConfirmDialog = reactive({
    show: false,
  });

  // 插件更新日志对话框（复用 ReadmeDialog）
  const changelogDialog = reactive({
    show: false,
    pluginName: '',
    repoUrl: null as string | null,
  });

  const pluginSearch = ref('');
  const loading_ = ref(false);

  // 分页相关
  const currentPage = ref(1);

  // 危险插件确认对话框
  const dangerConfirmDialog = ref(false);
  const selectedDangerPlugin = ref<PluginMarketItem | null>(null);
  const selectedMarketInstallPlugin = ref<PluginMarketItem | null>(null);
  const marketInstallLink = ref<MarketInstallLinkState | null>(null);
  const installSubmitting = ref(false);
  // 卸载插件确认对话框（列表模式用）
  const showUninstallDialog = ref(false);
  const uninstallTarget = ref<UninstallTarget | null>(null);

  // 插件市场相关
  const extension_url = ref('');
  const dialog = ref(false);
  const upload_file = ref<File | null>(null);
  const uploadTab = ref<UploadTab>('file');
  const showPluginFullName = ref(false);
  const marketSearch = ref('');
  const debouncedMarketSearch = ref('');
  const refreshingMarket = ref(false);
  const sortBy = ref<SortBy>('default'); // default, stars, downloads, author, updated
  const sortOrder = ref<SortOrder>('desc'); // desc (降序) or asc (升序)
  const randomPluginNames = ref<string[]>([]);
  const marketCategoryFilter = ref('');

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

  const RANDOM_PLUGINS_COUNT = 3;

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

  // 分页计算属性
  const displayItemsPerPage = 9; // 固定每页显示9个卡片（3行）

  const totalPages = computed(() => {
    return Math.ceil(sortedPlugins.value.length / displayItemsPerPage);
  });

  const paginatedPlugins = computed(() => {
    const start = (currentPage.value - 1) * displayItemsPerPage;
    const end = start + displayItemsPerPage;
    return sortedPlugins.value.slice(start, end);
  });

  const hasUsableInstallMethod = (value: unknown): boolean => {
    const method = String(value || '')
      .trim()
      .toLowerCase();
    return method === 'market' || method === 'github';
  };

  const hasBoundInstallSource = (extension: InstalledPlugin): boolean => {
    const source = extension.install_source;
    return (
      Boolean(source) &&
      source?.implicit !== true &&
      hasUsableInstallMethod(source?.install_method)
    );
  };

  const updatableExtensions = computed(() =>
    filteredExtensions.value.filter(
      (ext) => ext.has_update && (!ext.failed || hasBoundInstallSource(ext)),
    ),
  );

  // 方法
  const toast = (message: unknown, success: ToastColor, _duration?: number) => {
    snack_message.value =
      typeof message === 'string'
        ? message
        : resolveErrorMessage(message, String(message ?? ''));
    snack_show.value = true;
    snack_success.value = success;
  };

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

  const requestUninstall = (target: UninstallTarget | null) => {
    if (!target?.id || !target?.kind) return;
    uninstallTarget.value = target;
    showUninstallDialog.value = true;
  };

  const uninstall = async (
    target: UninstallTarget | null,
    {
      deleteConfig = false,
      deleteData = false,
      skipConfirm = false,
    }: UninstallOptions = {},
  ) => {
    if (!target?.id || !target?.kind) return;

    if (!skipConfirm) {
      requestUninstall(target);
      return;
    }

    const isFailed = target.kind === 'failed';
    const options = {
      delete_config: deleteConfig,
      delete_data: deleteData,
    };

    toast(`${tm('messages.uninstalling')} ${target.id}`, 'primary');

    try {
      const res = isFailed
        ? await pluginApi.uninstallFailed(target.id, options)
        : await pluginApi.uninstall(target.id, options);
      if (res.data.status === 'error') {
        toast(res.data.message, 'error');
        return;
      }
      if (!isFailed) {
        Object.assign(extension_data, res.data);
      }
      toast(res.data.message, 'success');
      await getExtensions();
    } catch (err) {
      toast(resolveErrorMessage(err, tm('messages.operationFailed')), 'error');
    }
  };

  const requestUninstallPlugin = (name: string) => {
    if (!name) return;
    void uninstall({ kind: 'normal', id: name }, { skipConfirm: false });
  };

  const normalizeInstallUrl = (value: unknown): string =>
    stripTrailingSlashes(String(value || '').trim());

  const isGithubRepoUrl = (value: unknown): boolean =>
    /^https:\/\/github\.com\/[^/\s]+\/[^/\s]+(?:\.git)?(?:\/tree\/[^/\s]+)?$/i.test(
      normalizeInstallUrl(value),
    );

  const getInstalledExtension = (
    extensionName: string,
    failedDirName: string | null = null,
  ): InstalledPlugin | null =>
    filteredExtensions.value.find((extension) =>
      failedDirName
        ? extension.failed && extension.root_dir_name === failedDirName
        : !extension.failed && extension.name === extensionName,
    ) || null;

  const findMarketPluginForExtension = (
    extension: InstalledPlugin | null | undefined,
  ): PluginMarketItem | null => {
    if (!extension) return null;
    const repo = normalizeInstallUrl(extension.repo).toLowerCase();

    if (repo) {
      for (const plugin of pluginMarketData.value) {
        if (normalizeInstallUrl(plugin?.repo).toLowerCase() === repo) {
          return plugin;
        }
      }
      return null;
    }

    for (const plugin of pluginMarketData.value) {
      if (plugin.name === extension.name) {
        return plugin;
      }
    }
    return null;
  };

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

  const uninstallExtension = async (
    extensionName: string,
    optionsOrSkipConfirm: boolean | UninstallOptions = false,
    failedDirName: string | null = null,
  ) => {
    if (!extensionName) return;

    return uninstall(
      {
        kind: failedDirName ? 'failed' : 'normal',
        id: failedDirName || extensionName,
      },
      typeof optionsOrSkipConfirm === 'boolean'
        ? { skipConfirm: optionsOrSkipConfirm }
        : { ...(optionsOrSkipConfirm ?? {}), skipConfirm: true },
    );
  };

  // 处理卸载确认对话框的确认事件
  const handleUninstallConfirm = async (options: UninstallOptions = {}) => {
    const target = uninstallTarget.value;
    if (!target) return;

    try {
      await uninstall(target, { ...(options || {}), skipConfirm: true });
    } finally {
      uninstallTarget.value = null;
      showUninstallDialog.value = false;
    }
  };

  const buildUpdateContext = (ext: InstalledPlugin) => {
    const source = ext.install_source || null;
    const repoUrl = normalizeInstallUrl(ext.repo || source?.repo);
    const needsSourceSelection =
      Boolean(ext.failed) && !hasBoundInstallSource(ext);
    return { source, repoUrl, needsSourceSelection };
  };

  const updateExtension = async (
    extensionName: string,
    options: { failedDirName?: string | null; skipSourceCheck?: boolean } = {},
  ) => {
    if (updatingAll.value || updateSubmitting.value) return;
    const ext = getInstalledExtension(
      extensionName,
      options.failedDirName ?? null,
    );
    if (!ext) return;

    const { repoUrl, needsSourceSelection } = buildUpdateContext(ext);
    if (needsSourceSelection && !options.skipSourceCheck) {
      if (!repoUrl) {
        toast(tm('messages.updateDisabled'), 'info');
        return;
      }
      await openPluginSourceBindingDialog(ext, {
        pendingUpdate: {
          extensionName,
          failedDirName: ext.failed ? String(ext.root_dir_name || '') : null,
        },
      });
      return;
    }

    updateConfirmDialog.extensionName = extensionName;
    updateConfirmDialog.failedDirName = ext.failed
      ? String(ext.root_dir_name || '')
      : null;
    updateConfirmDialog.force = !ext.has_update;
    updateConfirmDialog.show = true;
  };

  const confirmUpdatePlugin = async () => {
    const ext = selectedUpdateExtension.value;
    if (
      !updateConfirmDialog.show ||
      updateSubmitting.value ||
      updatingAll.value ||
      !ext
    ) {
      return;
    }

    updateSubmitting.value = true;
    try {
      const stepUp = await requestPluginInstallStepUp();
      const res = await pluginApi.update(
        ext.failed ? String(ext.root_dir_name || '') : ext.name,
        {},
        stepUp,
      );

      if (res.data.status === 'error') {
        toast(res.data.message || tm('messages.operationFailed'), 'error');
        await getExtensions({ withLoading: false });
        return;
      }

      toast(res.data.message || tm('messages.updateSuccess'), 'success');
      updateConfirmDialog.show = false;
      await getExtensions({ withLoading: false });
    } catch (err) {
      toast(resolveErrorMessage(err, tm('messages.operationFailed')), 'error');
    } finally {
      updateSubmitting.value = false;
    }
  };

  const showUpdateAllConfirm = () => {
    if (updatingAll.value || updateSubmitting.value) return;
    if (updatableExtensions.value.length === 0) {
      toast(tm('messages.noUpdatesAvailable'), 'info');
      return;
    }
    updateAllError.value = '';
    updateAllConfirmDialog.show = true;
  };

  const updateAllExtensions = async () => {
    if (
      !updateAllConfirmDialog.show ||
      updatingAll.value ||
      updateSubmitting.value
    ) {
      return;
    }
    const targets = updatableExtensions.value.map((ext) =>
      ext.failed ? String(ext.root_dir_name || '') : ext.name,
    );
    if (targets.length === 0) return;

    updatingAll.value = true;
    updateAllError.value = '';
    try {
      const stepUp = await requestPluginInstallStepUp();
      const res = await pluginApi.updateMany(
        {
          names: targets,
        },
        stepUp,
      );

      if (res.data.status === 'error') {
        updateAllError.value =
          res.data.message ||
          tm('messages.updateAllFailed', {
            failed: targets.length,
            total: targets.length,
          });
        return;
      }

      const results = Array.isArray(res.data.data?.results)
        ? res.data.data.results
        : [];
      const failures = results.filter(
        (
          result,
        ): result is { name?: string; status?: string; message?: string } =>
          result?.status !== 'ok',
      );
      if (failures.length === 0) {
        toast(tm('messages.updateAllSuccess'), 'success');
        updateAllConfirmDialog.show = false;
      } else {
        const summary = tm('messages.updateAllFailed', {
          failed: failures.length,
          total: targets.length,
        });
        const details = failures.map(
          (failure) => `${failure.name}: ${failure.message}`,
        );
        updateAllError.value = [summary, ...details].join('\n');
      }
      await getExtensions({ withLoading: false });
    } catch (err) {
      updateAllError.value = resolveErrorMessage(
        err,
        tm('messages.operationFailed'),
      );
    } finally {
      updatingAll.value = false;
    }
  };

  const pluginOn = async (extension: InstalledPlugin) => {
    const previousActivated = extension.activated;
    extension.activated = true;
    try {
      const res = await pluginApi.setEnabled(extension.name, true);
      if (res.data.status === 'error') {
        extension.activated = previousActivated;
        toast(res.data.message, 'error');
        await getExtensions({ withLoading: false });
        return;
      }
      toast(res.data.message, 'success');
      await getExtensions();

      await checkAndPromptConflicts();
    } catch (err) {
      extension.activated = previousActivated;
      toast(err, 'error');
    }
  };

  const pluginOff = async (extension: InstalledPlugin) => {
    const previousActivated = extension.activated;
    extension.activated = false;
    try {
      const res = await pluginApi.setEnabled(extension.name, false);
      if (res.data.status === 'error') {
        extension.activated = previousActivated;
        toast(res.data.message, 'error');
        await getExtensions({ withLoading: false });
        return;
      }
      toast(res.data.message, 'success');
      await getExtensions();
    } catch (err) {
      extension.activated = previousActivated;
      toast(err, 'error');
    }
  };

  const openExtensionConfig = async (extension_name: string) => {
    if (configSubmitting.value) return;
    // A plugin can be reopened or reloaded for a locale change before its last read finishes.
    const generation = ++configLoadGeneration;
    configLoading.value = true;
    configLoadError.value = '';
    curr_namespace.value = extension_name;
    currentConfigPlugin.value = extension_name;
    extension_config.metadata = null;
    extension_config.config = {};
    extension_config.i18n = {};
    extension_config.log_level = null;
    configDialog.value = true;
    try {
      const res = await pluginApi.config(extension_name);
      if (generation !== configLoadGeneration || !configDialog.value) return;
      if (res.data.status !== 'ok') {
        configLoadError.value =
          res.data.message || tm('messages.operationFailed');
        return;
      }
      extension_config.metadata =
        res.data.data.metadata && typeof res.data.data.metadata === 'object'
          ? (res.data.data.metadata as Record<string, unknown>)
          : null;
      extension_config.config =
        res.data.data.config && typeof res.data.data.config === 'object'
          ? (res.data.data.config as Record<string, unknown>)
          : {};
      extension_config.i18n =
        res.data.data.i18n && typeof res.data.data.i18n === 'object'
          ? (res.data.data.i18n as Record<string, unknown>)
          : {};
      const logLevel = res.data.data.log_level;
      extension_config.log_level = PLUGIN_LOG_LEVELS.includes(
        logLevel as PluginLogLevel,
      )
        ? (logLevel as PluginLogLevel)
        : null;
    } catch (err) {
      if (generation === configLoadGeneration && configDialog.value) {
        configLoadError.value = resolveErrorMessage(
          err,
          tm('messages.operationFailed'),
        );
      }
    } finally {
      if (generation === configLoadGeneration) configLoading.value = false;
    }
  };

  const updatePluginLogLevel = async (level: unknown) => {
    if (pluginLogLevelSaving.value) return;
    const normalizedLevel = PLUGIN_LOG_LEVELS.includes(level as PluginLogLevel)
      ? (level as PluginLogLevel)
      : null;
    const pluginName = curr_namespace.value;
    if (!pluginName) return;

    const previousLevel = extension_config.log_level;
    extension_config.log_level = normalizedLevel;
    pluginLogLevelSaving.value = true;
    try {
      const res = await pluginApi.updateLogLevel(pluginName, normalizedLevel);
      if (res.data.status !== 'ok') {
        if (curr_namespace.value === pluginName) {
          extension_config.log_level = previousLevel;
        }
        toast(res.data.message || tm('messages.operationFailed'), 'error');
        return;
      }
      const serverLevel = res.data.data?.log_level;
      if (curr_namespace.value === pluginName) {
        extension_config.log_level = PLUGIN_LOG_LEVELS.includes(
          serverLevel as PluginLogLevel,
        )
          ? (serverLevel as PluginLogLevel)
          : null;
      }
      toast(tm('messages.logLevelUpdated'), 'success');
    } catch (err) {
      if (curr_namespace.value === pluginName) {
        extension_config.log_level = previousLevel;
      }
      toast(resolveErrorMessage(err, tm('messages.operationFailed')), 'error');
    } finally {
      pluginLogLevelSaving.value = false;
    }
  };

  const updateConfig = async () => {
    const pluginName = curr_namespace.value;
    if (!pluginName || !canSaveConfig.value) return;
    configSubmitting.value = true;
    try {
      const res = await pluginApi.updateConfig(
        pluginName,
        extension_config.config,
      );
      if (res.data.status === 'ok') {
        toast(res.data.message, 'success');
        if (curr_namespace.value !== pluginName) return;
        configDialog.value = false;
        currentConfigPlugin.value = '';
        extension_config.metadata = null;
        extension_config.config = {};
        extension_config.i18n = {};
        extension_config.log_level = null;
        await getExtensions({ withLoading: false });
        return;
      }
      const message = res.data.message || tm('messages.operationFailed');
      toast(message, 'error');
    } catch (err) {
      const message = resolveErrorMessage(err, tm('messages.operationFailed'));
      toast(message, 'error');
    } finally {
      configSubmitting.value = false;
    }
  };

  const showPluginInfo = (plugin: { name?: string } | null | undefined) => {
    if (!plugin?.name) return;
    void router.push({
      name: 'ExtensionDetails',
      params: { pluginId: toRoutePluginIdParam(plugin.name) },
      hash: '#plugin-components',
    });
  };

  const reloadPlugin = async (plugin_name: string) => {
    try {
      const res = await pluginApi.reload(plugin_name);
      if (res.data.status === 'error') {
        toast(res.data.message || tm('messages.reloadFailed'), 'error');
        await getExtensions({ withLoading: false });
        return;
      }
      toast(tm('messages.reloadSuccess'), 'success');
      await getExtensions();
    } catch (err) {
      toast(resolveErrorMessage(err, tm('messages.reloadFailed')), 'error');
    }
  };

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

  const resetInstallDialogState = () => {
    marketInstallLink.value = null;
    selectedMarketInstallPlugin.value = null;
    extension_url.value = '';
    upload_file.value = null;
    uploadTab.value = 'file';
  };

  const openInstallDialog = () => {
    resetInstallDialogState();
    dialog.value = true;
  };

  const closeInstallDialog = () => {
    dialog.value = false;
    resetInstallDialogState();
  };

  const selectedInstallDownloadUrl = computed(() => {
    const plugin = selectedInstallPlugin.value;
    const downloadUrl = String(plugin?.download_url || '').trim();
    if (!downloadUrl) return '';
    if (
      normalizeInstallUrl(plugin?.repo) !==
      normalizeInstallUrl(extension_url.value)
    ) {
      return '';
    }
    return downloadUrl;
  });

  const selectedInstallSourceUrl = computed(
    () =>
      selectedInstallDownloadUrl.value ||
      String(extension_url.value || '').trim(),
  );

  const installUsesGithubSource = computed(
    () =>
      !selectedInstallDownloadUrl.value && isGithubRepoUrl(extension_url.value),
  );

  // 为表格视图创建一个处理安装插件的函数
  const handleInstallPlugin = async (plugin: PluginMarketItem) => {
    if (
      plugin.astrbot_version_supported !== false &&
      plugin.tags?.includes('danger')
    ) {
      dialog.value = false;
      selectedDangerPlugin.value = plugin;
      dangerConfirmDialog.value = true;
    } else {
      selectedMarketInstallPlugin.value = plugin;
      extension_url.value = plugin.repo || '';
      upload_file.value = null;
      dialog.value = true;
      uploadTab.value = 'url';
    }
  };

  // 确认安装危险插件
  const confirmDangerInstall = () => {
    if (selectedDangerPlugin.value) {
      selectedMarketInstallPlugin.value = selectedDangerPlugin.value;
      extension_url.value = selectedDangerPlugin.value.repo || '';
      upload_file.value = null;
      dialog.value = true;
      uploadTab.value = 'url';
    }
    dangerConfirmDialog.value = false;
    selectedDangerPlugin.value = null;
  };

  // 取消安装危险插件
  const cancelDangerInstall = () => {
    dangerConfirmDialog.value = false;
    selectedDangerPlugin.value = null;
    if (marketInstallLink.value) closeInstallDialog();
  };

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

  const refreshExtensionsAfterInstallFailure = async () => {
    try {
      await getExtensions();
    } catch (error) {
      logger.debug(
        'Failed to refresh extensions after install failure:',
        error,
      );
    }
  };

  const handleInstallResponse = async (
    resData: InstallResponseData,
  ): Promise<boolean> => {
    if (resData.status === 'error') {
      toast(resData.message, 'error');
      await refreshExtensionsAfterInstallFailure();
      return false;
    }

    return true;
  };

  const getMarketInstallSourceFields = () => {
    const marketPluginId = getMarketPluginId(selectedMarketInstallPlugin.value);
    if (!marketPluginId) return {};
    const registryUrl = marketInstallLink.value
      ? marketInstallLink.value.registryUrl
      : selectedSource.value;
    return {
      install_method: 'market',
      ...(registryUrl ? { registry_url: registryUrl } : {}),
      market_plugin_id: marketPluginId,
    };
  };

  const performInstallRequest = async ({
    source,
    stepUp,
  }: {
    source: UploadTab;
    stepUp: string;
  }) => {
    if (source === 'file') {
      if (!upload_file.value) {
        throw new Error('Upload file is required.');
      }
      const formData = new FormData();
      formData.append('file', upload_file.value);
      return pluginApi.installUpload(formData, stepUp);
    }

    const marketFields = getMarketInstallSourceFields();
    const urlPayload: Parameters<typeof pluginApi.installUrl>[0] = {
      url: extension_url.value,
      download_url: selectedInstallDownloadUrl.value,
      ...marketFields,
    };
    const githubPayload: Parameters<typeof pluginApi.installGithub>[0] = {
      repository: extension_url.value,
      download_url: selectedInstallDownloadUrl.value,
      ...marketFields,
    };

    return installUsesGithubSource.value
      ? pluginApi.installGithub(githubPayload, stepUp)
      : pluginApi.installUrl(urlPayload, stepUp);
  };

  const finalizeSuccessfulInstall = async (resData: InstallResponseData) => {
    toast(resData.message, 'success');
    closeInstallDialog();
    await getExtensions();
    checkAlreadyInstalled();
    checkUpdate();

    viewReadme({
      name: String(resData.data?.name || ''),
      repo: typeof resData.data?.repo === 'string' ? resData.data.repo : null,
    });

    await checkAndPromptConflicts();
  };

  const newExtension = async () => {
    if (
      installSubmitting.value ||
      selectedMarketInstallPlugin.value?.astrbot_version_supported === false ||
      (marketInstallLink.value && !selectedMarketInstallPlugin.value)
    ) {
      return;
    }
    if (extension_url.value === '' && upload_file.value === null) {
      toast(tm('messages.fillUrlOrFile'), 'error');
      return;
    }

    if (extension_url.value !== '' && upload_file.value !== null) {
      toast(tm('messages.dontFillBoth'), 'error');
      return;
    }
    const source = upload_file.value !== null ? 'file' : 'url';
    installSubmitting.value = true;

    try {
      const stepUp = await requestPluginInstallStepUp();
      const res = await performInstallRequest({
        source,
        stepUp,
      });

      const canContinue = await handleInstallResponse(res.data);
      if (!canContinue) return;

      await finalizeSuccessfulInstall(res.data);
    } catch (err) {
      const message = resolveErrorMessage(err, tm('messages.installFailed'));
      toast(message, 'error');
      await refreshExtensionsAfterInstallFailure();
    } finally {
      installSubmitting.value = false;
    }
  };

  const normalizePlatformList = (platforms: unknown): string[] => {
    if (!Array.isArray(platforms)) return [];
    return platforms.filter((item): item is string => typeof item === 'string');
  };

  const getPlatformDisplayList = (platforms: unknown): string[] => {
    return normalizePlatformList(platforms).map((platformId) =>
      getPlatformDisplayName(platformId),
    );
  };

  const resolveSelectedInstallPlugin = () => {
    if (selectedMarketInstallPlugin.value?.repo === extension_url.value) {
      return selectedMarketInstallPlugin.value;
    }
    for (const plugin of pluginMarketData.value) {
      if (plugin.repo === extension_url.value) {
        return plugin;
      }
    }
    return null;
  };

  const selectedInstallPlugin = computed(() => resolveSelectedInstallPlugin());

  const selectedUpdateExtension = computed(() =>
    getInstalledExtension(
      updateConfirmDialog.extensionName,
      updateConfirmDialog.failedDirName,
    ),
  );

  const selectedUpdateMarketPlugin = computed(() =>
    findMarketPluginForExtension(selectedUpdateExtension.value),
  );

  const selectedUpdateDownloadUrl = computed(() =>
    String(selectedUpdateMarketPlugin.value?.download_url || '').trim(),
  );

  const selectedUpdateSourceUrl = computed(
    () =>
      selectedUpdateDownloadUrl.value ||
      String(
        selectedUpdateExtension.value?.repo ||
          selectedUpdateExtension.value?.install_source?.repo ||
          '',
      ).trim(),
  );

  const updateUsesGithubSource = computed(
    () =>
      !selectedUpdateDownloadUrl.value &&
      isGithubRepoUrl(selectedUpdateSourceUrl.value),
  );

  const loadMarketPlugins = async (forceRefresh = false) => {
    const source = selectedSource.value;
    const data = await commonStore.getPluginCollections(forceRefresh, source);
    if (source !== selectedSource.value) return false;

    pluginMarketData.value = data;
    trimExtensionName();
    checkAlreadyInstalled();
    checkUpdate();
    refreshRandomPlugins();
    return source === selectedSource.value;
  };

  // 刷新插件市场数据
  const refreshPluginMarket = async () => {
    refreshingMarket.value = true;
    loading_.value = true;
    try {
      // 强制刷新插件市场数据
      if (!(await loadMarketPlugins(true))) return;
      currentPage.value = 1; // 重置到第一页

      toast(tm('messages.refreshSuccess'), 'success');
    } catch (err) {
      toast(`${tm('messages.refreshFailed')} ${err}`, 'error');
    } finally {
      refreshingMarket.value = false;
      loading_.value = false;
    }
  };

  // 自定义插件源
  const {
    showSourceDialog,
    showSourceManagerDialog,
    sourceName,
    sourceUrl,
    customSources,
    selectedSource,
    showRemoveSourceDialog,
    sourceToRemove,
    editingSource,
    originalSourceUrl,
    loadCustomSources,
    saveCustomSources,
    addCustomSource,
    openSourceManagerDialog,
    selectPluginSource,
    sourceSelectItems,
    editCustomSource,
    removeCustomSource,
    confirmRemoveSource,
    saveCustomSource,
  } = usePluginSources({ tm, toast, refreshPluginMarket });

  const normalizeRegistryUrl = (value: unknown): string =>
    normalizeInstallUrl(value);

  const selectedSourceBindingCandidate = computed(
    () =>
      sourceBindingDialog.candidates.find(
        (item) => item.key === sourceBindingDialog.selectedKey,
      ) || null,
  );

  const resolvePluginSourceCandidates = async (
    extension: InstalledPlugin,
  ): Promise<{
    candidates: PluginSourceBindingCandidate[];
    selectedKey: string;
  }> => {
    const extensionRepo = normalizeInstallUrl(
      extension.repo || extension.install_source?.repo,
    ).toLowerCase();
    if (!extensionRepo) {
      return { candidates: [], selectedKey: '' };
    }

    await loadCustomSources();
    const sources = [
      { name: tm('market.defaultSource'), url: null },
      ...customSources.value.map((source) => ({
        name: source.name || source.url,
        url: source.url,
      })),
    ];
    const currentMarketPluginId = String(
      extension.install_source?.market_plugin_id || '',
    ).trim();
    const currentRegistryUrl = normalizeRegistryUrl(
      extension.install_source?.registry_url,
    );
    const currentInstallMethod = String(
      extension.install_source?.install_method || '',
    )
      .trim()
      .toLowerCase();
    const seen = new Set<string>();
    const candidates: PluginSourceBindingCandidate[] = [];

    for (const source of sources) {
      let marketPlugins: PluginMarketItem[] = [];
      try {
        marketPlugins = await commonStore.getPluginCollections(
          false,
          source.url || null,
        );
      } catch (error) {
        logger.warn('Failed to load plugin source for binding:', error);
        continue;
      }

      marketPlugins.forEach((plugin) => {
        const marketPluginId = getMarketPluginId(plugin);
        const pluginRepo = normalizeInstallUrl(plugin.repo).toLowerCase();
        if (!marketPluginId || !pluginRepo || pluginRepo !== extensionRepo) {
          return;
        }
        if (currentMarketPluginId && marketPluginId !== currentMarketPluginId) {
          return;
        }

        const registryUrl = normalizeRegistryUrl(source.url);
        const key = `${registryUrl}|${marketPluginId}|${pluginRepo}`;
        if (seen.has(key)) {
          return;
        }
        seen.add(key);
        candidates.push({
          key,
          install_method: 'market',
          registry_url: registryUrl || null,
          registry_name: source.name,
          market_plugin_id: marketPluginId,
          repo: String(plugin.repo || '').trim(),
          download_url: String(plugin.download_url || '').trim(),
          version: String(plugin.version || tm('status.unknown')),
        });
      });
    }

    candidates.push({
      key: `github||${extensionRepo}`,
      install_method: 'github',
      registry_url: null,
      registry_name: tm('dialogs.sourceBinding.repoOption'),
      market_plugin_id: '',
      repo: String(
        extension.repo || extension.install_source?.repo || '',
      ).trim(),
      download_url: '',
      version: '',
    });

    const currentCandidate =
      currentInstallMethod === 'github'
        ? candidates.find(
            (candidate) =>
              candidate.install_method === 'github' &&
              normalizeInstallUrl(candidate.repo).toLowerCase() ===
                extensionRepo,
          )
        : candidates.find((candidate) => {
            return (
              candidate.install_method === 'market' &&
              normalizeRegistryUrl(candidate.registry_url) ===
                currentRegistryUrl &&
              (!currentMarketPluginId ||
                candidate.market_plugin_id === currentMarketPluginId) &&
              normalizeInstallUrl(candidate.repo).toLowerCase() ===
                extensionRepo
            );
          });

    return {
      candidates,
      selectedKey: currentCandidate?.key || candidates[0]?.key || '',
    };
  };

  const openPluginSourceBindingDialog = async (
    extension: InstalledPlugin | null | undefined,
    options: { pendingUpdate?: PendingPluginUpdate | null } = {},
  ) => {
    if (!extension) return;
    sourceBindingDialog.show = true;
    sourceBindingDialog.loading = true;
    sourceBindingDialog.saving = false;
    sourceBindingDialog.extension = extension;
    sourceBindingDialog.candidates = [];
    sourceBindingDialog.selectedKey = '';
    sourceBindingDialog.pendingUpdate = options.pendingUpdate || null;

    try {
      const { candidates, selectedKey } =
        await resolvePluginSourceCandidates(extension);
      if (sourceBindingDialog.extension !== extension) return;
      sourceBindingDialog.candidates = candidates;
      sourceBindingDialog.selectedKey = selectedKey;
    } catch (error) {
      toast(
        resolveErrorMessage(error, tm('messages.sourceResolveFailed')),
        'error',
      );
    } finally {
      if (sourceBindingDialog.extension === extension) {
        sourceBindingDialog.loading = false;
      }
    }
  };

  const closePluginSourceBindingDialog = () => {
    sourceBindingDialog.show = false;
    sourceBindingDialog.loading = false;
    sourceBindingDialog.saving = false;
    sourceBindingDialog.extension = null;
    sourceBindingDialog.candidates = [];
    sourceBindingDialog.selectedKey = '';
    sourceBindingDialog.pendingUpdate = null;
  };

  const continuePendingUpdateAfterBinding = async (
    pendingUpdate: PendingPluginUpdate | null,
  ) => {
    if (!pendingUpdate) return;
    await updateExtension(pendingUpdate.extensionName, {
      skipSourceCheck: true,
      failedDirName: pendingUpdate.failedDirName,
    });
  };

  const confirmPluginSourceBinding = async () => {
    const extension = sourceBindingDialog.extension;
    const candidate = sourceBindingDialog.candidates.find(
      (item) => item.key === sourceBindingDialog.selectedKey,
    );
    if (!extension || !candidate || sourceBindingDialog.saving) {
      return;
    }

    sourceBindingDialog.saving = true;
    try {
      const pendingUpdate = sourceBindingDialog.pendingUpdate;
      const payload: Parameters<typeof pluginApi.bindSource>[1] =
        candidate.install_method === 'github'
          ? { install_method: 'github' }
          : {
              install_method: 'market',
              ...(candidate.registry_url
                ? { registry_url: candidate.registry_url }
                : {}),
              market_plugin_id: candidate.market_plugin_id,
            };
      const res = await pluginApi.bindSource(
        extension.failed
          ? String(extension.root_dir_name || extension.name || '')
          : extension.name,
        payload,
      );
      if (res.data.status === 'error') {
        toast(res.data.message, 'error');
        return;
      }

      toast(res.data.message || tm('messages.sourceBindSuccess'), 'success');
      closePluginSourceBindingDialog();
      await getExtensions({ withLoading: false });
      checkAlreadyInstalled();
      checkUpdate();
      await continuePendingUpdateAfterBinding(pendingUpdate);
    } catch (error) {
      toast(
        resolveErrorMessage(error, tm('messages.operationFailed')),
        'error',
      );
    } finally {
      sourceBindingDialog.saving = false;
    }
  };

  const resolveMarketInstallLink = async (addSource = false) => {
    const request = marketInstallLink.value;
    if (!request || request.loading) return;

    const { pluginId } = request;
    let registryUrl = request.registryUrl;
    const fallback = tm('messages.sourceResolveFailed');
    request.loading = true;
    request.error = '';

    try {
      if (registryUrl) {
        const { data } = await pluginApi.sources();
        if (data.status !== 'ok') throw new Error(data.message || fallback);
        if (marketInstallLink.value !== request) return;
        customSources.value = data.data?.sources || [];
        if (
          normalizeRegistryUrl(data.data?.default_registry_url) === registryUrl
        ) {
          registryUrl = null;
          request.registryUrl = null;
          request.needsSource = false;
        } else {
          request.needsSource = !customSources.value.some(
            (source) => normalizeInstallUrl(source?.url) === registryUrl,
          );
          if (request.needsSource && !addSource) return;
        }
      }

      const plugins = await commonStore.getPluginCollections(true, registryUrl);
      if (marketInstallLink.value !== request) return;
      const plugin = plugins.find(
        (item) => getMarketPluginId(item) === pluginId,
      );
      if (!plugin?.repo) {
        throw new Error(tm('dialogs.install.marketPluginNotFound'));
      }

      let logo = plugin.logo;
      if (registryUrl && logo) {
        try {
          const logoUrl = new URL(logo, registryUrl);
          logo = logoUrl.protocol === 'https:' ? logoUrl.href : '';
        } catch {
          logo = '';
        }
      }

      if (request.needsSource) {
        if (!registryUrl) throw new Error(fallback);
        request.saving = true;
        const { data } = await pluginApi.createSource({
          name: new URL(registryUrl).hostname,
          url: registryUrl,
        });
        if (data.status !== 'ok') throw new Error(data.message || fallback);
        if (marketInstallLink.value !== request) return;
        customSources.value = data.data?.sources || [];
        request.needsSource = false;
        toast(tm('market.sourceAdded'), 'success');
      }

      await handleInstallPlugin({ ...plugin, logo });
    } catch (error) {
      request.error = resolveErrorMessage(error, fallback);
    } finally {
      request.loading = false;
      request.saving = false;
    }
  };

  watch(
    [() => route.fullPath, installSubmitting],
    async () => {
      if (installSubmitting.value || !hasPluginInstallLink(route)) return;
      const { path, hash } = route;
      const link = parsePluginInstallLink(route.query);
      const query = { ...route.query };
      for (const key of PLUGIN_INSTALL_QUERY_KEYS) delete query[key];
      if (await router.replace({ path, query, hash })) return;
      if (route.path !== path) return;
      if (link.error) {
        closeInstallDialog();
        toast(tm(link.error), 'error');
        return;
      }

      resetInstallDialogState();
      cancelDangerInstall();
      if (link.repository) {
        extension_url.value = link.repository;
        uploadTab.value = 'url';
      } else {
        marketInstallLink.value = {
          pluginId: link.pluginId || '',
          registryUrl: link.registryUrl ?? null,
          needsSource: false,
          loading: false,
          saving: false,
          error: '',
        };
      }
      dialog.value = true;
      if (marketInstallLink.value) await resolveMarketInstallLink();
    },
    { immediate: true },
  );

  // 生命周期
  onMounted(async () => {
    if (!syncTabFromHash(getLocationHash()) && !hasPluginInstallLink(route)) {
      await replaceTabRoute(router, route, activeTab.value);
    }
    loading_.value = true;
    try {
      await getExtensions({ withLoading: false });

      // 加载自定义插件源
      await loadCustomSources();

      // 检查是否有 open_config 参数
      const plugin_name = Array.isArray(route.query.open_config)
        ? route.query.open_config[0]
        : route.query.open_config;
      if (plugin_name) {
        logger.log(`Opening config for plugin: ${plugin_name}`);
        void openExtensionConfig(plugin_name);
      }

      await loadMarketPlugins();
    } catch (err) {
      toast(`${tm('messages.getMarketDataFailed')} ${err}`, 'error');
    } finally {
      loading_.value = false;
    }
  });

  // 处理语言切换事件，重新加载插件配置以获取插件的 i18n 数据
  const handleLocaleChange = () => {
    // 如果配置对话框是打开的，重新加载当前插件的配置
    if (configDialog.value && currentConfigPlugin.value) {
      void openExtensionConfig(currentConfigPlugin.value);
    }
  };

  // 监听语言切换事件
  window.addEventListener('astrbot-locale-changed', handleLocaleChange);

  // 清理事件监听器
  onUnmounted(() => {
    window.removeEventListener('astrbot-locale-changed', handleLocaleChange);
    marketInstallLink.value = null;
  });

  // 搜索防抖处理
  let searchDebounceTimer: ReturnType<typeof setTimeout> | null = null;
  watch(marketSearch, (newVal) => {
    if (searchDebounceTimer) {
      clearTimeout(searchDebounceTimer);
    }

    searchDebounceTimer = setTimeout(() => {
      debouncedMarketSearch.value = newVal;
      // 搜索时重置到第一页
      currentPage.value = 1;
    }, 300); // 300ms 防抖延迟
  });

  watch(dialog, (dialogOpen) => {
    if (!dialogOpen) {
      selectedMarketInstallPlugin.value = null;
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

  watch(selectedSource, () => {
    marketCategoryFilter.value = '';
    pluginMarketData.value = [];
  });

  watch(marketCategoryFilter, () => {
    if (activeTab.value === 'market') {
      currentPage.value = 1;
    }
  });

  watch(marketCategoryItems, (newItems) => {
    if (!newItems.some((item) => item.value === marketCategoryFilter.value)) {
      marketCategoryFilter.value = '';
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
    extension_data,
    snack_message,
    snack_show,
    snack_success,
    configDialog,
    configLoading,
    configLoadError,
    configSubmitting,
    canSaveConfig,
    extension_config,
    pluginMarketData,
    curr_namespace,
    updatingAll,
    updateSubmitting,
    readmeDialog,
    updateConfirmDialog,
    sourceBindingDialog,
    selectedSourceBindingCandidate,
    updateAllConfirmDialog,
    updateAllError,
    changelogDialog,
    pluginSearch,
    loading_,
    currentPage,
    marketCategoryFilter,
    marketCategoryItems,
    dangerConfirmDialog,
    selectedDangerPlugin,
    selectedMarketInstallPlugin,
    marketInstallLink,
    installSubmitting,
    resolveMarketInstallLink,
    showUninstallDialog,
    uninstallTarget,
    showSourceDialog,
    showSourceManagerDialog,
    sourceName,
    sourceUrl,
    customSources,
    selectedSource,
    showRemoveSourceDialog,
    sourceToRemove,
    editingSource,
    originalSourceUrl,
    extension_url,
    dialog,
    upload_file,
    uploadTab,
    showPluginFullName,
    marketSearch,
    debouncedMarketSearch,
    refreshingMarket,
    sortBy,
    sortOrder,
    randomPluginNames,
    normalizeStr,
    toPinyinText,
    toInitials,
    filteredExtensions,
    filteredPlugins,
    filteredMarketPlugins,
    sortedPlugins,
    RANDOM_PLUGINS_COUNT,
    randomPlugins,
    shufflePlugins,
    refreshRandomPlugins,
    displayItemsPerPage,
    totalPages,
    paginatedPlugins,
    updatableExtensions,
    toast,
    getExtensions,
    reloadFailedPlugin,
    checkUpdate,
    uninstallExtension,
    requestUninstallPlugin,
    handleUninstallConfirm,
    updateExtension,
    confirmUpdatePlugin,
    showUpdateAllConfirm,
    updateAllExtensions,
    pluginOn,
    pluginOff,
    openExtensionConfig,
    updateConfig,
    updatePluginLogLevel,
    pluginLogLevelSaving,
    showPluginInfo,
    reloadPlugin,
    viewReadme,
    viewChangelog,
    openInstallDialog,
    closeInstallDialog,
    handleInstallPlugin,
    confirmDangerInstall,
    cancelDangerInstall,
    loadCustomSources,
    saveCustomSources,
    addCustomSource,
    openSourceManagerDialog,
    selectPluginSource,
    sourceSelectItems,
    editCustomSource,
    removeCustomSource,
    confirmRemoveSource,
    saveCustomSource,
    openPluginSourceBindingDialog,
    closePluginSourceBindingDialog,
    confirmPluginSourceBinding,
    trimExtensionName,
    checkAlreadyInstalled,
    newExtension,
    normalizePlatformList,
    getPlatformDisplayList,
    resolveSelectedInstallPlugin,
    selectedInstallPlugin,
    selectedInstallDownloadUrl,
    selectedInstallSourceUrl,
    installUsesGithubSource,
    selectedUpdateExtension,
    selectedUpdateMarketPlugin,
    selectedUpdateDownloadUrl,
    selectedUpdateSourceUrl,
    updateUsesGithubSource,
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
