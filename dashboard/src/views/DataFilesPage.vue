<template>
  <div class="data-files-page page">
    <div class="data-files-header page-header">
      <div class="page-header__copy">
        <h1 class="page-header__title">{{ t('core.navigation.dataFiles') }}</h1>
        <p class="page-header__subtitle">
          {{ tm('description') }}
        </p>
      </div>
      <div class="inline-control-row">
        <v-text-field
          v-model="searchQuery"
          class="control-search"
          :label="tm('search')"
          prepend-inner-icon="mdi-magnify"
          density="compact"
          variant="outlined"
          hide-details
          single-line
          clearable
          @keyup.enter="runSearch"
        />
        <v-btn
          icon="mdi-refresh"
          variant="text"
          :aria-label="tm('refresh')"
          @click="refresh"
        />
        <v-btn
          icon="mdi-file-plus-outline"
          variant="text"
          :aria-label="tm('newFile')"
          @click="openCreate('file')"
        />
        <v-btn
          icon="mdi-folder-plus-outline"
          variant="text"
          :aria-label="tm('newDirectory')"
          @click="openCreate('directory')"
        />
        <v-btn
          icon="mdi-upload"
          variant="text"
          :aria-label="tm('upload')"
          @click="uploadInput?.click()"
        />
        <input
          ref="uploadInput"
          type="file"
          class="d-none"
          @change="uploadFile"
        />
      </div>
    </div>

    <v-card class="data-files-card" variant="outlined">
      <aside class="data-files-tree" :aria-label="tm('tree')">
        <div class="data-files-tree__header">
          <v-icon icon="mdi-folder-open-outline" size="18" />
          <span>data/</span>
        </div>
        <v-progress-linear
          v-if="treeLoading"
          indeterminate
          height="2"
          color="primary"
        />
        <v-alert
          v-if="treeError"
          type="error"
          variant="tonal"
          density="compact"
          class="ma-2"
          >{{ treeError }}</v-alert
        >
        <div v-if="!treeLoading && !rootEntries.length" class="empty-state">
          <v-icon icon="mdi-folder-open-outline" size="28" />
          <span class="text-body-2">{{ tm('empty') }}</span>
        </div>
        <v-list v-else density="compact" nav bg-color="transparent">
          <v-list-item
            v-for="entry in visibleEntries"
            :key="entry.path"
            link
            color="primary"
            rounded="md"
            :active="selectedPath === entry.path"
            role="button"
            tabindex="0"
            :aria-label="entry.path"
            :style="{
              paddingLeft: `${12 + Math.min(entryDepth(entry), 12) * 16}px`,
            }"
            @click="activateEntry(entry)"
          >
            <template #prepend>
              <v-icon :icon="iconFor(entry)" size="18" />
            </template>
            <v-list-item-title class="text-truncate">{{
              entry.name
            }}</v-list-item-title>
            <template
              v-if="
                entry.protected || (!entry.writable && entry.type === 'file')
              "
              #append
            >
              <v-icon
                :icon="
                  entry.protected ? 'mdi-shield-outline' : 'mdi-lock-outline'
                "
                size="14"
              />
            </template>
          </v-list-item>
        </v-list>
        <div v-if="searchResults.length" class="search-results">
          <v-divider />
          <div class="search-results__title text-caption text-medium-emphasis">
            {{ tm('search') }}
          </div>
          <v-list density="compact" nav bg-color="transparent">
            <v-list-item
              v-for="entry in searchResults"
              :key="entry.path"
              link
              rounded="md"
              role="button"
              tabindex="0"
              :aria-label="entry.path"
              @click="openEntry(entry)"
            >
              <template #prepend>
                <v-icon :icon="iconFor(entry)" size="18" />
              </template>
              <v-list-item-title class="text-truncate">{{
                entry.path
              }}</v-list-item-title>
            </v-list-item>
          </v-list>
        </div>
      </aside>

      <section class="data-files-editor">
        <div v-if="!selectedEntry" class="empty-state editor-state">
          <v-icon icon="mdi-file-document-outline" size="32" />
          <span class="text-body-2">{{ tm('empty') }}</span>
        </div>
        <template v-else>
          <div class="editor-toolbar">
            <span
              class="editor-toolbar__path text-body-2 text-truncate"
              :title="selectedEntry.path"
              >{{ selectedEntry.path }}</span
            >
            <v-chip v-if="dirty" size="small" color="warning" variant="tonal"
              >●</v-chip
            >
            <v-chip
              v-if="!selectedEntry.writable"
              size="small"
              variant="tonal"
              >{{ tm('readonly') }}</v-chip
            >
            <v-btn
              v-if="selectedEntry.type === 'file' && selectedEntry.downloadable"
              icon="mdi-download"
              variant="text"
              size="small"
              :aria-label="tm('download')"
              @click="downloadEntry"
            />
            <v-btn
              v-if="selectedEntry.deletable"
              icon="mdi-delete-outline"
              variant="text"
              size="small"
              :aria-label="tm('delete')"
              @click="
                deleteRecursive = false;
                deleteDialog = true;
              "
            />
            <v-btn
              v-if="selectedEntry.writable || selectedEntry.deletable"
              icon="mdi-file-move-outline"
              variant="text"
              size="small"
              :aria-label="tm('rename')"
              @click="openRename"
            />
            <v-btn
              v-if="dirty && selectedEntry.writable"
              size="small"
              color="primary"
              variant="tonal"
              :loading="saving"
              @click="save"
              >{{ tm('save') }}</v-btn
            >
          </div>
          <v-alert
            v-if="editorError"
            type="error"
            variant="tonal"
            density="compact"
            class="editor-alert ma-2"
            >{{ editorError }}</v-alert
          >
          <div
            v-if="editorReady && isTextEntry(selectedEntry) && content !== null"
            class="editor-container"
          >
            <VueMonacoEditor
              v-model:value="content"
              :language="selectedEntry.language || 'plaintext'"
              :theme="editorTheme"
              :options="editorOptions"
              @change="dirty = true"
            />
          </div>
          <div
            v-else-if="isTextEntry(selectedEntry) && content !== null"
            class="empty-state editor-state"
          >
            <v-progress-circular indeterminate color="primary" size="24" />
            <span class="text-body-2">{{ tm('loading') }}</span>
          </div>
          <div v-else class="empty-state editor-state">
            <v-icon :icon="iconFor(selectedEntry)" size="48" />
            <img
              v-if="previewKind === 'image' && previewUrl"
              :src="previewUrl"
              :alt="selectedEntry.name"
              class="binary-preview-image"
            />
            <audio
              v-else-if="previewKind === 'audio' && previewUrl"
              :src="previewUrl"
              controls
              class="binary-preview-audio"
            />
            <div class="text-title-small text-high-emphasis">
              {{
                selectedEntry.category === 'database'
                  ? tm('database')
                  : tm('binary')
              }}
            </div>
            <div class="text-body-2">{{ selectedEntry.size }} bytes</div>
          </div>
        </template>
      </section>
    </v-card>

    <v-dialog
      v-model="createDialog"
      max-width="460"
      :aria-label="createType === 'file' ? tm('newFile') : tm('newDirectory')"
    >
      <v-card class="app-dialog">
        <v-card-title class="app-dialog__title">{{
          createType === 'file' ? tm('newFile') : tm('newDirectory')
        }}</v-card-title>
        <v-card-text>
          <v-text-field
            v-model="createPath"
            :label="tm('path')"
            autofocus
            @keyup.enter="createEntry"
          />
        </v-card-text>
        <v-card-actions class="px-4 pb-4">
          <v-spacer />
          <v-btn variant="text" @click="createDialog = false">{{
            tm('reload')
          }}</v-btn>
          <v-btn color="primary" variant="tonal" @click="createEntry">{{
            tm('save')
          }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <v-dialog
      v-model="unsavedDialog"
      max-width="420"
      :aria-label="tm('conflict')"
    >
      <v-card class="app-dialog">
        <v-card-title class="app-dialog__title">{{
          tm('conflict')
        }}</v-card-title>
        <v-card-text>{{
          tm(conflictOpen ? 'conflict' : 'unsaved')
        }}</v-card-text>
        <v-card-actions class="px-4 pb-4">
          <v-spacer />
          <v-btn variant="text" @click="keepLocal">{{ tm('keepLocal') }}</v-btn>
          <v-btn color="primary" variant="tonal" @click="confirmLeave">{{
            tm('reload')
          }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <v-dialog v-model="deleteDialog" max-width="420" :aria-label="tm('delete')">
      <v-card class="app-dialog">
        <v-card-title class="app-dialog__title">{{
          tm('delete')
        }}</v-card-title>
        <v-card-text>
          <div>{{ selectedEntry?.path }}</div>
          <v-checkbox
            v-if="selectedEntry?.type === 'directory'"
            v-model="deleteRecursive"
            :label="tm('recursiveDelete')"
            density="compact"
            hide-details
          />
        </v-card-text>
        <v-card-actions class="px-4 pb-4">
          <v-spacer />
          <v-btn variant="text" @click="deleteDialog = false">{{
            tm('keepLocal')
          }}</v-btn>
          <v-btn color="error" variant="tonal" @click="deleteEntry">{{
            tm('delete')
          }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <v-dialog v-model="renameDialog" max-width="460" :aria-label="tm('rename')">
      <v-card class="app-dialog">
        <v-card-title class="app-dialog__title">{{
          tm('rename')
        }}</v-card-title>
        <v-card-text>
          <v-text-field
            v-model="renamePath"
            :label="tm('path')"
            autofocus
            @keyup.enter="renameEntry"
          />
        </v-card-text>
        <v-card-actions class="px-4 pb-4">
          <v-spacer />
          <v-btn variant="text" @click="renameDialog = false">{{
            tm('keepLocal')
          }}</v-btn>
          <v-btn color="primary" variant="tonal" @click="renameEntry">{{
            tm('save')
          }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
    <DashboardStepUpDialog
      v-model="stepUpDialogOpen"
      :loading="stepUpLoading"
      :error-message="stepUpErrorMessage"
      @confirm="submitStepUp"
      @cancel="cancelStepUp"
    />
  </div>
</template>

<script setup lang="ts">
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
} from 'vue';
import {
  onBeforeRouteLeave,
  useRoute,
  useRouter,
  type RouteLocationRaw,
} from 'vue-router';
import { LazyMonacoEditor as VueMonacoEditor } from '@/components/shared/LazyMonacoEditor';
import { useI18n, useModuleI18n } from '@/i18n/composables';
import { dataFilesApi, type DataFileEntry } from '@/api/v1';
import { useCustomizerStore } from '@/stores/customizer';
import DashboardStepUpDialog from '@/components/shared/DashboardStepUpDialog.vue';
import { useDashboardStepUp } from '@/composables/useDashboardStepUp';
import { stepUpHeaders } from '@/utils/stepUp';
import { useToast } from '@/utils/toast';

const { t } = useI18n();
const { tm } = useModuleI18n('features/data-files');
const route = useRoute();
const router = useRouter();
const customizer = useCustomizerStore();
const toast = useToast();
const rootEntries = ref<DataFileEntry[]>([]);
const entriesByDir = ref<Record<string, DataFileEntry[]>>({});
const expandedPaths = ref(new Set<string>());
const selectedEntry = ref<DataFileEntry | null>(null);
const selectedPath = ref('');
const activeDirectory = ref('');
const content = ref<string | null>(null);
const editorReady = ref(false);
const etag = ref('');
const dirty = ref(false);
const saving = ref(false);
const treeLoading = ref(false);
const treeError = ref('');
const editorError = ref('');
const searchQuery = ref('');
const searchResults = ref<DataFileEntry[]>([]);
const uploadInput = ref<HTMLInputElement | null>(null);
const createDialog = ref(false);
const createType = ref<'file' | 'directory'>('file');
const createPath = ref('');
const unsavedDialog = ref(false);
const conflictOpen = ref(false);
const deleteDialog = ref(false);
const deleteRecursive = ref(false);
const renameDialog = ref(false);
const renamePath = ref('');
const pendingEntry = ref<DataFileEntry | null>(null);
const pendingRoute = ref<RouteLocationRaw | null>(null);
const previewUrl = ref('');
const previewKind = ref<'image' | 'audio' | null>(null);
const {
  dialogOpen: stepUpDialogOpen,
  loading: stepUpLoading,
  errorMessage: stepUpErrorMessage,
  requestStepUp,
  submitStepUp,
  cancelStepUp,
} = useDashboardStepUp();

const editorTheme = computed(() =>
  customizer.isDark ? 'vs-dark' : 'vs-light',
);
const editorOptions = computed(() => ({
  automaticLayout: true,
  fontSize: 13,
  lineNumbers: 'on' as const,
  minimap: { enabled: false },
  scrollBeyondLastLine: false,
  tabSize: 2,
  wordWrap: 'on' as const,
  readOnly: !selectedEntry.value?.writable,
}));
const visibleEntries = computed(() => {
  const result: DataFileEntry[] = [];
  const append = (entries: DataFileEntry[]) =>
    void entries.forEach((entry) => {
      result.push(entry);
      if (entry.type === 'directory' && expandedPaths.value.has(entry.path))
        append(entriesByDir.value[entry.path] || []);
    });
  append(rootEntries.value);
  return result;
});
function entryDepth(entry: DataFileEntry) {
  return entry.path.split('/').length - 1;
}

function iconFor(entry: DataFileEntry) {
  if (entry.type === 'directory') return 'mdi-folder-outline';
  if (entry.type === 'symlink') return 'mdi-link-variant';
  if (entry.category === 'database') return 'mdi-database-outline';
  if (entry.category === 'binary') return 'mdi-file-outline';
  return 'mdi-file-document-outline';
}
function isTextEntry(entry: DataFileEntry) {
  return (
    entry.type === 'file' &&
    entry.readable &&
    (entry.category === 'text' ||
      (entry.category === 'system' && entry.language !== null))
  );
}

async function refresh() {
  treeLoading.value = true;
  treeError.value = '';
  try {
    const response = await dataFilesApi.tree('');
    rootEntries.value = response.data.data.entries;
    entriesByDir.value[''] = rootEntries.value;
    expandedPaths.value = new Set();
  } catch {
    treeError.value = tm('error');
  } finally {
    treeLoading.value = false;
  }
}

async function activateEntry(entry: DataFileEntry) {
  if (entry.type === 'directory') {
    activeDirectory.value = entry.path;
    if (expandedPaths.value.has(entry.path))
      expandedPaths.value.delete(entry.path);
    else {
      expandedPaths.value.add(entry.path);
      if (!entriesByDir.value[entry.path]) {
        try {
          const response = await dataFilesApi.tree(entry.path);
          entriesByDir.value[entry.path] = response.data.data.entries;
        } catch {
          editorError.value = tm('error');
        }
      }
    }
    expandedPaths.value = new Set(expandedPaths.value);
    return;
  }
  if (dirty.value) {
    pendingEntry.value = entry;
    unsavedDialog.value = true;
    return;
  }
  void openEntry(entry);
}

let openEntryRequestId = 0;

async function openEntry(entry: DataFileEntry) {
  const requestId = ++openEntryRequestId;
  clearPreview();
  selectedEntry.value = entry;
  selectedPath.value = entry.path;
  activeDirectory.value = entry.path.includes('/')
    ? entry.path.slice(0, entry.path.lastIndexOf('/'))
    : '';
  editorError.value = '';
  content.value = null;
  dirty.value = false;
  await router.replace({ path: '/data', query: { path: entry.path } });
  if (requestId !== openEntryRequestId) return;
  if (!isTextEntry(entry)) {
    await loadBinaryPreview(entry, requestId);
    return;
  }
  try {
    const response = await dataFilesApi.content(entry.path);
    if (requestId !== openEntryRequestId) return;
    content.value = response.data.data.content;
    etag.value = response.data.data.etag;
    selectedEntry.value = { ...entry, writable: response.data.data.writable };
  } catch {
    if (requestId !== openEntryRequestId) return;
    editorError.value = tm('error');
  }
}

function clearPreview() {
  if (previewUrl.value) URL.revokeObjectURL(previewUrl.value);
  previewUrl.value = '';
  previewKind.value = null;
}

function onKeyDown(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault();
    void save();
  }
}

interface DataFilesApiError {
  response?: {
    status?: number;
    data?: {
      data?: {
        requires_step_up?: boolean;
      };
    };
  };
}

function asDataFilesApiError(error: unknown): DataFilesApiError {
  return error && typeof error === 'object' ? error : {};
}

function errorStatus(error: unknown) {
  // Equivalent to checking error?.response?.status === 409 without trusting
  // an untyped third-party error object.
  return asDataFilesApiError(error).response?.status;
}

function requiresStepUp(error: unknown) {
  return (
    asDataFilesApiError(error).response?.data?.data?.requires_step_up === true
  );
}

async function loadBinaryPreview(entry: DataFileEntry, requestId: number) {
  const mime = entry.mime_type || '';
  let kind: 'image' | 'audio' | null = null;
  if (mime.startsWith('image/') && mime !== 'image/svg+xml') kind = 'image';
  else if (mime.startsWith('audio/')) kind = 'audio';
  if (!kind || !entry.downloadable) return;
  try {
    const response = await downloadWithStepUp(entry);
    if (requestId !== openEntryRequestId) return;
    previewUrl.value = URL.createObjectURL(response.data);
    previewKind.value = kind;
  } catch {
    if (requestId !== openEntryRequestId) return;
    editorError.value = tm('error');
  }
}

async function downloadWithStepUp(entry: DataFileEntry) {
  try {
    return await dataFilesApi.download(entry.path);
  } catch (error: unknown) {
    if (!requiresStepUp(error)) throw error;
    const token = await requestStepUp({
      action: 'filesystem.manage',
      resourceType: 'filesystem',
      resourceId: entry.path,
    });
    if (!token) throw error;
    return dataFilesApi.download(entry.path, {
      headers: stepUpHeaders(token),
    });
  }
}

function confirmLeave() {
  unsavedDialog.value = false;
  conflictOpen.value = false;
  dirty.value = false;
  if (pendingEntry.value) {
    const entry = pendingEntry.value;
    pendingEntry.value = null;
    void openEntry(entry);
  }
  if (pendingRoute.value) {
    const target = pendingRoute.value;
    pendingRoute.value = null;
    void router.push(target);
  }
}
function keepLocal() {
  unsavedDialog.value = false;
  conflictOpen.value = false;
  pendingEntry.value = null;
  pendingRoute.value = null;
}
function applySaveSuccess(nextEtag: string) {
  etag.value = nextEtag;
  dirty.value = false;
  toast.success(tm('saved'));
}
function markSaveConflict() {
  pendingEntry.value = selectedEntry.value;
  conflictOpen.value = true;
  unsavedDialog.value = true;
}
async function retrySaveWithStepUp() {
  const entry = selectedEntry.value;
  const text = content.value;
  if (!entry || text === null) return;
  const token = await requestStepUp({
    action: 'filesystem.manage',
    resourceType: 'filesystem',
    resourceId: entry.path,
  });
  if (!token) return;
  try {
    const response = await dataFilesApi.save(entry.path, text, etag.value, {
      headers: stepUpHeaders(token),
    });
    applySaveSuccess(response.data.data.etag);
  } catch (retryError: unknown) {
    if (errorStatus(retryError) === 409) {
      markSaveConflict();
    } else {
      editorError.value = tm('error');
    }
  }
}
async function save() {
  if (!selectedEntry.value || content.value === null || !etag.value) return;
  saving.value = true;
  editorError.value = '';
  try {
    const response = await dataFilesApi.save(
      selectedEntry.value.path,
      content.value,
      etag.value,
    );
    applySaveSuccess(response.data.data.etag);
  } catch (error: unknown) {
    if (errorStatus(error) === 409) {
      markSaveConflict();
    } else if (requiresStepUp(error)) {
      await retrySaveWithStepUp();
    } else {
      editorError.value = tm('error');
    }
  } finally {
    saving.value = false;
  }
}
function openCreate(type: 'file' | 'directory') {
  createType.value = type;
  createPath.value = '';
  createDialog.value = true;
}
async function createEntry() {
  if (!createPath.value) return;
  const parentPath = createPath.value.includes('/')
    ? createPath.value.slice(0, createPath.value.lastIndexOf('/'))
    : '';
  try {
    await dataFilesApi.create(createPath.value, createType.value);
    createDialog.value = false;
    await refresh();
  } catch (error: unknown) {
    if (requiresStepUp(error)) {
      const token = await requestStepUp({
        action: 'filesystem.manage',
        resourceType: 'filesystem',
        resourceId: parentPath || 'collection',
      });
      if (token) {
        await dataFilesApi.create(createPath.value, createType.value, '', {
          headers: stepUpHeaders(token),
        });
        createDialog.value = false;
        await refresh();
      }
    } else {
      editorError.value = tm('error');
    }
  }
}
function currentDirectory() {
  return activeDirectory.value;
}
async function uploadFile(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0];
  if (!file) return;
  const directory = currentDirectory();
  const target = directory ? `${directory}/${file.name}` : file.name;
  try {
    await dataFilesApi.upload(target, file);
    await refresh();
  } catch (error: unknown) {
    if (requiresStepUp(error)) {
      const token = await requestStepUp({
        action: 'filesystem.manage',
        resourceType: 'filesystem',
        resourceId: directory || 'collection',
      });
      if (token) {
        await dataFilesApi.upload(target, file, {
          headers: stepUpHeaders(token),
        });
        await refresh();
      }
    } else {
      editorError.value = tm('error');
    }
  } finally {
    if (uploadInput.value) uploadInput.value.value = '';
  }
}
function onBeforeUnload(event: BeforeUnloadEvent) {
  if (!dirty.value) return;
  event.preventDefault();
  event.returnValue = true;
}

onBeforeRouteLeave((to) => {
  if (!dirty.value) return true;
  pendingRoute.value = to;
  unsavedDialog.value = true;
  return false;
});

onMounted(async () => {
  window.addEventListener('keydown', onKeyDown);
  window.addEventListener('beforeunload', onBeforeUnload);
  await refresh();
  const path = typeof route.query.path === 'string' ? route.query.path : '';
  if (path) {
    try {
      const response = await dataFilesApi.metadata(path);
      await openEntry(response.data.data);
    } catch {
      editorError.value = tm('error');
      await router.replace({ path: '/data' });
    }
  }
  // Let the page stylesheet and Vuetify layout settle before Monaco measures
  // its container to avoid a forced-layout flash on the first editor mount.
  await nextTick();
  await new Promise<void>((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(() => void resolve()));
  });
  editorReady.value = true;
});
function openRename() {
  if (!selectedEntry.value) return;
  renamePath.value = selectedEntry.value.path;
  renameDialog.value = true;
}
async function renameEntry() {
  if (
    !selectedEntry.value ||
    !renamePath.value ||
    renamePath.value === selectedEntry.value.path
  )
    return;
  try {
    const response = await dataFilesApi.move(
      selectedEntry.value.path,
      renamePath.value,
    );
    const moved = response.data.data as DataFileEntry;
    selectedEntry.value = { ...selectedEntry.value, ...moved };
    selectedPath.value = moved.path;
    activeDirectory.value = moved.path.includes('/')
      ? moved.path.slice(0, moved.path.lastIndexOf('/'))
      : '';
    await router.replace({ path: '/data', query: { path: moved.path } });
    renameDialog.value = false;
    await refresh();
  } catch (error: unknown) {
    if (requiresStepUp(error)) {
      const token = await requestStepUp({
        action: 'filesystem.manage',
        resourceType: 'filesystem',
        resourceId: selectedEntry.value.path,
      });
      if (token) {
        const response = await dataFilesApi.move(
          selectedEntry.value.path,
          renamePath.value,
          {
            headers: stepUpHeaders(token),
          },
        );
        const moved = response.data.data as DataFileEntry;
        selectedEntry.value = { ...selectedEntry.value, ...moved };
        selectedPath.value = moved.path;
        activeDirectory.value = moved.path.includes('/')
          ? moved.path.slice(0, moved.path.lastIndexOf('/'))
          : '';
        await router.replace({ path: '/data', query: { path: moved.path } });
        renameDialog.value = false;
        await refresh();
      }
    } else editorError.value = tm('error');
  }
}
async function deleteEntry() {
  const entry = selectedEntry.value;
  if (!entry) return;
  try {
    await dataFilesApi.remove(entry.path, deleteRecursive.value);
    deleteDialog.value = false;
    selectedEntry.value = null;
    content.value = null;
    await refresh();
  } catch (error: unknown) {
    if (requiresStepUp(error)) {
      const token = await requestStepUp({
        action: 'filesystem.manage',
        resourceType: 'filesystem',
        resourceId: entry.path,
      });
      if (token) {
        await dataFilesApi.remove(entry.path, deleteRecursive.value, {
          headers: stepUpHeaders(token),
        });
        deleteDialog.value = false;
        selectedEntry.value = null;
        content.value = null;
        await refresh();
      }
    } else editorError.value = tm('error');
  }
}
async function runSearch() {
  if (!searchQuery.value) {
    searchResults.value = [];
    return;
  }
  try {
    const response = await dataFilesApi.search(searchQuery.value);
    searchResults.value = response.data.data.results;
  } catch {
    editorError.value = tm('error');
  }
}
async function downloadEntry() {
  if (!selectedEntry.value) return;
  try {
    const response = await downloadWithStepUp(selectedEntry.value);
    const url = URL.createObjectURL(response.data);
    const link = document.createElement('a');
    link.href = url;
    link.download = selectedEntry.value.name;
    link.click();
    URL.revokeObjectURL(url);
  } catch {
    editorError.value = tm('error');
  }
}

