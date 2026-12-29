import { computed, reactive, ref } from 'vue';
import { pluginApi } from '@/api/v1';
import type { InstalledPlugin } from '@/types/extensions';
import { resolveErrorMessage } from '@/utils/errorUtils';
import {
  PLUGIN_LOG_LEVELS,
  type ExtensionTm,
  type ExtensionToast,
  type PluginConfigState,
  type PluginLogLevel,
} from './extensionPageTypes';

interface UseExtensionPluginConfigOptions {
  tm: ExtensionTm;
  toast: ExtensionToast;
  getExtensions: (options?: { withLoading?: boolean }) => Promise<void>;
  checkAndPromptConflicts: () => Promise<void>;
}

export function useExtensionPluginConfig(
  options: UseExtensionPluginConfigOptions,
) {
  const { tm, toast, getExtensions, checkAndPromptConflicts } = options;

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
  const curr_namespace = ref('');
  const currentConfigPlugin = ref('');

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

  return {
    configDialog,
    configLoading,
    configLoadError,
    configSubmitting,
    canSaveConfig,
    extension_config,
    pluginLogLevelSaving,
    curr_namespace,
    currentConfigPlugin,
    openExtensionConfig,
    updatePluginLogLevel,
    updateConfig,
    pluginOn,
    pluginOff,
    reloadPlugin,
  };
}
