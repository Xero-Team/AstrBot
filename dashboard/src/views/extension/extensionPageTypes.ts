import type { ToastColor } from '@/stores/toast';

export type ExtensionTab =
  'installed' | 'market' | 'mcp' | 'skills' | 'components';
export type UploadTab = 'file' | 'url';
export type SortBy = 'default' | 'stars' | 'downloads' | 'author' | 'updated';
export type SortOrder = 'desc' | 'asc';
export type PluginLogLevel =
  'DEBUG' | 'INFO' | 'WARNING' | 'ERROR' | 'CRITICAL';

export const PLUGIN_LOG_LEVELS: readonly PluginLogLevel[] = [
  'DEBUG',
  'INFO',
  'WARNING',
  'ERROR',
  'CRITICAL',
];

export type ExtensionToast = (
  message: unknown,
  color: ToastColor,
  duration?: number,
) => void;

export type ExtensionTm = (
  key: string,
  params?: Record<string, string | number>,
) => string;

export interface UninstallTarget {
  kind: 'normal' | 'failed';
  id: string;
}

export interface UninstallOptions {
  deleteConfig?: boolean;
  deleteData?: boolean;
  skipConfirm?: boolean;
}

export interface PluginConfigState {
  metadata: Record<string, unknown> | null;
  config: Record<string, unknown>;
  i18n: Record<string, unknown>;
  log_level: PluginLogLevel | null;
}

export interface MarketInstallLinkState {
  pluginId: string;
  registryUrl: string | null;
  needsSource: boolean;
  loading: boolean;
  saving: boolean;
  error: string;
}

export interface PluginRouteInfo {
  name: string;
  repo?: string | null;
}

export interface InstallResponseData {
  status?: string;
  message?: string | null;
  data?: Record<string, unknown>;
}

export interface PendingPluginUpdate {
  extensionName: string;
  failedDirName: string | null;
}

export type PluginSourceBindingInstallMethod = 'market' | 'github';

export interface PluginSourceBindingCandidate {
  key: string;
  install_method: PluginSourceBindingInstallMethod;
  registry_url: string | null;
  registry_name: string;
  market_plugin_id: string;
  repo: string;
  download_url: string;
  version: string;
}
