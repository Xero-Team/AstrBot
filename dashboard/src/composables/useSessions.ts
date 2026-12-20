import { ref, computed, reactive } from 'vue';
import { useRouter } from 'vue-router';
import { chatApi, configRouteApi } from '@/api/v1';
import { useToast } from '@/utils/toast';
import { useModuleI18n } from '@/i18n/composables';
import {
  buildWebchatUmoDetails,
  getStoredSelectedChatConfigId,
  resolveConfigIdFromRouting,
  setStoredSelectedChatConfigId,
} from '@/utils/chatConfigBinding';

export interface Session {
  session_id: string;
  display_name: string | null;
  updated_at: string;
  platform_id: string;
  creator: string;
  created_at: string;
}

export function useSessions() {
  const router = useRouter();
  const toast = useToast();
  const { tm } = useModuleI18n('features/chat');
  const sessions = ref<Session[]>([]);
  const sessionsPagination = reactive({
    page: 0,
    hasMore: false,
    loading: false,
    error: false,
    append: false,
  });
  let sessionsRequestId = 0;
  const sessionSearch = ref('');
  const selectedSessions = ref<string[]>([]);
  const currSessionId = ref('');
  const pendingSessionId = ref<string | null>(null);
  // 编辑标题相关
  const editTitleDialog = ref(false);
  const editingTitle = ref('');
  const editingSessionId = ref('');

  const getCurrentSession = computed(() => {
    if (!currSessionId.value) return null;
    return sessions.value.find((s) => s.session_id === currSessionId.value);
  });

  const SESSIONS_PAGE_SIZE = 30;

  async function fetchSessionsPage(
    page: number,
    query: string,
  ): Promise<{ sessions: Session[]; hasMore: boolean }> {
    const params: { page: number; page_size: number; search?: string } = {
      page,
      page_size: SESSIONS_PAGE_SIZE,
    };
    if (query) {
      params.search = query;
    }
    const response = await chatApi.listSessions(params);
    if (response.data.status !== 'ok') {
      throw new Error(response.data.message || 'Failed to load sessions');
    }
    const payload = response.data.data;
    if (Array.isArray(payload)) {
      throw new Error('Unexpected session list response');
    }
    return {
      sessions: payload.sessions,
      hasMore: page * payload.page_size < payload.total,
    };
  }

  function shouldSkipSessionsLoad(append: boolean): boolean {
    return (
      append && (sessionsPagination.loading || !sessionsPagination.hasMore)
    );
  }

  /** Load the initial session range or append the next page. */
  async function getSessions(append = false) {
    if (shouldSkipSessionsLoad(append)) {
      return;
    }
    const requestId = ++sessionsRequestId;
    // Refresh the loaded range after mutations so older visible sessions stay accessible.
    const lastPage = append
      ? sessionsPagination.page + 1
      : Math.max(1, sessionsPagination.page);
    const loaded: Session[] = append ? [...sessions.value] : [];
    sessionsPagination.loading = true;
    sessionsPagination.error = false;
    sessionsPagination.append = append;
    try {
      for (let page = append ? lastPage : 1; page <= lastPage; page += 1) {
        const { sessions: pageSessions, hasMore } = await fetchSessionsPage(
          page,
          sessionSearch.value.trim(),
        );
        if (requestId !== sessionsRequestId) return;
        loaded.push(...pageSessions);
        if (page === lastPage || !hasMore) {
          sessions.value = [
            ...new Map(
              loaded.map((session) => [session.session_id, session] as const),
            ).values(),
          ];
          sessionsPagination.page = page;
          sessionsPagination.hasMore = hasMore;
          break;
        }
      }
    } catch (err) {
      if (requestId !== sessionsRequestId) return;
      sessionsPagination.error = true;
      console.error(err);
    } finally {
      if (requestId === sessionsRequestId) sessionsPagination.loading = false;
    }
  }

  async function rollbackStoredConfigBinding(umo: string) {
    try {
      const response = await configRouteApi.list();
      const routing = response.data.data?.routing;
      setStoredSelectedChatConfigId(resolveConfigIdFromRouting(routing, umo));
    } catch (err) {
      console.error('Failed to resolve backend config binding', err);
      setStoredSelectedChatConfigId('default');
    }
  }

  async function newSession() {
    try {
      const selectedConfigId = getStoredSelectedChatConfigId();
      const response = await chatApi.createSession();
      const sessionId = response.data.data.session_id;
      const platformId = response.data.data.platform_id;

      currSessionId.value = sessionId;

      if (
        selectedConfigId &&
        selectedConfigId !== 'default' &&
        platformId === 'webchat'
      ) {
        const umoDetails = buildWebchatUmoDetails(sessionId);
        try {
          await configRouteApi.upsert(umoDetails.umo, {
            config_id: selectedConfigId,
          });
        } catch (err) {
          console.error('Failed to bind config to session', err);
          toast.error(tm('config.bindFailed'));
          await rollbackStoredConfigBinding(umoDetails.umo);
        }
      }

      // 更新 URL
      void router.push(`/chat/${sessionId}`);

      // 确保新创建的会话被选中高亮
      selectedSessions.value = [sessionId];

      return sessionId;
    } catch (err) {
      console.error(err);
      throw err;
    }
  }

  /** Delete a session and report whether the backend mutation succeeded. */
  async function deleteSession(sessionId: string): Promise<boolean> {
    try {
      await chatApi.deleteSession(sessionId);
      await getSessions();
      if (currSessionId.value === sessionId) {
        currSessionId.value = '';
      }
      selectedSessions.value = selectedSessions.value.filter(
        (selectedSessionId) => selectedSessionId !== sessionId,
      );
      return true;
    } catch (err) {
      console.error(err);
      return false;
    }
  }

  interface BatchDeleteFailedItem {
    session_id: string;
    reason: string;
  }

  interface BatchDeleteResult {
    deleted_count: number;
    failed_count: number;
    failed_items: BatchDeleteFailedItem[];
    currentSessionDeleted: boolean;
  }

  function isBatchDeleteResponseData(data: unknown): data is {
    deleted_count: number;
    failed_count: number;
    failed_items: BatchDeleteFailedItem[];
  } {
    if (!data || typeof data !== 'object') {
      return false;
    }
    const payload = data as Record<string, unknown>;
    return (
      typeof payload.deleted_count === 'number' &&
      typeof payload.failed_count === 'number' &&
      Array.isArray(payload.failed_items)
    );
  }

  async function batchDeleteSessions(
    sessionIds: string[],
  ): Promise<BatchDeleteResult> {
    try {
      const currentSessionId = currSessionId.value;
      const response = await chatApi.batchDeleteSessions({
        session_ids: sessionIds,
      });
      if (response.data?.status !== 'ok') {
        throw new Error(
          response.data?.message || 'Failed to batch delete sessions',
        );
      }

      const data = response.data?.data;
      if (!isBatchDeleteResponseData(data)) {
        throw new Error('Invalid batch delete response payload');
      }

      const failedItems = data.failed_items;
      const failedSessionIds = new Set(
        failedItems.map((item) => item.session_id),
      );
      const currentSessionDeleted = Boolean(
        currentSessionId &&
        sessionIds.includes(currentSessionId) &&
        !failedSessionIds.has(currentSessionId),
      );

      if (currentSessionDeleted) {
        currSessionId.value = '';
        selectedSessions.value = [];
      }
      await getSessions();

      return {
        deleted_count: data.deleted_count,
        failed_count: data.failed_count,
        failed_items: failedItems,
        currentSessionDeleted,
      };
    } catch (err) {
      console.error(err);
      throw err;
    }
  }

  function showEditTitleDialog(sessionId: string, title: string) {
    editingSessionId.value = sessionId;
    editingTitle.value = title || '';
    editTitleDialog.value = true;
  }

  async function saveTitle() {
    if (!editingSessionId.value) return;

    const trimmedTitle = editingTitle.value.trim();
    try {
      await chatApi.updateSession(editingSessionId.value, {
        display_name: trimmedTitle,
      });

      // 更新本地会话标题
      const session = sessions.value.find(
        (s) => s.session_id === editingSessionId.value,
      );
      if (session) {
        session.display_name = trimmedTitle;
      }
      editTitleDialog.value = false;
    } catch (err) {
      console.error('重命名会话失败:', err);
    }
  }

  function updateSessionTitle(sessionId: string, title: string) {
    const session = sessions.value.find((s) => s.session_id === sessionId);
    if (session) {
      session.display_name = title;
    }
  }

  /** Filter the sidebar by title, resetting to the first page. */
  async function setSessionSearch(value: string) {
    const next = value ?? '';
    if (next === sessionSearch.value) {
      return;
    }
    sessionSearch.value = next;
    sessionsPagination.page = 0;
    sessionsPagination.hasMore = false;
    await getSessions();
  }

  function newChat(closeMobileSidebar?: () => void) {
    currSessionId.value = '';
    selectedSessions.value = [];

    void router.push('/chat');

    if (closeMobileSidebar) {
      closeMobileSidebar();
    }
  }

  return {
    sessions,
    sessionsPagination,
    sessionSearch,
    selectedSessions,
    currSessionId,
    pendingSessionId,
    editTitleDialog,
    editingTitle,
    editingSessionId,
    getCurrentSession,
    getSessions,
    setSessionSearch,
    newSession,
    deleteSession,
    batchDeleteSessions,
    showEditTitleDialog,
    saveTitle,
    updateSessionTitle,
    newChat,
  };
}
