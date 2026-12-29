import { computed, ref, type Ref } from 'vue';
import { pluginApi } from '@/api/v1';
import type { PluginMarketItem, PluginSourceItem } from '@/types/extensions';
import { resolveErrorMessage } from '@/utils/errorUtils';
import { logger } from '@/utils/logger';
import { getMarketPluginId } from '@/utils/marketPluginKey';
import { isGithubRepoUrl, normalizeInstallUrl } from './extensionPageHelpers';
import type {
  ExtensionTm,
  ExtensionToast,
  InstallResponseData,
  MarketInstallLinkState,
  PluginRouteInfo,
  UploadTab,
} from './extensionPageTypes';

interface MarketCollectionsLoader {
  getPluginCollections: (
    force?: boolean,
    customSource?: string | null,
  ) => Promise<PluginMarketItem[]>;
}

interface UseExtensionInstallFlowOptions {
  tm: ExtensionTm;
  toast: ExtensionToast;
  commonStore: MarketCollectionsLoader;
  pluginMarketData: Ref<PluginMarketItem[]>;
  customSources: Ref<PluginSourceItem[]>;
  selectedSource: Ref<string | null>;
  getExtensions: () => Promise<void>;
  checkAlreadyInstalled: () => void;
  checkUpdate: () => void;
  requestPluginInstallStepUp: () => Promise<string>;
  viewReadme: (plugin: PluginRouteInfo) => void;
  checkAndPromptConflicts: () => Promise<void>;
}

export function useExtensionInstallFlow(
  options: UseExtensionInstallFlowOptions,
) {
  const {
    tm,
    toast,
    commonStore,
    pluginMarketData,
    customSources,
    selectedSource,
    getExtensions,
    checkAlreadyInstalled,
    checkUpdate,
    requestPluginInstallStepUp,
    viewReadme,
    checkAndPromptConflicts,
  } = options;

  // 危险插件确认对话框
  const dangerConfirmDialog = ref(false);
  const selectedDangerPlugin = ref<PluginMarketItem | null>(null);
  const selectedMarketInstallPlugin = ref<PluginMarketItem | null>(null);
  const marketInstallLink = ref<MarketInstallLinkState | null>(null);
  const installSubmitting = ref(false);

  const extension_url = ref('');
  const dialog = ref(false);
  const upload_file = ref<File | null>(null);
  const uploadTab = ref<UploadTab>('file');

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
          normalizeInstallUrl(data.data?.default_registry_url) === registryUrl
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

  return {
    dangerConfirmDialog,
    selectedDangerPlugin,
    selectedMarketInstallPlugin,
    marketInstallLink,
    installSubmitting,
    extension_url,
    dialog,
    upload_file,
    uploadTab,
    resetInstallDialogState,
    openInstallDialog,
    closeInstallDialog,
    selectedInstallDownloadUrl,
    selectedInstallSourceUrl,
    installUsesGithubSource,
    handleInstallPlugin,
    confirmDangerInstall,
    cancelDangerInstall,
    newExtension,
    resolveSelectedInstallPlugin,
    selectedInstallPlugin,
    resolveMarketInstallLink,
  };
}
