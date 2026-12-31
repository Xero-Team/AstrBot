import { ref, type Ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { chatApi } from '@/api/v1';
import type { ProjectFormData } from '@/components/chat/ProjectDialog.vue';
import type { Project } from '@/components/chat/ProjectList.vue';
import type { Session } from '@/composables/useSessions';
import type { ChatRecord } from '@/domain/chat';
import {
  askForConfirmation,
  type ConfirmDialogHandler,
} from '@/utils/confirmDialog';

interface ChatSessionsOptions {
  sessions: Ref<Session[]>;
  currentSessionId: Ref<string>;
  loadedSessions: Map<string, boolean>;
  sessionDetails: Map<string, Session>;
  getSessions: (append?: boolean) => Promise<void> | void;
  setSessionSearch: (value: string) => Promise<void> | void;
  newChat: () => void;
  deleteSession: (sessionId: string) => Promise<boolean>;
  updateSessionTitle: (sessionId: string, title: string) => void;
  projects: Ref<Project[]>;
  selectedProjectId: Ref<string | null>;
  createProject: (
    title: string,
    emoji?: string,
    description?: string,
  ) => Promise<boolean>;
  updateProject: (
    projectId: string,
    title?: string,
    emoji?: string,
    description?: string,
  ) => Promise<boolean>;
  deleteProject: (projectId: string) => Promise<boolean>;
  getProjectSessions: (projectId: string) => Promise<Session[]>;
  loadSessionMessages: (sessionId: string) => Promise<boolean>;
  restoreSessionRun?: (sessionId: string) => Promise<void> | void;
  restoreSessionProviderSelection: (sessionId: string) => void;
  clearSessionDraft: (sessionId: string) => void;
  replyTarget: Ref<ChatRecord | null>;
  showChatWorkspace: () => void;
  closeMobileSidebar: () => void;
  focusChatInput: () => Promise<void>;
  scrollToBottom: () => void;
  tm: (key: string, params?: Record<string, string | number>) => string;
  confirmDialog: ConfirmDialogHandler | undefined;
}

/** Manage session and project lists, dialogs, and active session selection. */
export function useChatSessions(options: ChatSessionsOptions) {
  const route = useRoute();
  const router = useRouter();
  const projectDialogOpen = ref(false);
  const editingProject = ref<Project | null>(null);
  const savingProject = ref(false);
  const sessionTitleDialogOpen = ref(false);
  const sessionTitleDraft = ref('');
  const editingSessionTitleId = ref('');
  const refreshProjectSessionsAfterTitleSave = ref(false);
  const savingSessionTitle = ref(false);
  const projectSessions = ref<Session[]>([]);
  const loadingSessions = ref(false);

  function handleSessionSearch(value: string) {
    void options.setSessionSearch(value);
  }

  /** Load the next sidebar page when the sidebar requests more sessions. */
  function handleLoadSessions(append: boolean) {
    void options.getSessions(append);
  }

  function sessionTitle(session: Session) {
    return (
      session.display_name?.trim() || options.tm('conversation.newConversation')
    );
  }

  async function startNewChat() {
    options.showChatWorkspace();
    options.selectedProjectId.value = null;
    options.replyTarget.value = null;
    options.newChat();
    options.closeMobileSidebar();
    await options.focusChatInput();
  }

  function openCreateProjectDialog() {
    editingProject.value = null;
    projectDialogOpen.value = true;
  }

  function openEditProjectDialog(project: Project) {
    editingProject.value = project;
    projectDialogOpen.value = true;
  }

  /** Open a project and return keyboard focus to the composer. */
  async function selectProject(projectId: string) {
    options.showChatWorkspace();
    options.selectedProjectId.value = projectId;
    options.currentSessionId.value = '';
    options.replyTarget.value = null;
    await router.push('/chat');
    await loadProjectSessions(projectId);
    options.closeMobileSidebar();
    await options.focusChatInput();
  }

  async function loadProjectSessions(
    projectId: string | null = options.selectedProjectId.value,
  ) {
    if (!projectId) {
      projectSessions.value = [];
      return;
    }
    projectSessions.value = await options.getProjectSessions(projectId);
  }

  async function handleDeleteProject(projectId: string) {
    const ok = await options.deleteProject(projectId);
    if (!ok) return;
    if (options.selectedProjectId.value === projectId) {
      options.selectedProjectId.value = null;
      projectSessions.value = [];
    }
  }

  function openSessionTitleDialog(
    sessionId: string,
    title: string,
    refreshProjectSessions = false,
  ) {
    editingSessionTitleId.value = sessionId;
    sessionTitleDraft.value = title;
    refreshProjectSessionsAfterTitleSave.value = refreshProjectSessions;
    sessionTitleDialogOpen.value = true;
  }

  /** Save a session title and refresh the list that currently owns it. */
  async function saveSessionTitleDialog() {
    if (!editingSessionTitleId.value) return;

    savingSessionTitle.value = true;
    try {
      const sessionId = editingSessionTitleId.value;
      const displayName = sessionTitleDraft.value.trim();
      await chatApi.updateSession(sessionId, {
        display_name: displayName,
      });
      options.updateSessionTitle(sessionId, displayName);
      const sessionDetail = options.sessionDetails.get(sessionId);
      if (sessionDetail) {
        sessionDetail.display_name = displayName;
      }
      const projectSession = projectSessions.value.find(
        (session) => session.session_id === sessionId,
      );
      if (projectSession) {
        projectSession.display_name = displayName;
      }
      if (refreshProjectSessionsAfterTitleSave.value) {
        await loadProjectSessions();
      } else {
        await options.getSessions();
      }
      sessionTitleDialogOpen.value = false;
    } finally {
      savingSessionTitle.value = false;
    }
  }

  function editSidebarSessionTitle(session: Session) {
    openSessionTitleDialog(session.session_id, session.display_name || '');
  }

  async function deleteSidebarSession(session: Session) {
    const title = sessionTitle(session);
    const message = options.tm('conversation.confirmDelete', { name: title });
    if (!(await askForConfirmation(message, options.confirmDialog))) return;

    const wasCurrent = options.currentSessionId.value === session.session_id;
    if (!(await options.deleteSession(session.session_id))) return;
    options.clearSessionDraft(session.session_id);
    if (wasCurrent && !options.currentSessionId.value) {
      options.selectedProjectId.value = null;
      await router.push('/chat');
    }
  }

  async function selectProjectSession(sessionId: string) {
    options.selectedProjectId.value = null;
    await selectSession(sessionId);
  }

  function editProjectSessionTitle(sessionId: string, title: string) {
    openSessionTitleDialog(sessionId, title, true);
  }

  async function deleteProjectSession(sessionId: string) {
    if (!(await options.deleteSession(sessionId))) return;
    options.clearSessionDraft(sessionId);
    await loadProjectSessions();
  }

  async function saveProject(formData: ProjectFormData, projectId?: string) {
    savingProject.value = true;
    try {
      const ok = projectId
        ? await options.updateProject(
            projectId,
            formData.title,
            formData.emoji,
            formData.description,
          )
        : await options.createProject(
            formData.title,
            formData.emoji,
            formData.description,
          );
      if (ok) {
        projectDialogOpen.value = false;
        editingProject.value = null;
      }
    } finally {
      savingProject.value = false;
    }
  }

  /** Select a session and restore its provider before any asynchronous loading. */
  async function selectSession(sessionId: string, pushRoute = true) {
    options.showChatWorkspace();
    options.selectedProjectId.value = null;
    options.currentSessionId.value = sessionId;
    options.replyTarget.value = null;
    options.restoreSessionProviderSelection(sessionId);
    // Enter the loading state before route navigation can render an empty chat.
    const messagesReady = options.loadedSessions.get(sessionId)
      ? Promise.resolve(options.restoreSessionRun?.(sessionId))
      : options.loadSessionMessages(sessionId);
    if (pushRoute && route.path !== `/chat/${sessionId}`) {
      await router.push(`/chat/${sessionId}`);
      if (options.currentSessionId.value !== sessionId) return;
    }
    await messagesReady;
    if (options.currentSessionId.value !== sessionId) return;
    options.scrollToBottom();
    options.closeMobileSidebar();
    await options.focusChatInput();
  }

  return {
    projectDialogOpen,
    editingProject,
    savingProject,
    sessionTitleDialogOpen,
    sessionTitleDraft,
    savingSessionTitle,
    projectSessions,
    loadingSessions,
    handleSessionSearch,
    handleLoadSessions,
    sessionTitle,
    startNewChat,
    openCreateProjectDialog,
    openEditProjectDialog,
    selectProject,
    loadProjectSessions,
    handleDeleteProject,
    openSessionTitleDialog,
    saveSessionTitleDialog,
    editSidebarSessionTitle,
    deleteSidebarSession,
    selectProjectSession,
    editProjectSessionTitle,
    deleteProjectSession,
    saveProject,
    selectSession,
  };
}
