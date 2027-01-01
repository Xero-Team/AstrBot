<template>
  <div class="project-sessions-container fade-in">
    <div class="project-header">
      <div class="project-header-info">
        <span class="project-header-emoji">{{ project?.emoji || '📁' }}</span>
        <h2 class="project-header-title">{{ project?.title }}</h2>
      </div>
      <p v-if="project?.description" class="project-header-description">
        {{ project.description }}
      </p>
    </div>

    <div class="project-sessions-list">
      <v-list v-if="sessions.length > 0">
        <v-list-item
          v-for="session in sessions"
          :key="session.session_id"
          class="project-session-item"
          rounded="md"
          @click="$emit('selectSession', session.session_id)"
        >
          <v-list-item-title>
            {{ session.display_name || tm('conversation.newConversation') }}
          </v-list-item-title>
          <v-list-item-subtitle>
            {{ formatDate(session.updated_at) }}
          </v-list-item-subtitle>
          <template #append>
            <div class="session-actions">
              <v-btn
                icon="mdi-pencil"
                size="x-small"
                variant="text"
                class="edit-session-btn"
                :aria-label="tm('conversation.editDisplayName')"
                :title="tm('conversation.editDisplayName')"
                @click.stop="
                  $emit(
                    'editSessionTitle',
                    session.session_id,
                    session.display_name ?? '',
                  )
                "
              />
              <v-btn
                icon="mdi-delete"
                size="x-small"
                variant="text"
                class="delete-session-btn"
                color="error"
                :aria-label="tm('conversation.delete')"
                :title="tm('conversation.delete')"
                @click.stop="handleDeleteSession(session)"
              />
            </div>
          </template>
        </v-list-item>
      </v-list>
      <div v-else class="empty-state">
        <v-icon
          icon="mdi-message-outline"
          size="large"
          color="on-surface-variant"
        />
        <span class="text-body-2">{{ tm('project.noSessions') }}</span>
      </div>
    </div>

    <div class="project-input-slot">
      <slot></slot>
    </div>

    <v-card class="project-workspace-card">
      <div class="workspace-toolbar">
        <v-icon size="18">mdi-folder-open-outline</v-icon>
        <span class="workspace-title">{{ tm('workspace.title') }}</span>
        <span class="workspace-path">{{ workspacePath || '/' }}</span>
        <v-spacer />
        <v-btn
          icon="mdi-refresh"
          size="small"
          variant="text"
          :aria-label="tm('workspace.refresh')"
          :title="tm('workspace.refresh')"
          @click="loadWorkspace"
        />
      </div>
      <div v-if="!workspaceEntries.length" class="empty-state">
        <v-icon icon="mdi-folder-open-outline" size="28" />
        <span class="text-body-2">{{ tm('workspace.empty') }}</span>
      </div>
      <v-list v-else density="compact" class="workspace-list">
        <v-list-item
          v-for="entry in workspaceEntries"
          :key="entry.path"
          link
          color="primary"
          rounded="md"
          :active="workspacePreview?.path === entry.path"
          role="button"
          tabindex="0"
          :aria-label="entry.path"
          :title="entry.name"
          :subtitle="
            entry.type === 'file'
              ? formatSize(entry.size)
              : tm('workspace.directory')
          "
          @click="openWorkspaceEntry(entry)"
        >
          <template #prepend>
            <v-icon>{{
              entry.type === 'directory'
                ? 'mdi-folder-outline'
                : 'mdi-file-outline'
            }}</v-icon>
          </template>
        </v-list-item>
      </v-list>
      <SanitizedHtml
        v-if="
          workspacePreview && !workspacePreview.binary && highlightedContent
        "
        class="workspace-preview"
        :html="highlightedContent"
        profile="shiki"
      />
      <pre
        v-else-if="workspacePreview && !workspacePreview.binary"
        class="workspace-preview"
        >{{ workspacePreview.content }}</pre>
      <div v-else-if="workspacePreview?.binary" class="workspace-binary">
        {{
          tm('workspace.binaryFile', {
            size: formatSize(workspacePreview.size),
          })
        }}
      </div>
    </v-card>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref, watch } from 'vue';
import { useTheme } from 'vuetify';
import type * as Shiki from '@/utils/shiki';
import { useModuleI18n } from '@/i18n/composables';
import SanitizedHtml from '@/components/shared/SanitizedHtml.vue';
import { chatApi } from '@/api/v1/chat';
import type { Project } from '@/components/chat/ProjectList.vue';
import { askForConfirmation, useConfirmDialog } from '@/utils/confirmDialog';
import { formatDate } from '@/utils/text';
import { logger } from '@/utils/logger';

interface Session {
  session_id: string;
  display_name?: string | null;
  updated_at: string;
}

interface Props {
  project?: Project | null;
  sessions: Session[];
}

const props = defineProps<Props>();

const emit = defineEmits<{
  selectSession: [sessionId: string];
  editSessionTitle: [sessionId: string, title: string];
  deleteSession: [sessionId: string];
}>();

const { tm } = useModuleI18n('features/chat');

interface WorkspaceEntry {
  name: string;
  path: string;
  type: 'directory' | 'file';
  size: number;
  readable: boolean;
}

