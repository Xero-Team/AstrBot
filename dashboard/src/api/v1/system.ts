import type { Locale } from '@/i18n/types';

import {
  formDataUploadFile,
  generatedOptions,
  generatedQuery,
  isFormData,
  openApiV1,
  typed,
} from './shared';
import type {
  BackupChunkUploadRequest,
  BackupExportRequest,
  BackupImportRequest,
  BackupRenameRequest,
  BackupUploadInitRequest,
  BackupUploadRequest,
  BackupUploadSessionRequest,
  GhproxyTestRequest,
  PipInstallRequest,
  PypiIndexTestRequest,
  TraceSettingsRequest,
} from './shared';
import type { AxiosRequestConfig } from './shared';
import type { AxiosResponse } from './shared';
import type {
  BackupCheckResult,
  BackupListData,
  BackupListParams,
  BackupTaskProgress,
  BaseStatsData,
  OpenConfig,
  ProviderTokenStatsData,
  PublicVersionData,
  StorageCleanupResult,
  StorageStatus,
  T2iRuntimeStatsData,
  VersionData,
} from './types';

type StartTimeData = {
  start_time?: number | string | null;
};

export const traceApi = {
  history(query?: {
    limit?: number;
    page?: number;
    cursor?: string;
    query?: string;
    errors?: boolean;
    models?: boolean;
    plugins?: boolean;
  }) {
    return typed<OpenConfig>(openApiV1.listTraces({ query }));
  },
  detail(traceId: string) {
    return typed<OpenConfig>(
      openApiV1.getTraceDetail({ path: { trace_id: traceId } }),
    );
  },
  getSettings() {
    return typed<TraceSettingsRequest>(openApiV1.getTraceSettings());
  },
  updateSettings(settings: TraceSettingsRequest) {
    return typed<OpenConfig>(openApiV1.updateTraceSettings({ body: settings }));
  },
};

export const updatesApi = {
  installPip(payload: PipInstallRequest, requestConfig?: AxiosRequestConfig) {
    return typed<OpenConfig>(
      openApiV1.installPipPackage(
        generatedOptions({ body: payload }, requestConfig),
      ),
    );
  },
};

export const backupApi = {
  list(params?: BackupListParams) {
    return typed<BackupListData>(
      openApiV1.listBackups({ query: generatedQuery(params) }),
    );
  },
  create(payload?: BackupExportRequest) {
    return typed<OpenConfig>(openApiV1.createBackup({ body: payload }));
  },
  progress(taskId: string) {
    return typed<BackupTaskProgress>(
      openApiV1.getBackupProgress({ path: { task_id: taskId } }),
    );
  },
  upload(formData: FormData | BackupUploadRequest) {
    const body: BackupUploadRequest = isFormData(formData)
      ? { file: formDataUploadFile(formData) }
      : formData;
    return typed<OpenConfig>(openApiV1.uploadBackup({ body }));
  },
  initUpload(payload: BackupUploadInitRequest) {
    return typed<OpenConfig>(openApiV1.initBackupUpload({ body: payload }));
  },
  uploadChunk(payload: BackupChunkUploadRequest) {
    return typed<OpenConfig>(openApiV1.uploadBackupChunk({ body: payload }));
  },
  completeUpload(payload: BackupUploadSessionRequest) {
    return typed<OpenConfig>(openApiV1.completeBackupUpload({ body: payload }));
  },
  abortUpload(payload: BackupUploadSessionRequest) {
    return typed<OpenConfig>(openApiV1.abortBackupUpload({ body: payload }));
  },
  statusUpload(payload: BackupUploadSessionRequest) {
    return typed<OpenConfig>(openApiV1.statusBackupUpload({ body: payload }));
  },
  check(filename: string) {
    return typed<BackupCheckResult>(
      openApiV1.checkBackup({ path: { filename } }),
    );
  },
  importBackup(filename: string, confirmed = true) {
    const payload: BackupImportRequest = { confirmed };
    return typed<OpenConfig>(
      openApiV1.importBackup({
        path: { filename },
        body: payload,
      }),
    );
  },
  delete(filename: string) {
    return typed<OpenConfig>(openApiV1.deleteBackup({ path: { filename } }));
  },
  rename(filename: string, payload: BackupRenameRequest) {
    return typed<OpenConfig>(
      openApiV1.renameBackup({ path: { filename }, body: payload }),
    );
  },
  download(filename: string) {
    return openApiV1.downloadBackup({
      path: { filename },
      responseType: 'blob',
    }) as Promise<AxiosResponse<Blob>>;
  },
};

export const statsApi = {
  get(offsetSec?: number, sections?: string) {
    return typed<BaseStatsData>(
      openApiV1.getStats({
        query: { offset_sec: offsetSec, sections },
      }),
    );
  },
  providerTokens(days?: number) {
    return typed<ProviderTokenStatsData>(
      openApiV1.getProviderTokenStats({
        query: days === undefined ? undefined : { days },
      }),
    );
  },
  version(requestConfig?: AxiosRequestConfig) {
    return typed<VersionData>(
      openApiV1.getVersion(generatedOptions({}, requestConfig)),
    );
  },
  firstNotice(locale?: Locale) {
    return typed<{ content?: string | null }>(
      openApiV1.getFirstNotice({
        query: locale ? { locale } : undefined,
      }),
    );
  },
  testGhproxy(payload: GhproxyTestRequest) {
    return typed<{ latency?: number }>(
      openApiV1.testGhproxyConnection({ body: payload }),
    );
  },
  testPypiIndex(payload: PypiIndexTestRequest) {
    return typed<{ latency?: number }>(
      openApiV1.testPypiIndexConnection({ body: payload }),
    );
  },
  measurePypiIndexSpeed(payload: PypiIndexTestRequest) {
    return typed<{ speed?: number; bytes?: number; duration?: number }>(
      openApiV1.measurePypiIndexSpeed({ body: payload }),
    );
  },
  startTime(requestConfig?: AxiosRequestConfig) {
    return typed<StartTimeData>(
      openApiV1.getStartTime(generatedOptions({}, requestConfig)),
    );
  },
  t2iRuntime() {
    return typed<T2iRuntimeStatsData>(openApiV1.getT2iRuntimeStats());
  },
  restart(requestConfig?: AxiosRequestConfig) {
    return typed<OpenConfig>(
      openApiV1.restartCore(generatedOptions({}, requestConfig)),
    );
  },
  storage() {
    return typed<StorageStatus>(openApiV1.getStorageStatus());
  },
  cleanupStorage(target: 'logs' | 'cache' | 'traces' | 'all' = 'all') {
    return typed<StorageCleanupResult>(
      openApiV1.cleanupStorage({
        body: target ? { target } : undefined,
      }),
    );
  },
};

export const publicApi = {
  versions(requestConfig?: AxiosRequestConfig) {
    return typed<PublicVersionData>(
      openApiV1.getPublicVersions(generatedOptions({}, requestConfig)),
    );
  },
};

export const changelogApi = {
  listVersions() {
    return typed<{ versions?: string[] }>(openApiV1.listChangelogVersions());
  },
  get(version: string) {
    return typed<{ content?: string }>(
      openApiV1.getChangelog({ path: { version } }),
    );
  },
};
