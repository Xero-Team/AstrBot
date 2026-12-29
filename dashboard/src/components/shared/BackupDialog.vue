<template>
  <v-dialog
    v-model="isOpen"
    persistent
    max-width="700"
    scrollable
    :aria-label="t('features.settings.backup.dialog.title')"
  >
    <v-card>
      <v-card-title class="d-flex align-center">
        <v-icon class="mr-2">mdi-backup-restore</v-icon>
        {{ t('features.settings.backup.dialog.title') }}
      </v-card-title>

      <v-card-text class="pa-6">
        <!-- 选项卡 -->
        <v-tabs v-model="activeTab" color="primary" class="mb-4">
          <v-tab value="export">
            <v-icon class="mr-2">mdi-export</v-icon>
            {{ t('features.settings.backup.tabs.export') }}
          </v-tab>
          <v-tab value="import">
            <v-icon class="mr-2">mdi-import</v-icon>
            {{ t('features.settings.backup.tabs.import') }}
          </v-tab>
          <v-tab value="list">
            <v-icon class="mr-2">mdi-format-list-bulleted</v-icon>
            {{ t('features.settings.backup.tabs.list') }}
          </v-tab>
        </v-tabs>

        <v-window v-model="activeTab">
          <!-- 导出标签页 -->
          <v-window-item value="export">
            <div v-if="exportStatus === 'idle'" class="text-center py-8">
              <v-icon size="64" color="primary" class="mb-4"
                >mdi-cloud-upload</v-icon
              >
              <h3 class="mb-4">
                {{ t('features.settings.backup.export.title') }}
              </h3>
              <p class="mb-4 text-grey">
                {{ t('features.settings.backup.export.description') }}
              </p>
              <v-alert type="info" variant="tonal" class="mb-4 text-left">
                <template #prepend>
                  <v-icon>mdi-information</v-icon>
                </template>
                {{ t('features.settings.backup.export.includes') }}
              </v-alert>
              <v-btn
                color="primary"
                size="large"
                :loading="isExportProcessing"
                @click="startExport"
              >
                <v-icon class="mr-2">mdi-export</v-icon>
                {{ t('features.settings.backup.export.button') }}
              </v-btn>
            </div>

            <div
              v-else-if="exportStatus === 'processing'"
              class="text-center py-8"
            >
              <v-progress-circular
                indeterminate
                color="primary"
                size="64"
                class="mb-4"
              ></v-progress-circular>
              <h3 class="mb-4">
                {{ t('features.settings.backup.export.processing') }}
              </h3>
              <p class="text-grey">
                {{
                  exportProgress.message ||
                  t('features.settings.backup.export.wait')
                }}
              </p>
              <v-progress-linear
                :model-value="exportProgress.current"
                :max="exportProgress.total"
                class="mt-4"
                color="primary"
              ></v-progress-linear>
            </div>

            <div
              v-else-if="exportStatus === 'completed'"
              class="text-center py-8"
            >
              <v-icon size="64" color="success" class="mb-4"
                >mdi-check-circle</v-icon
              >
              <h3 class="mb-4">
                {{ t('features.settings.backup.export.completed') }}
              </h3>
              <p class="mb-4">{{ exportResult?.filename }}</p>
              <v-btn
                color="primary"
                class="mr-2"
                @click="downloadBackup(exportResult?.filename)"
              >
                <v-icon class="mr-2">mdi-download</v-icon>
                {{ t('features.settings.backup.export.download') }}
              </v-btn>
              <v-btn variant="text" @click="resetExport">
                {{ t('features.settings.backup.export.another') }}
              </v-btn>
            </div>

            <div v-else-if="exportStatus === 'failed'" class="text-center py-8">
              <v-icon size="64" color="error" class="mb-4"
                >mdi-alert-circle</v-icon
              >
              <h3 class="mb-4">
                {{ t('features.settings.backup.export.failed') }}
              </h3>
              <v-alert type="error" variant="tonal" class="mb-4">
                {{ exportError }}
              </v-alert>
              <v-btn color="primary" @click="resetExport">
                {{ t('features.settings.backup.export.retry') }}
              </v-btn>
            </div>
          </v-window-item>

          <!-- 导入标签页 -->
          <v-window-item value="import">
            <!-- 步骤1: 选择文件 -->
            <div v-if="importStatus === 'idle'" class="py-4">
              <v-alert type="warning" variant="tonal" class="mb-4">
                <template #prepend>
                  <v-icon>mdi-alert</v-icon>
                </template>
                {{ t('features.settings.backup.import.warning') }}
              </v-alert>

              <v-file-input
                v-model="importFile"
                :label="t('features.settings.backup.import.selectFile')"
                accept=".zip"
                prepend-icon="mdi-file-upload"
                show-size
                class="mb-4"
              ></v-file-input>

              <div class="d-flex justify-center">
                <v-btn
                  color="primary"
                  size="large"
                  :disabled="!importFile"
                  :loading="isImportUploading"
                  @click="uploadAndCheck"
                >
                  <v-icon class="mr-2">mdi-upload</v-icon>
                  {{ t('features.settings.backup.import.uploadAndCheck') }}
                </v-btn>
              </div>
            </div>

            <!-- 步骤1.5: 上传中 -->
            <div
              v-else-if="importStatus === 'uploading'"
              class="text-center py-8"
            >
              <v-icon size="64" color="primary" class="mb-4"
                >mdi-cloud-upload</v-icon
              >
              <h3 class="mb-4">
                {{ t('features.settings.backup.import.uploading') }}
              </h3>
              <p class="text-grey mb-2">
                {{
                  uploadProgress.message ||
                  t('features.settings.backup.import.uploadWait')
                }}
              </p>
              <p class="text-grey-darken-1 mb-4">
                {{ formatFileSize(uploadProgress.uploaded) }} /
                {{ formatFileSize(uploadProgress.total) }} ({{
                  uploadProgress.percent
                }}%)
              </p>
              <v-progress-linear
                :model-value="uploadProgress.percent"
                :max="100"
                class="mt-2"
                color="primary"
                height="8"
                rounded
              ></v-progress-linear>
            </div>

            <!-- 步骤2: 确认导入 -->
            <div v-else-if="importStatus === 'confirm'" class="py-4">
              <v-alert :type="versionAlertType" variant="tonal" class="mb-4">
                <template #prepend>
                  <v-icon>{{ versionAlertIcon }}</v-icon>
                </template>
                <div class="confirm-message">
                  <div class="text-title-small mb-2">
                    {{ versionAlertTitle }}
                  </div>
                  <div class="mb-2">
                    <strong
                      >{{
                        t(
                          'features.settings.backup.import.version.backupVersion',
                        )
                      }}:</strong
                    >
                    {{ checkResult?.backup_version }}<br />
                    <strong
                      >{{
                        t(
                          'features.settings.backup.import.version.currentVersion',
                        )
                      }}:</strong
                    >
                    {{ checkResult?.current_version }}
                  </div>
                  <div
                    v-if="
                      checkResult?.backup_time &&
                      checkResult?.backup_time !== '未知'
                    "
                    class="mb-2"
                  >
                    <strong
                      >{{
                        t('features.settings.backup.import.version.backupTime')
                      }}:</strong
                    >
                    {{ formatISODate(checkResult?.backup_time) }}
                  </div>
                  <div class="backup-version-alert mt-3">
                    {{ versionAlertMessage }}
                  </div>
                </div>
              </v-alert>

              <!-- 备份摘要 -->
              <v-card
                v-if="checkResult?.backup_summary"
                variant="outlined"
                class="mb-4"
              >
                <v-card-title class="text-subtitle-1">
                  <v-icon class="mr-2">mdi-package-variant</v-icon>
                  {{ t('features.settings.backup.import.backupContents') }}
                </v-card-title>
                <v-card-text>
                  <div class="d-flex flex-wrap ga-2">
                    <v-chip
                      v-if="checkResult.backup_summary.tables?.length"
                      size="small"
                      color="primary"
                      variant="tonal"
                      :ripple="false"
                      class="non-interactive-chip"
                    >
                      {{ checkResult.backup_summary.tables.length }}
                      {{ t('features.settings.backup.import.tables') }}
                    </v-chip>
                    <v-chip
                      v-if="checkResult.backup_summary.has_knowledge_bases"
                      size="small"
                      color="success"
                      variant="tonal"
                      :ripple="false"
                      class="non-interactive-chip"
                    >
                      {{ t('features.settings.backup.import.knowledgeBases') }}
                    </v-chip>
                    <v-chip
                      v-if="checkResult.backup_summary.has_config"
                      size="small"
                      color="info"
                      variant="tonal"
                      :ripple="false"
                      class="non-interactive-chip"
                    >
                      {{ t('features.settings.backup.import.configFiles') }}
                    </v-chip>
                    <v-chip
                      v-for="dir in checkResult.backup_summary.directories ||
                      []"
                      :key="dir"
                      size="small"
                      color="warning"
                      variant="tonal"
                      :ripple="false"
                      class="non-interactive-chip"
                    >
                      {{ dir }}
                    </v-chip>
                  </div>
                </v-card-text>
              </v-card>

              <!-- 警告信息 -->
              <v-alert
                v-if="checkResult?.warnings?.length"
                type="warning"
                variant="tonal"
                class="mb-4"
              >
                <div v-for="(warning, idx) in checkResult.warnings" :key="idx">
                  {{ warning }}
                </div>
              </v-alert>

              <div
                class="backup-dialog__actions d-flex justify-center align-center mt-4"
              >
                <v-btn variant="outlined" size="large" @click="resetImport">
                  <v-icon class="mr-2">mdi-close</v-icon>
                  {{ t('core.common.cancel') }}
                </v-btn>
                <v-btn
                  v-if="checkResult?.can_import"
                  color="error"
                  size="large"
                  variant="flat"
                  @click="confirmImport"
                >
                  <v-icon class="mr-2">mdi-alert</v-icon>
                  {{ t('features.settings.backup.import.confirmImport') }}
                </v-btn>
              </div>
            </div>

            <!-- 步骤3: 导入进行中 -->
            <div
              v-else-if="importStatus === 'processing'"
              class="text-center py-8"
            >
              <v-progress-circular
                indeterminate
                color="primary"
                size="64"
                class="mb-4"
              ></v-progress-circular>
              <h3 class="mb-4">
                {{ t('features.settings.backup.import.processing') }}
              </h3>
              <p class="text-grey">
                {{
                  importProgress.message ||
                  t('features.settings.backup.import.wait')
                }}
              </p>
              <v-progress-linear
                :model-value="importProgress.current"
                :max="importProgress.total"
                class="mt-4"
                color="primary"
              ></v-progress-linear>
            </div>

            <div
              v-else-if="importStatus === 'completed'"
              class="text-center py-8"
            >
              <v-icon size="64" color="success" class="mb-4"
                >mdi-check-circle</v-icon
              >
              <h3 class="mb-4">
                {{ t('features.settings.backup.import.completed') }}
              </h3>
              <v-alert type="info" variant="tonal" class="mb-4">
                {{ t('features.settings.backup.import.restartRequired') }}
              </v-alert>
              <v-btn color="primary" class="mr-2" @click="restartAstrBot">
                <v-icon class="mr-2">mdi-restart</v-icon>
                {{ t('features.settings.backup.import.restartNow') }}
              </v-btn>
              <v-btn variant="text" @click="resetImport">
                {{ t('core.common.close') }}
              </v-btn>
            </div>

            <div v-else-if="importStatus === 'failed'" class="text-center py-8">
              <v-icon size="64" color="error" class="mb-4"
                >mdi-alert-circle</v-icon
              >
              <h3 class="mb-4">
                {{ t('features.settings.backup.import.failed') }}
              </h3>
              <v-alert type="error" variant="tonal" class="mb-4">
                {{ importError }}
              </v-alert>
              <v-btn
                v-if="chunkedUploader.canResume.value"
                color="primary"
                class="mr-2"
                @click="resumeImportUpload"
              >
                {{ t('features.settings.backup.import.resumeUpload') }}
              </v-btn>
              <v-btn color="primary" @click="resetImport">
                {{ t('features.settings.backup.import.retry') }}
              </v-btn>
            </div>
          </v-window-item>

          <!-- 备份列表标签页 -->
          <v-window-item value="list">
            <div v-if="loadingList" class="text-center py-8">
              <v-progress-circular
                indeterminate
                color="primary"
              ></v-progress-circular>
            </div>

            <div v-else-if="backupList.length === 0" class="text-center py-8">
              <v-icon size="64" color="on-surface-variant" class="mb-4"
                >mdi-folder-open-outline</v-icon
              >
              <p class="text-grey">
                {{ t('features.settings.backup.list.empty') }}
              </p>
            </div>

            <v-list v-else lines="two">
              <v-list-item v-for="backup in backupList" :key="backup.filename">
                <template #prepend>
                  <v-icon
                    :color="backup.type === 'uploaded' ? 'orange' : 'primary'"
                  >
                    {{
                      backup.type === 'uploaded' ? 'mdi-upload' : 'mdi-zip-box'
                    }}
                  </v-icon>
                </template>

                <v-list-item-title>{{ backup.filename }}</v-list-item-title>
                <v-list-item-subtitle>
                  {{ formatFileSize(backup.size) }} ·
                  {{ formatDate(backup.created_at) }}
                  <v-chip
                    size="x-small"
                    color="primary"
                    variant="tonal"
                    class="ml-2"
                  >
                    v{{ backup.astrbot_version }}
                  </v-chip>
                  <v-chip
                    v-if="backup.type === 'uploaded'"
                    size="x-small"
                    color="warning"
                    variant="tonal"
                    class="ml-1"
                  >
                    {{ t('features.settings.backup.list.uploaded') }}
                  </v-chip>
                </v-list-item-subtitle>

                <template #append>
                  <v-btn
                    icon="mdi-restore"
                    variant="text"
                    size="small"
                    color="success"
                    :title="t('features.settings.backup.list.restore')"
                    @click="restoreFromList(backup.filename)"
                  ></v-btn>
                  <v-btn
                    icon="mdi-pencil"
                    variant="text"
                    size="small"
                    :title="t('features.settings.backup.list.rename')"
                    @click="openRenameDialog(backup.filename)"
                  ></v-btn>
                  <v-btn
                    icon="mdi-download"
                    variant="text"
                    size="small"
                    :aria-label="t('features.settings.backup.export.download')"
                    @click="downloadBackup(backup.filename)"
                  ></v-btn>
                  <v-btn
                    icon="mdi-delete"
                    variant="text"
                    size="small"
                    color="error"
                    :aria-label="t('core.common.delete')"
                    @click="deleteBackup(backup.filename)"
                  ></v-btn>
                </template>
              </v-list-item>
            </v-list>

            <div class="d-flex justify-center mt-4">
              <v-btn color="primary" variant="text" @click="loadBackupList">
                <v-icon class="mr-2">mdi-refresh</v-icon>
                {{ t('features.settings.backup.list.refresh') }}
              </v-btn>
            </div>

            <!-- 提示信息 -->
            <p class="text-caption text-grey text-center mt-4">
              <v-icon size="small" class="mr-1">mdi-information-outline</v-icon>
              {{ t('features.settings.backup.list.ftpHint') }}
            </p>
          </v-window-item>
        </v-window>
      </v-card-text>

      <v-card-actions class="px-6 py-4">
        <v-spacer></v-spacer>
        <v-btn variant="text" :disabled="isProcessing" @click="handleClose">
          {{ t('core.common.close') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>

  <!-- 重命名对话框 -->
  <v-dialog
    v-model="renameDialogOpen"
    max-width="450"
    persistent
    :aria-label="t('features.settings.backup.list.renameTitle')"
  >
    <v-card>
      <v-card-title>
        <v-icon class="mr-2">mdi-pencil</v-icon>
        {{ t('features.settings.backup.list.renameTitle') }}
      </v-card-title>
      <v-card-text>
        <v-text-field
          v-model="renameNewName"
          :label="t('features.settings.backup.list.newName')"
          :rules="[renameValidationRule]"
          :error-messages="renameError"
          variant="outlined"
          density="comfortable"
          autofocus
          @keyup.enter="confirmRename"
        >
          <template #append-inner>
            <span class="text-grey">.zip</span>
          </template>
        </v-text-field>
        <p class="text-caption text-grey mt-1">
          {{ t('features.settings.backup.list.renameHint') }}
        </p>
      </v-card-text>
      <v-card-actions>
        <v-spacer></v-spacer>
        <v-btn variant="text" @click="closeRenameDialog">
          {{ t('core.common.cancel') }}
        </v-btn>
        <v-btn
          color="primary"
          variant="flat"
          :loading="renameLoading"
          :disabled="!renameNewName || !!renameError"
          @click="confirmRename"
        >
          {{ t('core.common.confirm') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>

  <WaitingForRestart ref="wfr"></WaitingForRestart>
  <DashboardStepUpDialog
    v-model="stepUpDialogOpen"
    :loading="stepUpLoading"
    :error-message="stepUpErrorMessage"
    @confirm="submitStepUp"
    @cancel="cancelStepUp"
  />
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue';
import { backupApi } from '@/api/v1';
import type {
  BackupCheckResult,
  BackupExportResult,
  BackupListItem,
  BackupProgress,
} from '@/api/v1/types';
import { useChunkedUpload } from '@/composables/useChunkedUpload';
import { useI18n } from '@/i18n/composables';
import { askForConfirmation, useConfirmDialog } from '@/utils/confirmDialog';
import { restartAstrBot as restartAstrBotRuntime } from '@/utils/restartAstrBot';
import WaitingForRestart from './WaitingForRestart.vue';
import DashboardStepUpDialog from './DashboardStepUpDialog.vue';
import { useDashboardStepUp } from '@/composables/useDashboardStepUp';

const { t } = useI18n();

const confirmDialog = useConfirmDialog();

function getRequestErrorMessage(error: unknown, fallback: string): string {
  const err = error as {
    response?: { data?: { message?: unknown } };
    message?: unknown;
  } | null;
  const responseMessage = err?.response?.data?.message;
  if (responseMessage) return String(responseMessage);
  if (err?.message) return String(err.message);
  return fallback;
}

const isOpen = ref(false);
const activeTab = ref('export');
const wfr = ref(null);
const {
  dialogOpen: stepUpDialogOpen,
  loading: stepUpLoading,
  errorMessage: stepUpErrorMessage,
  requestStepUp,
  submitStepUp,
  cancelStepUp,
} = useDashboardStepUp();

// 导出状态
const exportStatus = ref<string>('idle'); // idle, processing, completed, failed
const exportTaskId = ref<string | null>(null);
const exportProgress = ref<BackupProgress>({
  current: 0,
  total: 100,
  message: '',
});
const exportResult = ref<BackupExportResult | null>(null);
const exportError = ref('');

// 导入状态
const importStatus = ref<string>('idle'); // idle, uploading, confirm, processing, completed, failed
const importFile = ref<File | File[] | null>(null);
const importTaskId = ref<string | null>(null);
const importProgress = ref<BackupProgress>({
  current: 0,
  total: 100,
  message: '',
});
const importError = ref('');
const uploadedFilename = ref(''); // 已上传的文件名
const checkResult = ref<BackupCheckResult | null>(null); // 预检查结果

const chunkedUploader = useChunkedUpload({
  initUpload: (payload) => backupApi.initUpload(payload),
  uploadChunk: (payload) =>
    backupApi.uploadChunk({
      upload_id: payload.upload_id,
      chunk_index: payload.chunk_index,
      chunk: payload.chunk,
    }),
  completeUpload: (payload) => backupApi.completeUpload(payload),
  abortUpload: (payload) => backupApi.abortUpload(payload),
  statusUpload: (payload) => backupApi.statusUpload(payload),
});
const uploadProgress = computed(() => ({
  uploaded: chunkedUploader.uploadedBytes.value,
  total: chunkedUploader.totalBytes.value,
  percent: chunkedUploader.percent.value,
  message: uploadProgressMessage.value,
}));
const uploadProgressMessage = ref('');

// 备份列表
const loadingList = ref(false);
const backupList = ref<BackupListItem[]>([]);

// 重命名对话框状态
const renameDialogOpen = ref(false);
const renameOldFilename = ref('');
const renameNewName = ref('');
const renameLoading = ref(false);
const renameError = ref('');

// 计算属性
const isExportProcessing = computed(() => exportStatus.value === 'processing');
const isImportUploading = computed(() => importStatus.value === 'uploading');
const isProcessing = computed(() => {
  return (
    exportStatus.value === 'processing' ||
    importStatus.value === 'processing' ||
    importStatus.value === 'uploading'
  );
});

// 版本检查相关的计算属性
const versionAlertType = computed(() => {
  const status = checkResult.value?.version_status;
  if (status === 'major_diff') return 'error';
  if (status === 'minor_diff') return 'warning';
  return 'info';
});

const versionAlertIcon = computed(() => {
  const status = checkResult.value?.version_status;
  if (status === 'major_diff') return 'mdi-close-circle';
  if (status === 'minor_diff') return 'mdi-alert';
  return 'mdi-check-circle';
});

const versionAlertTitle = computed(() => {
  const status = checkResult.value?.version_status;
  if (status === 'major_diff')
    return t('features.settings.backup.import.version.majorDiffTitle');
  if (status === 'minor_diff')
    return t('features.settings.backup.import.version.minorDiffTitle');
  return t('features.settings.backup.import.version.matchTitle');
});

const versionAlertMessage = computed(() => {
  const status = checkResult.value?.version_status;
  if (status === 'major_diff')
    return t('features.settings.backup.import.version.majorDiffMessage');
  if (status === 'minor_diff')
    return t('features.settings.backup.import.version.minorDiffMessage');
  return t('features.settings.backup.import.version.matchMessage');
});

// 监听对话框打开
watch(isOpen, (newVal) => {
  if (newVal) {
    void loadBackupList();
  } else {
    void resetAll();
  }
});

// 监听标签页切换
watch(activeTab, (newVal) => {
  if (newVal === 'list') {
    void loadBackupList();
  }
});

// 加载备份列表
const loadBackupList = async () => {
  loadingList.value = true;
  try {
    const response = await backupApi.list();
    if (response.data.status === 'ok') {
      const data = response.data.data;
      backupList.value = data.items || [];
    }
  } catch (error) {
    console.error('Failed to load backup list:', error);
  } finally {
    loadingList.value = false;
  }
};

// 开始导出
const startExport = async () => {
  exportStatus.value = 'processing';
  exportProgress.value = { current: 0, total: 100, message: '' };

  try {
    const response = await backupApi.create();
    if (response.data.status === 'ok') {
      exportTaskId.value = response.data.data.task_id as string;
      void pollExportProgress();
    } else {
      throw new Error(response.data.message as string);
    }
  } catch (error) {
    exportStatus.value = 'failed';
    exportError.value = getRequestErrorMessage(error, 'Export failed');
  }
};

// 轮询导出进度
const pollExportProgress = async () => {
  if (!exportTaskId.value) return;

  try {
    const response = await backupApi.progress(exportTaskId.value);

    if (response.data.status === 'ok') {
      const data = response.data.data;

      if (data.status === 'processing' && data.progress) {
        exportProgress.value = {
          current: data.progress.current || 0,
          total: data.progress.total || 100,
          message: data.progress.message || '',
        };
        setTimeout(pollExportProgress, 1000);
      } else if (data.status === 'completed') {
        exportStatus.value = 'completed';
        exportResult.value = data.result ?? null;
        void loadBackupList();
      } else if (data.status === 'failed') {
        exportStatus.value = 'failed';
        exportError.value = data.error || 'Export failed';
      } else {
        setTimeout(pollExportProgress, 1000);
      }
    }
  } catch (error) {
    exportStatus.value = 'failed';
    exportError.value = getRequestErrorMessage(
      error,
      'Failed to get export progress',
    );
  }
};

// 重置导出状态
const resetExport = () => {
  exportStatus.value = 'idle';
  exportTaskId.value = null;
  exportProgress.value = { current: 0, total: 100, message: '' };
  exportResult.value = null;
  exportError.value = '';
};

const finishUploadedBackup = async (result: unknown) => {
  const { filename } = result as BackupExportResult;
  uploadedFilename.value = filename;
  uploadProgressMessage.value = t('features.settings.backup.import.checking');
  const checkResponse = await backupApi.check(uploadedFilename.value);
  if (checkResponse.data.status !== 'ok') {
    throw new Error(checkResponse.data.message as string);
  }
  const checkData = checkResponse.data.data;
  checkResult.value = checkData;
  if (!checkData.valid) {
    importStatus.value = 'failed';
    importError.value =
      checkData.error || t('features.settings.backup.import.invalidBackup');
    return;
  }
  importStatus.value = 'confirm';
};

const uploadAndCheck = async () => {
  const selected = Array.isArray(importFile.value)
    ? importFile.value[0]
    : importFile.value;
  if (!selected) return;

  importStatus.value = 'uploading';
  uploadProgressMessage.value = t('features.settings.backup.import.uploadInit');
  const result = await chunkedUploader.start(selected);
  if (!result) {
    importStatus.value = 'failed';
    importError.value = chunkedUploader.errorMessage.value || 'Upload failed';
    return;
  }
  try {
    uploadProgressMessage.value = t(
      'features.settings.backup.import.uploadComplete',
    );
    await finishUploadedBackup(result);
  } catch (error) {
    importStatus.value = 'failed';
    importError.value = getRequestErrorMessage(error, 'Upload failed');
  }
};

const resumeImportUpload = async () => {
  importStatus.value = 'uploading';
  uploadProgressMessage.value = t(
    'features.settings.backup.import.uploadingChunks',
  );
  const result = await chunkedUploader.resume();
  if (!result) {
    importStatus.value = 'failed';
    importError.value = chunkedUploader.errorMessage.value || 'Upload failed';
    return;
  }
  try {
    await finishUploadedBackup(result);
  } catch (error) {
    importStatus.value = 'failed';
    importError.value = getRequestErrorMessage(error, 'Upload failed');
  }
};

// 确认导入
const confirmImport = async () => {
  if (!uploadedFilename.value) return;

  importStatus.value = 'processing';
  importProgress.value = { current: 0, total: 100, message: '' };

  try {
    const response = await backupApi.importBackup(uploadedFilename.value, true);

    if (response.data.status === 'ok') {
      importTaskId.value = response.data.data.task_id as string;
      void pollImportProgress();
    } else {
      throw new Error(response.data.message as string);
    }
  } catch (error) {
    importStatus.value = 'failed';
    importError.value = getRequestErrorMessage(error, 'Import failed');
  }
};

// 轮询导入进度
const pollImportProgress = async () => {
  if (!importTaskId.value) return;

  try {
    const response = await backupApi.progress(importTaskId.value);

    if (response.data.status === 'ok') {
      const data = response.data.data;

      if (data.status === 'processing' && data.progress) {
        importProgress.value = {
          current: data.progress.current || 0,
          total: data.progress.total || 100,
          message: data.progress.message || '',
        };
        setTimeout(pollImportProgress, 1000);
      } else if (data.status === 'completed') {
        importStatus.value = 'completed';
      } else if (data.status === 'failed') {
        importStatus.value = 'failed';
        importError.value = data.error || 'Import failed';
      } else {
        setTimeout(pollImportProgress, 1000);
      }
    }
  } catch (error) {
    importStatus.value = 'failed';
    importError.value = getRequestErrorMessage(
      error,
      'Failed to get import progress',
    );
  }
};

// 重置导入状态
const resetImport = async () => {
  if (importStatus.value === 'uploading') {
    await chunkedUploader.cancel();
  } else {
    chunkedUploader.reset();
  }

  importStatus.value = 'idle';
  importFile.value = null;
  importTaskId.value = null;
  importProgress.value = { current: 0, total: 100, message: '' };
  importError.value = '';
  uploadedFilename.value = '';
  checkResult.value = null;
  uploadProgressMessage.value = '';
};

// Download through the authenticated API client so the Dashboard token never
// appears in a URL, browser history, or a referrer header.
const downloadBackup = async (filename?: string) => {
  if (!filename) return;
  try {
    const response = await backupApi.download(filename);
    const url = URL.createObjectURL(response.data);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    link.style.display = 'none';
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  } catch (error) {
    alert(getRequestErrorMessage(error, 'Download failed'));
  }
};

// 从列表中恢复备份
const restoreFromList = async (filename: string) => {
  // 切换到导入标签页并设置文件名
  uploadedFilename.value = filename;

  // 预检查
  try {
    const checkResponse = await backupApi.check(filename);

    if (checkResponse.data.status !== 'ok') {
      throw new Error(checkResponse.data.message as string);
    }

    const checkData = checkResponse.data.data;
    checkResult.value = checkData;

    if (!checkData.valid) {
      alert(
        checkData.error || t('features.settings.backup.import.invalidBackup'),
      );
      return;
    }

    // 切换到导入标签页并显示确认
    activeTab.value = 'import';
    importStatus.value = 'confirm';
  } catch (error) {
    alert(getRequestErrorMessage(error, 'Check failed'));
  }
};

// 删除备份
const deleteBackup = async (filename: string) => {
  if (
    !(await askForConfirmation(
      t('features.settings.backup.list.confirmDelete'),
      confirmDialog,
    ))
  )
    return;

  try {
    const response = await backupApi.delete(filename);
    if (response.data.status === 'ok') {
      void loadBackupList();
    } else {
      alert(response.data.message || 'Delete failed');
    }
  } catch (error) {
    const err = error as { message?: string };
    alert(err.message || 'Delete failed');
  }
};

// 重命名相关函数
const openRenameDialog = (filename: string) => {
  renameOldFilename.value = filename;
  // 移除 .zip 后缀，只显示文件名部分
  renameNewName.value = filename.replace(/\.zip$/i, '');
  renameError.value = '';
  renameDialogOpen.value = true;
};

const closeRenameDialog = () => {
  renameDialogOpen.value = false;
  renameOldFilename.value = '';
  renameNewName.value = '';
  renameError.value = '';
};

// 文件名验证规则
const renameValidationRule = (value: string): string | true => {
  if (!value) return t('features.settings.backup.list.renameRequired');
  // 检查是否包含非法字符
  if (/[\\/:*?"<>|]/.test(value)) {
    return t('features.settings.backup.list.renameInvalidChars');
  }
  // 检查是否包含路径遍历字符
  if (value.includes('..')) {
    return t('features.settings.backup.list.renameInvalidChars');
  }
  return true;
};

const confirmRename = async () => {
  if (!renameNewName.value || renameError.value) return;

  // 前端验证
  const validationResult = renameValidationRule(renameNewName.value);
  if (validationResult !== true) {
    renameError.value = validationResult;
    return;
  }

  renameLoading.value = true;
  renameError.value = '';

  try {
    const response = await backupApi.rename(renameOldFilename.value, {
      new_name: renameNewName.value,
    });

    if (response.data.status === 'ok') {
      closeRenameDialog();
      void loadBackupList();
    } else {
      renameError.value =
        response.data.message ||
        t('features.settings.backup.list.renameFailed');
    }
  } catch (error) {
    renameError.value = getRequestErrorMessage(
      error,
      t('features.settings.backup.list.renameFailed'),
    );
  } finally {
    renameLoading.value = false;
  }
};

// 格式化文件大小
const formatFileSize = (bytes: number) => {
  if (bytes === 0) return '0 B';
  const k = 1024;
  const sizes = ['B', 'KB', 'MB', 'GB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${parseFloat((bytes / Math.pow(k, i)).toFixed(2))} ${sizes[i]}`;
};

// 格式化日期（从时间戳）
const formatDate = (timestamp: number) => {
  return new Date(timestamp * 1000).toLocaleString();
};

// 格式化 ISO 日期字符串
const formatISODate = (isoString?: string) => {
  if (!isoString) return '';
  try {
    return new Date(isoString).toLocaleString();
  } catch {
    return isoString;
  }
};

// 重启 AstrBot
const restartAstrBot = async () => {
  try {
    await restartAstrBotRuntime(wfr.value, requestStepUp);
  } catch (error) {
    console.error(error);
  }
};

// 重置所有状态
const resetAll = async () => {
  resetExport();
  await resetImport();
  activeTab.value = 'export';
};

// 关闭对话框
const handleClose = () => {
  if (isProcessing.value) return;
  isOpen.value = false;
};

// 打开对话框
const open = () => {
  isOpen.value = true;
};

defineExpose({ open });
</script>

<style scoped>
.backup-version-alert {
  white-space: pre-line;
}

.backup-dialog__actions {
  gap: var(--astrbot-space-4);
}

.v-list-item {
  border-bottom: 1px solid rgba(0, 0, 0, 0.08);
}

.v-list-item:last-child {
  border-bottom: none;
}

/* 禁用 Chip 的交互效果 */
.non-interactive-chip {
  pointer-events: none;
  cursor: default;
}

.non-interactive-chip:hover {
  box-shadow: none !important;
}
</style>