const workspacePath = ref('');
const workspaceEntries = ref<WorkspaceEntry[]>([]);
const workspacePreview = ref<{
  path?: string;
  content?: string;
  size: number;
  binary: boolean;
} | null>(null);
const highlightedContent = ref('');
const theme = useTheme();
let highlightRequestId = 0;
let shiki: typeof Shiki;

async function updateHighlightedContent() {
  const requestId = ++highlightRequestId;
  highlightedContent.value = '';
  const content = workspacePreview.value?.content;
  const path = workspacePreview.value?.path;
  if (!content || !path || workspacePreview.value?.binary) return;
  try {
    const name = path.split('/').pop()?.toLowerCase() || '';
    const language = name.startsWith('dockerfile.')
      ? 'dockerfile'
      : name.split('.').pop() || 'text';
    shiki = await import('@/utils/shiki');
    const highlighter = await shiki.ensureShikiLanguages([language]);
    if (
      requestId !== highlightRequestId ||
      workspacePreview.value?.content !== content ||
      workspacePreview.value?.path !== path
    ) {
      return;
    }
    highlightedContent.value = shiki.renderShikiCode(
      highlighter,
      content,
      language,
      theme.global.current.value.dark ? 'dark' : 'light',
    );
  } catch (error) {
    logger.warn('Failed to highlight workspace file', error);
  }
}

async function loadWorkspace() {
  if (!props.project?.project_id) return;
  const response = await chatApi.listProjectWorkspaceFiles(
    props.project.project_id,
    workspacePath.value,
  );
  if (response.data.status === 'ok') {
    workspaceEntries.value = response.data.data?.entries || [];
  }
}

async function openWorkspaceEntry(entry: WorkspaceEntry) {
  if (!props.project?.project_id) return;
  workspacePreview.value = null;
  highlightedContent.value = '';
  if (entry.type === 'directory') {
    workspacePath.value = entry.path;
    await loadWorkspace();
    return;
  }
  if (entry.readable) {
    const response = await chatApi.previewProjectWorkspaceFile(
      props.project.project_id,
      entry.path,
    );
    if (response.data.status === 'ok') {
      workspacePreview.value = response.data.data || null;
      await updateHighlightedContent();
    }
  }
}

function formatSize(size: number): string {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KiB`;
  return `${(size / 1024 / 1024).toFixed(1)} MiB`;
}

watch(
  () => props.project?.project_id,
  () => {
    workspacePath.value = '';
    workspacePreview.value = null;
    highlightedContent.value = '';
    void loadWorkspace();
  },
);
onMounted(() => void loadWorkspace());

watch(
  () => theme.global.current.value.dark,
  () => void updateHighlightedContent(),
);

const confirmDialog = useConfirmDialog();

async function handleDeleteSession(session: Session) {
  const sessionTitle =
    session.display_name || tm('conversation.newConversation');
  const message = tm('conversation.confirmDelete', { name: sessionTitle });
  if (await askForConfirmation(message, confirmDialog)) {
    emit('deleteSession', session.session_id);
  }
}
</script>

<style scoped>
.project-sessions-container {
  height: 100%;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 32px;
  overflow: hidden;
}

.project-header {
  flex: 0 0 auto;
  text-align: center;
  margin-bottom: 32px;
  max-width: 600px;
}

.project-header-info {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  margin-bottom: 12px;
}

.project-header-emoji {
  font-size: 48px;
}

.project-header-title {
  font-size: 32px;
  font-weight: 600;
}

.project-header-description {
  font-size: 14px;
  color: var(--v-theme-on-surface-variant);
  margin: 0;
}

.project-input-slot {
  flex: 0 0 auto;
  width: 100%;
  padding-top: 18px;
}

.project-sessions-list {
  flex: 1;
  min-height: 0;
  width: 100%;
  max-width: 680px;
  overflow-y: auto;
}

.project-session-item {
  margin-bottom: 8px;
  cursor: pointer;
}

.project-session-item:hover .session-actions {
  opacity: 1;
  visibility: visible;
}

.session-actions {
  display: flex;
  gap: 2px;
  opacity: 1;
}

.fade-in {
  animation: fadeIn 0.3s ease-in-out;
}

.project-workspace-card {
  flex: 0 0 auto;
  width: 100%;
  max-width: 680px;
  margin-top: 16px;
  overflow: hidden;
}

.workspace-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-bottom: 1px solid rgb(var(--v-theme-outline-variant));
}

.workspace-path {
  font-family: monospace;
  font-size: 12px;
}

.workspace-list {
  max-height: 220px;
  overflow-y: auto;
}

.workspace-preview {
  max-height: 260px;
  overflow: auto;
  padding: 12px;
  white-space: pre-wrap;
  font-size: 12px;
  border-top: 1px solid rgb(var(--v-theme-outline-variant));
  background: rgb(var(--v-theme-surface-variant));
}

.workspace-binary {
  padding: 12px;
  border-top: 1px solid rgb(var(--v-theme-outline-variant));
  color: rgb(var(--v-theme-on-surface-variant));
}

@keyframes fadeIn {
  from {
    opacity: 0;
    transform: translateY(10px);
  }

  to {
    opacity: 1;
    transform: translateY(0);
  }
}

@media (max-width: 760px) {
  .project-sessions-container {
    padding: 24px 14px 12px;
  }
}
</style>
