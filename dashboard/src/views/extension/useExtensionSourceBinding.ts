import { computed, reactive, type Ref } from 'vue';
import { pluginApi } from '@/api/v1';
import type {
  InstalledPlugin,
  PluginMarketItem,
  PluginSourceItem,
} from '@/types/extensions';
import { resolveErrorMessage } from '@/utils/errorUtils';
import { logger } from '@/utils/logger';
import { getMarketPluginId } from '@/utils/marketPluginKey';
import { normalizeInstallUrl } from './extensionPageHelpers';
import type {
  ExtensionTm,
  ExtensionToast,
  PendingPluginUpdate,
  PluginSourceBindingCandidate,
} from './extensionPageTypes';

interface MarketCollectionsLoader {
  getPluginCollections: (
    force?: boolean,
    customSource?: string | null,
  ) => Promise<PluginMarketItem[]>;
}

interface UseExtensionSourceBindingOptions {
  tm: ExtensionTm;
  toast: ExtensionToast;
  commonStore: MarketCollectionsLoader;
  customSources: Ref<PluginSourceItem[]>;
  loadCustomSources: () => Promise<void>;
  getExtensions: (options?: { withLoading?: boolean }) => Promise<void>;
  checkAlreadyInstalled: () => void;
  checkUpdate: () => void;
  updateExtension: (
    extensionName: string,
    options?: { failedDirName?: string | null; skipSourceCheck?: boolean },
  ) => Promise<void>;
}

export function useExtensionSourceBinding(
  options: UseExtensionSourceBindingOptions,
) {
  const {
    tm,
    toast,
    commonStore,
    customSources,
    loadCustomSources,
    getExtensions,
    checkAlreadyInstalled,
    checkUpdate,
    updateExtension,
  } = options;

  const sourceBindingDialog = reactive({
    show: false,
    loading: false,
    saving: false,
    extension: null as InstalledPlugin | null,
    candidates: [] as PluginSourceBindingCandidate[],
    selectedKey: '',
    pendingUpdate: null as PendingPluginUpdate | null,
  });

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

  return {
    sourceBindingDialog,
    selectedSourceBindingCandidate,
    resolvePluginSourceCandidates,
    openPluginSourceBindingDialog,
    closePluginSourceBindingDialog,
    confirmPluginSourceBinding,
  };
}