watch(
  () => route.query.path,
  async (value) => {
    if (!value || selectedPath.value === value) return;
    const match = rootEntries.value.find((entry) => entry.path === value);
    if (match) await openEntry(match);
  },
);
onBeforeUnmount(() => {
  openEntryRequestId += 1;
  window.removeEventListener('keydown', onKeyDown);
  window.removeEventListener('beforeunload', onBeforeUnload);
  clearPreview();
});
</script>

<style scoped>
.data-files-card {
  display: grid;
  grid-template-columns: 280px minmax(0, 1fr);
  grid-template-rows: minmax(0, 1fr);
  height: min(620px, calc(100vh - 180px));
  min-height: 420px;
  overflow: hidden;
}
.data-files-tree {
  min-height: 0;
  border-right: 1px solid rgb(var(--v-theme-outline-variant));
  overflow-y: auto;
}
.data-files-tree__header {
  position: sticky;
  top: 0;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 12px 14px;
  font-weight: 600;
  background: rgb(var(--v-theme-surface));
  border-bottom: 1px solid rgb(var(--v-theme-outline-variant));
}
.search-results__title {
  padding: 12px 16px 4px;
}
.data-files-editor {
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.editor-toolbar {
  flex: 0 0 auto;
  min-height: 48px;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 12px;
  border-bottom: 1px solid rgb(var(--v-theme-outline-variant));
}
.editor-toolbar__path {
  flex: 1 1 auto;
  min-width: 0;
}
.editor-alert {
  flex: 0 0 auto;
}
.editor-container {
  flex: 1;
  min-height: 0;
}
.editor-state {
  margin: auto;
}
.binary-preview-image {
  display: block;
  max-width: min(100%, 640px);
  max-height: 360px;
  margin: 0 auto 16px;
  object-fit: contain;
}
.binary-preview-audio {
  display: block;
  width: min(100%, 480px);
  margin: 0 auto 16px;
}
@media (max-width: 768px) {
  .data-files-header {
    flex-wrap: wrap;
  }
  .data-files-card {
    height: calc(100vh - 170px);
    min-height: 420px;
    grid-template-columns: 1fr;
    grid-template-rows: 220px minmax(0, 1fr);
  }
  .data-files-tree {
    max-height: none;
    border-right: 0;
    border-bottom: 1px solid rgb(var(--v-theme-outline-variant));
  }
}
</style>
