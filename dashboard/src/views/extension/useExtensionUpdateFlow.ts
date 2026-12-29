import { computed, reactive, ref, type ComputedRef, type Ref } from 'vue';
import { pluginApi } from '@/api/v1';
import type { InstalledPlugin, PluginMarketItem } from '@/types/extensions';
import { resolveErrorMessage } from '@/utils/errorUtils';
import {
  hasBoundInstallSource,
  isGithubRepoUrl,
  normalizeInstallUrl,
} from './extensionPageHelpers';
import type {
  ExtensionTm,
  ExtensionToast,
  PendingPluginUpdate,
  UninstallOptions,
  UninstallTarget,
} from './extensionPageTypes';

interface UseExtensionUpdateFlowOptions {
  tm: ExtensionTm;
  toast: ExtensionToast;
  pluginMarketData: Ref<PluginMarketItem[]>;
  extension_data: { data: InstalledPlugin[]; message: string };
  updatableExtensions: ComputedRef<InstalledPlugin[]>;
  getExtensions: (options?: { withLoading?: boolean }) => Promise<void>;
  getInstalledExtension: (
    extensionName: string,
    failedDirName?: string | null,
  ) => InstalledPlugin | null;
  requestPluginInstallStepUp: () => Promise<string>;
  openPluginSourceBindingDialog: (
    extension: InstalledPlugin | null | undefined,
    options?: { pendingUpdate?: PendingPluginUpdate | null },
  ) => Promise<void>;
}

export function useExtensionUpdateFlow(options: UseExtensionUpdateFlowOptions) {
  const {
    tm,
    toast,
    pluginMarketData,
    extension_data,
    updatableExtensions,
    getExtensions,
    getInstalledExtension,
    requestPluginInstallStepUp,
    openPluginSourceBindingDialog,
  } = options;

  const updatingAll = ref(false);
  const updateAllError = ref('');
  const updateSubmitting = ref(false);

  const updateConfirmDialog = reactive({
    show: false,
    extensionName: '',
    failedDirName: null as string | null,
    force: false,
  });

  // 更新全部插件确认对话框
  const updateAllConfirmDialog = reactive({
    show: false,
  });

  // 卸载插件确认对话框（列表模式用）
  const showUninstallDialog = ref(false);
  const uninstallTarget = ref<UninstallTarget | null>(null);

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

  return {
    updatingAll,
    updateAllError,
    updateSubmitting,
    updateConfirmDialog,
    updateAllConfirmDialog,
    showUninstallDialog,
    uninstallTarget,
    uninstallExtension,
    requestUninstallPlugin,
    handleUninstallConfirm,
    updateExtension,
    confirmUpdatePlugin,
    showUpdateAllConfirm,
    updateAllExtensions,
    selectedUpdateExtension,
    selectedUpdateMarketPlugin,
    selectedUpdateDownloadUrl,
    selectedUpdateSourceUrl,
    updateUsesGithubSource,
  };
}
