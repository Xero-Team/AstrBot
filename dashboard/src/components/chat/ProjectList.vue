<template>
  <div class="project-list-shell">
    <!-- 项目按钮 -->
    <div class="sidebar-section-header">
      <button
        type="button"
        class="project-section-toggle"
        :aria-expanded="expanded"
        @click="toggleExpanded"
      >
        <span>{{ tm('project.title') }}</span>
        <v-icon
          v-if="expanded"
          size="16"
          class="expanded-chevron"
          aria-hidden="true"
        >
          mdi-chevron-down
        </v-icon>
        <v-icon v-else size="16" aria-hidden="true">mdi-chevron-right</v-icon>
      </button>
      <v-btn
        icon
        size="x-small"
        variant="text"
        class="section-action-btn"
        :title="tm('project.create')"
        :aria-label="tm('project.create')"
        @click="$emit('createProject')"
      >
        <v-icon size="18" aria-hidden="true">mdi-plus</v-icon>
      </v-btn>
    </div>

    <!-- 项目列表 -->
    <v-expand-transition>
      <div v-show="expanded" class="project-list-wrap">
        <div v-if="!projects.length" class="project-list-empty">
          {{ tm('project.noProjects') }}
        </div>

        <div
          v-for="project in projects"
          :key="project.project_id"
          class="project-row project-item"
          :class="{ active: selectedProjectId === project.project_id }"
          role="button"
          tabindex="0"
          @click="$emit('selectProject', project.project_id)"
          @keydown.enter="$emit('selectProject', project.project_id)"
          @keydown.space.prevent="$emit('selectProject', project.project_id)"
        >
          <span class="project-emoji" aria-hidden="true">{{
            project.emoji || '📁'
          }}</span>
          <span class="project-title">{{ project.title }}</span>
          <span class="project-actions">
            <v-btn
              icon="mdi-pencil"
              size="x-small"
              variant="text"
              class="edit-project-btn"
              :aria-label="tm('project.edit')"
              :title="tm('project.edit')"
              @click.stop="$emit('editProject', project)"
            />
            <v-btn
              icon="mdi-delete"
              size="x-small"
              variant="text"
              class="delete-project-btn"
              color="error"
              :aria-label="tm('project.delete')"
              :title="tm('project.delete')"
              @click.stop="handleDeleteProject(project)"
            />
          </span>
        </div>
      </div>
    </v-expand-transition>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue';
import { useModuleI18n } from '@/i18n/composables';
import { askForConfirmation, useConfirmDialog } from '@/utils/confirmDialog';

export interface Project {
  project_id: string;
  title: string;
  emoji?: string;
  description?: string;
  created_at: string;
  updated_at: string;
}

interface Props {
  projects: Project[];
  initialExpanded?: boolean;
  selectedProjectId?: string | null;
}

const props = withDefaults(defineProps<Props>(), {
  initialExpanded: false,
  selectedProjectId: null,
});

const emit = defineEmits<{
  selectProject: [projectId: string];
  createProject: [];
  editProject: [project: Project];
  deleteProject: [projectId: string];
}>();

const { tm } = useModuleI18n('features/chat');

const confirmDialog = useConfirmDialog();

function readInitialExpanded(): boolean {
  try {
    const stored = localStorage.getItem('projectsExpanded');
    if (stored === null) return props.initialExpanded;
    return JSON.parse(stored) === true;
  } catch {
    return props.initialExpanded;
  }
}

const expanded = ref(readInitialExpanded());

function toggleExpanded() {
  expanded.value = !expanded.value;
  try {
    localStorage.setItem('projectsExpanded', JSON.stringify(expanded.value));
  } catch {
    // Browser persistence must not block project interactions.
  }
}

async function handleDeleteProject(project: Project) {
  const message = tm('project.confirmDelete', { title: project.title });
  if (await askForConfirmation(message, confirmDialog)) {
    emit('deleteProject', project.project_id);
  }
}
</script>

<style scoped>
.project-list-shell {
  margin-top: 6px;
}

.sidebar-section-header {
  min-height: 24px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 4px 12px 0;
  color: var(--chat-muted);
  font-size: 12px;
  font-weight: 500;
}

.project-section-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-height: 36px;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  cursor: pointer;
}

.project-section-toggle:hover {
  color: rgb(var(--v-theme-on-surface));
}

.project-section-toggle .expanded-chevron {
  opacity: 0;
}

.project-section-toggle:hover .expanded-chevron,
.project-section-toggle:focus-visible .expanded-chevron {
  opacity: 1;
}

.section-action-btn {
  color: var(--chat-muted);
}

.section-action-btn:hover {
  color: rgb(var(--v-theme-on-surface));
}

.project-list-wrap {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 8px;
}

.project-row {
  width: 100%;
  min-height: 38px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: inherit;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  cursor: pointer;
  text-align: left;
}

.project-row:hover,
.project-row.active {
  background: var(--chat-session-active-bg);
}

.project-item:hover .project-actions {
  opacity: 1;
  visibility: visible;
}

.project-emoji {
  width: 20px;
  flex: 0 0 20px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 16px;
}

.project-title {
  min-width: 0;
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 14px;
  font-weight: 500;
}

.project-list-empty {
  padding: 5px 10px;
  color: var(--chat-muted);
  font-size: 13px;
}

.project-actions {
  display: flex;
  gap: 2px;
  opacity: 0;
  visibility: hidden;
  transition: all 0.2s ease;
}

.edit-project-btn,
.delete-project-btn {
  opacity: 0.7;
  transition: opacity 0.2s ease;
}

.edit-project-btn:hover,
.delete-project-btn:hover {
  opacity: 1;
}
</style>
