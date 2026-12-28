import { onMounted, onUnmounted, reactive, ref, shallowRef } from 'vue';
import { btwApi, type BtwWorkSession } from '@/api/v1';

const ACTIVE_INTERVAL = 3_000;
const MAX_INTERVAL = 30_000;
const REQUEST_TIMEOUT = 12_000;

interface Timeline {
  expanded: Set<string>;
  detail?: BtwWorkSession;
  request?: AbortController;
  error: boolean;
}

function sessionKey(session: BtwWorkSession) {
  return JSON.stringify([session.config_id, session.id]);
}

function progressSignature(session: BtwWorkSession) {
  const { delegations, ...rest } = session;
  return JSON.stringify([
    rest.status,
    rest.updated_at,
    rest.error,
    rest.artifacts,
    delegations.map(({ recent_events: _recentEvents, ...run }) => run),
  ]);
}

export function useBtwRuns() {
  const sessions = shallowRef<BtwWorkSession[]>([]);
  const profiles = ref<string[]>([]);
  const profile = ref<string | null>(null);
  const loading = ref(false);
  const loaded = ref(false);
  const loadError = ref(false);
  const timelines = reactive(new Map<string, Timeline>());
  let request: AbortController | undefined;
  let refreshTimer: number | undefined;
  let delay = 0;

  function timeline(session: BtwWorkSession) {
    return timelines.get(sessionKey(session));
  }

  function eventsFor(session: BtwWorkSession, runId: string) {
    return (
      timeline(session)?.detail?.delegations.find((run) => run.run_id === runId)
        ?.recent_events ?? []
    );
  }

  async function loadTimeline(session: BtwWorkSession) {
    const state = timeline(session);
    if (!state || state.request || document.hidden) return;
    const controller = new AbortController();
    state.request = controller;
    state.error = false;
    try {
      const result = await btwApi.listWorkSessions(
        { config_id: session.config_id, session_id: session.id },
        { signal: controller.signal, timeout: REQUEST_TIMEOUT },
      );
      if (controller.signal.aborted) return;
      const detail = result.data.data.sessions.find(
        (item) => sessionKey(item) === sessionKey(session),
      );
      if (detail) state.detail = detail;
      else state.error = true;
    } catch {
      if (!controller.signal.aborted) state.error = true;
    } finally {
      if (!controller.signal.aborted) state.request = undefined;
    }
  }

  function toggleTimeline(session: BtwWorkSession, runId: string) {
    const key = sessionKey(session);
    const state = timeline(session);
    if (!state) {
      timelines.set(key, { expanded: new Set([runId]), error: false });
      void loadTimeline(session);
      return;
    }
    // A single detail contains all delegations for this session.
    if (!state.expanded.delete(runId)) state.expanded.add(runId);
    if (!state.expanded.size) {
      state.request?.abort();
      timelines.delete(key);
    }
  }

  function refreshTimelines() {
    if (!timelines.size) return;
    const latest = new Map(
      sessions.value.map((session) => [sessionKey(session), session]),
    );
    for (const [key, state] of timelines) {
      const session = latest.get(key);
      if (!session?.delegations.some((run) => state.expanded.has(run.run_id))) {
        state.request?.abort();
        timelines.delete(key);
      } else if (
        !state.error &&
        (!state.detail ||
          progressSignature(state.detail) !== progressSignature(session))
      ) {
        // Timestamps can coincide while delegation progress changes, so compare
        // the progress fields instead of relying on `updated_at` alone.
        void loadTimeline(session);
      }
    }
  }

  async function load() {
    if (request || document.hidden) return;
    const controller = new AbortController();
    request = controller;
    loading.value = true;
    let active = false;
    try {
      const response = await btwApi.listWorkSessions(
        { summary: true, config_id: profile.value ?? undefined },
        { signal: controller.signal, timeout: REQUEST_TIMEOUT },
      );
      if (controller.signal.aborted) return;
      sessions.value = response.data.data.sessions;
      if (!profile.value) {
        profiles.value = [
          ...new Set(sessions.value.map((item) => item.config_id)),
        ].sort((left, right) => left.localeCompare(right));
      }
      refreshTimelines();
      active = sessions.value.some(
        (item) => item.status === 'running' || item.status === 'pending',
      );
      loadError.value = false;
    } catch {
      if (!controller.signal.aborted) loadError.value = true;
    } finally {
      if (!controller.signal.aborted) {
        request = undefined;
        loading.value = false;
        loaded.value = true;
        delay = active
          ? ACTIVE_INTERVAL
          : Math.min(MAX_INTERVAL, Math.max(ACTIVE_INTERVAL, delay * 2));
        refreshTimer = window.setTimeout(() => void load(), delay);
      }
    }
  }

  function pause() {
    window.clearTimeout(refreshTimer);
    request?.abort();
    request = undefined;
    loading.value = false;
    for (const state of timelines.values()) {
      state.request?.abort();
      state.request = undefined;
      state.error = false;
    }
  }

  function refresh() {
    pause();
    delay = 0;
    void load();
  }

  function selectProfile(value: string | null) {
    pause();
    profile.value = value;
    loaded.value = false;
    loadError.value = false;
    sessions.value = [];
    timelines.clear();
    delay = 0;
    void load();
  }

  onMounted(() => {
    document.addEventListener('visibilitychange', refresh);
    void load();
  });
  onUnmounted(() => {
    document.removeEventListener('visibilitychange', refresh);
    pause();
  });

  return {
    sessions,
    profiles,
    profile,
    loading,
    loaded,
    loadError,
    refresh,
    selectProfile,
    sessionKey,
    timeline,
    eventsFor,
    toggleTimeline,
    loadTimeline,
  };
}
