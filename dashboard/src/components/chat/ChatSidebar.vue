<template>
  <v-navigation-drawer
    v-model="chatSidebarDrawer"
    class="chat-sidebar"
    :class="{
      collapsed: isSidebarCollapsed,
      'sidebar-page-navigation': showBackToNavigation || pairedNavigation,
      'chat-sidebar--paired': pairedNavigation,
      resizing: sidebarResizing,
    }"
    :permanent="lgAndUp"
    :temporary="!lgAndUp"
    :rail="lgAndUp && collapsed"
    :width="lgAndUp ? customizer.chatSidebarWidth : CHAT_SIDEBAR_WIDTH.default"
    :order="1"
    :rail-width="68"
    location="left"
    floating
  >
    <div class="sidebar-top">
      <div v-if="lgAndUp" class="brand-row">
        <v-btn
          icon
          size="small"
          variant="text"
          class="sidebar-toggle"
          :aria-label="
            t(
              isSidebarCollapsed
                ? 'core.navigation.expandSidebar'
                : 'core.navigation.collapseSidebar',
            )
          "
          @click="emit('update:collapsed', !collapsed)"
        >
          <v-icon
            size="20"
            class="sidebar-action-icon"
            :class="{ 'chevron-collapsed': isSidebarCollapsed }"
          >
            mdi-chevron-left
          </v-icon>
        </v-btn>
      </div>

      <v-btn
        v-if="showBackToNavigation"
        class="new-chat-btn sidebar-back-btn"
        :class="{ 'icon-only': isSidebarCollapsed }"
        variant="text"
        :icon="isSidebarCollapsed"
        :aria-label="t('core.navigation.backToNavigation')"
        @click="emit('back-to-navigation')"
      >
        <v-icon
          size="20"
          class="sidebar-action-icon"
          :class="{ 'mr-2': !isSidebarCollapsed }"
          >mdi-arrow-left</v-icon
        >
        <span v-if="!isSidebarCollapsed">{{
          t('core.navigation.backToNavigation')
        }}</span>
        <v-tooltip
          v-if="isSidebarCollapsed"
          activator="parent"
          location="right"
          :text="t('core.navigation.backToNavigation')"
          :open-delay="0"
        />
      </v-btn>

      <v-btn
        class="new-chat-btn sidebar-provider-btn"
        :class="{
          'icon-only': isSidebarCollapsed,
          'sidebar-workspace-btn--active': isProviderWorkspace,
        }"
        variant="text"
        :icon="isSidebarCollapsed"
        @click="emit('open-provider-workspace')"
      >
        <v-icon
          size="20"
          class="sidebar-action-icon"
          :class="{ 'mr-2': !isSidebarCollapsed }"
          >mdi-creation</v-icon
        >
        <span v-if="!isSidebarCollapsed">{{
          tm('actions.providerConfig')
        }}</span>
      </v-btn>

      <v-btn
        class="new-chat-btn"
        :class="{ 'icon-only': isSidebarCollapsed }"
        variant="text"
        :icon="isSidebarCollapsed"
        @click="emit('new-chat')"
      >
        <v-icon
          size="20"
          class="sidebar-action-icon"
          :class="{ 'mr-2': !isSidebarCollapsed }"
          >mdi-square-edit-outline</v-icon
        >
        <span v-if="!isSidebarCollapsed">{{ tm('actions.newChat') }}</span>
      </v-btn>

      <ProjectList
        v-if="!isSidebarCollapsed"
        :projects="projects"
        :selected-project-id="selectedProjectId"
        @create-project="emit('create-project')"
        @edit-project="emit('edit-project', $event)"
        @delete-project="emit('delete-project', $event)"
        @select-project="emit('select-project', $event)"
      />
    </div>

    <div v-if="!isSidebarCollapsed" class="session-search">
      <v-text-field
        :model-value="sessionSearchInput"
        density="compact"
        variant="solo-filled"
        flat
        hide-details
        clearable
        prepend-inner-icon="mdi-magnify"
        :placeholder="tm('conversation.searchPlaceholder')"
        :aria-label="tm('conversation.searchPlaceholder')"
        @update:model-value="onSessionSearchInput"
      />
    </div>

    <div v-if="!isSidebarCollapsed" class="session-section-header">
      <button
        type="button"
        class="session-section-toggle"
        :aria-expanded="sessionsExpanded"
        @click="sessionsExpanded = !sessionsExpanded"
      >
        <span>{{ tm('conversation.title') }}</span>
        <v-icon
          v-if="sessionsExpanded"
          size="16"
          class="expanded-chevron"
          aria-hidden="true"
        >
          mdi-chevron-down
        </v-icon>
        <v-icon v-else size="16" aria-hidden="true">mdi-chevron-right</v-icon>
      </button>
    </div>

    <div
      v-if="!isSidebarCollapsed"
      v-show="sessionsExpanded"
      ref="sidebarContent"
      class="session-list"
      @scroll.passive="loadMoreSessions"
    >
      <div
        v-for="session in sessions"
        :key="session.session_id"
        class="session-item"
        :class="{
          active: !isProviderWorkspace && currSessionId === session.session_id,
        }"
        role="button"
        tabindex="0"
        @click="emit('select-session', session.session_id)"
        @keydown.enter="emit('select-session', session.session_id)"
        @keydown.space.prevent="emit('select-session', session.session_id)"
      >
        <span v-if="!isSidebarCollapsed" class="session-title">{{
          sessionTitle(session)
        }}</span>
        <div class="session-actions" @click.stop>
          <v-btn
            icon="mdi-share-variant-outline"
            size="x-small"
            variant="text"
            class="session-action-btn"
            :title="tm('actions.share')"
            @click="emit('share-session', session)"
          />
          <v-btn
            icon="mdi-pencil-outline"
            size="x-small"
            variant="text"
            class="session-action-btn"
            :title="tm('conversation.editDisplayName')"
            @click="emit('edit-session-title', session)"
          />
          <v-btn
            icon="mdi-delete-outline"
            size="x-small"
            variant="text"
            class="session-action-btn"
            :title="tm('actions.deleteChat')"
            @click="emit('delete-session', session)"
          />
        </div>
        <v-progress-circular
          v-if="isSessionRunning(session.session_id)"
          class="session-progress"
          indeterminate
          size="16"
          width="2"
        />
      </div>

      <div
        v-if="!isSidebarCollapsed && !sessions.length && !loadingSessions"
        class="empty-sessions"
      >
        {{ tm('conversation.noHistory') }}
      </div>

      <v-progress-linear
        v-if="sessionsExpanded && sessionsPagination.loading"
        color="primary"
        height="2"
        indeterminate
        :aria-label="tm('conversation.loading')"
      />
      <ChatLoadError
        v-if="sessionsExpanded && sessionsPagination.error"
        :message="tm('conversation.loadFailed')"
        :loading="sessionsPagination.loading"
        @retry="emit('load-sessions', sessionsPagination.append)"
      />
    </div>

    <div class="sidebar-footer">
      <StyledMenu
        location="top start"
        offset="10"
        :close-on-content-click="false"
      >
        <template #activator="{ props: menuProps }">
          <v-btn
            v-bind="menuProps"
            class="settings-btn"
            :class="{ 'icon-only': isSidebarCollapsed }"
            variant="text"
            :icon="isSidebarCollapsed"
          >
            <v-icon
              size="20"
              class="sidebar-action-icon"
              :class="{ 'mr-2': !isSidebarCollapsed }"
              >mdi-cog-outline</v-icon
            >
            <span v-if="!isSidebarCollapsed">{{
              t('core.common.settings')
            }}</span>
          </v-btn>
        </template>

        <div class="settings-menu-content">
          <v-menu
            location="end"
            offset="8"
            :open-on-hover="!isTouchDevice"
            :open-on-click="isTouchDevice"
            :close-on-content-click="true"
          >
            <template #activator="{ props: transportMenuProps }">
              <v-list-item
                v-bind="transportMenuProps"
                class="styled-menu-item"
                rounded="md"
              >
                <template #prepend>
                  <v-icon size="18">mdi-connection</v-icon>
                </template>
                <v-list-item-title>{{
                  tm('transport.title')
                }}</v-list-item-title>
                <template #append>
                  <span class="settings-menu-value">{{
                    currentTransportLabel
                  }}</span>
                  <v-icon size="18">mdi-chevron-right</v-icon>
                </template>
              </v-list-item>
            </template>

            <v-card class="styled-menu-card" elevation="4" rounded="md">
              <v-list density="compact" class="styled-menu-list pa-1">
                <v-list-item
                  v-for="item in transportOptions"
                  :key="item.value"
                  class="styled-menu-item"
                  :class="{
                    'styled-menu-item-active': transportMode === item.value,
                  }"
                  rounded="md"
                  @click="emit('update:transport-mode', item.value)"
                >
                  <v-list-item-title>{{ tm(item.labelKey) }}</v-list-item-title>
                  <template #append>
                    <v-icon v-if="transportMode === item.value" size="18">
                      mdi-check
                    </v-icon>
                  </template>
                </v-list-item>
              </v-list>
            </v-card>
          </v-menu>

          <v-menu
            location="end"
            offset="8"
            :open-on-hover="!isTouchDevice"
            :open-on-click="isTouchDevice"
            :close-on-content-click="true"
          >
            <template #activator="{ props: languageMenuProps }">
              <v-list-item
                v-bind="languageMenuProps"
                class="styled-menu-item"
                rounded="md"
              >
                <template #prepend>
                  <v-icon size="18">mdi-translate</v-icon>
                </template>
                <v-list-item-title>{{
                  t('core.common.language')
                }}</v-list-item-title>
                <template #append>
                  <span class="settings-menu-value">{{
                    currentLanguage?.label || locale
                  }}</span>
                  <v-icon size="18">mdi-chevron-right</v-icon>
                </template>
              </v-list-item>
            </template>

            <v-card class="styled-menu-card" elevation="4" rounded="md">
              <v-list density="compact" class="styled-menu-list pa-1">
                <v-list-item
                  v-for="lang in languageOptions"
                  :key="lang.value"
                  class="styled-menu-item"
                  :class="{
                    'styled-menu-item-active': locale === lang.value,
                  }"
                  rounded="md"
                  @click="emit('switch-language', lang.value as Locale)"
                >
                  <template #prepend>
                    <span class="language-flag" aria-hidden="true">{{
                      lang.flag
                    }}</span>
                  </template>
                  <v-list-item-title>{{ lang.label }}</v-list-item-title>
                  <template #append>
                    <v-icon v-if="locale === lang.value" size="18">
                      mdi-check
                    </v-icon>
                  </template>
                </v-list-item>
              </v-list>
            </v-card>
          </v-menu>

          <v-list-item
            class="styled-menu-item"
            rounded="md"
            @click="emit('toggle-theme')"
          >
            <template #prepend>
              <v-icon size="18">{{
                isDark ? 'mdi-white-balance-sunny' : 'mdi-weather-night'
              }}</v-icon>
            </template>
            <v-list-item-title>{{
              isDark ? tm('modes.lightMode') : tm('modes.darkMode')
            }}</v-list-item-title>
          </v-list-item>
        </div>
      </StyledMenu>
    </div>
    <div
      v-if="lgAndUp && !isSidebarCollapsed"
      class="chat-sidebar-resize-handle"
      role="separator"
      tabindex="0"
      aria-orientation="vertical"
      :aria-label="tm('actions.resizeSidebar')"
      :aria-valuenow="customizer.chatSidebarWidth"
      :aria-valuemin="CHAT_SIDEBAR_WIDTH.min"
      :aria-valuemax="CHAT_SIDEBAR_WIDTH.max"
      @pointerdown="startSidebarResize"
      @pointermove="resizeSidebar"
      @pointerup="sidebarResizing = false"
      @pointercancel="sidebarResizing = false"
      @lostpointercapture="sidebarResizing = false"
      @dblclick="customizer.SET_CHAT_SIDEBAR_WIDTH(CHAT_SIDEBAR_WIDTH.default)"
      @keydown.left.prevent="setSidebarWidth(customizer.chatSidebarWidth - 24)"
      @keydown.right.prevent="setSidebarWidth(customizer.chatSidebarWidth + 24)"
    />
  </v-navigation-drawer>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { useDisplay } from 'vuetify';
import StyledMenu from '@/components/shared/StyledMenu.vue';
import ProjectList, { type Project } from '@/components/chat/ProjectList.vue';
import ChatLoadError from '@/components/chat/ChatLoadError.vue';
import {
  CHAT_SIDEBAR_WIDTH,
  readStoredValue,
  writeStoredValue,
} from '@/components/chat/chatHelpers';
import { useCustomizerStore } from '@/stores/customizer';
import { useI18n, useModuleI18n } from '@/i18n/composables';
import type { Locale } from '@/i18n/types';
import type { Session } from '@/composables/useSessions';
import type { TransportMode } from '@/composables/useMessages';

interface LanguageOption {
  value: string;
  label: string;
  flag: string;
}

interface SidebarPagination {
  loading: boolean;
  error: boolean;
  append: boolean;
  hasMore: boolean;
}

interface Props {
  collapsed: boolean;
  isSidebarCollapsed: boolean;
  showBackToNavigation?: boolean;
  pairedNavigation?: boolean;
  projects: Project[];
  selectedProjectId: string | null;
  sessions: Session[];
  currSessionId: string;
  isProviderWorkspace: boolean;
  loadingSessions: boolean;
  sessionsPagination: SidebarPagination;
  transportMode: TransportMode;
  isDark: boolean;
  isTouchDevice: boolean;
  languageOptions: LanguageOption[];
  currentLanguage?: LanguageOption;
  locale: Locale;
  isSessionRunning: (sessionId: string) => boolean;
}

const props = defineProps<Props>();

const emit = defineEmits<{
  'select-session': [sessionId: string];
  'new-chat': [];
  'open-provider-workspace': [];
  'share-session': [session: Session];
  'edit-session-title': [session: Session];
  'delete-session': [session: Session];
  'create-project': [];
  'edit-project': [project: Project];
  'delete-project': [projectId: string];
  'select-project': [projectId: string];
  'update:transport-mode': [mode: TransportMode];
  'switch-language': [locale: Locale];
  'toggle-theme': [];
  'update:collapsed': [collapsed: boolean];
  'back-to-navigation': [];
  'load-sessions': [append: boolean];
  'search-sessions': [value: string];
}>();

const { t } = useI18n();
const { tm } = useModuleI18n('features/chat');
const { lgAndUp } = useDisplay();
const customizer = useCustomizerStore();

const chatSidebarDrawer = computed({
  get: () => lgAndUp.value || customizer.chatSidebarOpen,
  set: (value: boolean) => {
    if (!lgAndUp.value) {
      customizer.SET_CHAT_SIDEBAR(value);
    }
  },
});

const transportOptions: Array<{ value: TransportMode; labelKey: string }> = [
  { value: 'sse', labelKey: 'transport.sse' },
  { value: 'websocket', labelKey: 'transport.websocket' },
];
const currentTransportLabel = computed(() =>
  tm(
    transportOptions.find((item) => item.value === props.transportMode)
      ?.labelKey || 'transport.sse',
  ),
);

const sessionSearchInput = ref('');
let sessionSearchTimer: ReturnType<typeof setTimeout> | null = null;
function onSessionSearchInput(value: string) {
  sessionSearchInput.value = value ?? '';
  if (sessionSearchTimer) {
    clearTimeout(sessionSearchTimer);
  }
  sessionSearchTimer = setTimeout(() => {
    emit('search-sessions', sessionSearchInput.value);
  }, 250);
}
onBeforeUnmount(() => {
  if (sessionSearchTimer) {
    clearTimeout(sessionSearchTimer);
  }
});

const sidebarContent = ref<HTMLElement | null>(null);
const sidebarResizing = ref(false);
let sidebarResizeStartX = 0;
let sidebarResizeStartWidth = 0;

function startSidebarResize(event: PointerEvent) {
  if (event.button !== 0) return;
  event.preventDefault();
  sidebarResizeStartX = event.clientX;
  sidebarResizeStartWidth = customizer.chatSidebarWidth;
  sidebarResizing.value = true;
  (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
}

function resizeSidebar(event: PointerEvent) {
  if (!sidebarResizing.value) return;
  setSidebarWidth(
    sidebarResizeStartWidth + event.clientX - sidebarResizeStartX,
  );
}

// Save only a real change, so a click or a key press at the width limit
// never stores a clamped value over the user's preference.
function setSidebarWidth(width: number) {
  const next = Math.max(
    CHAT_SIDEBAR_WIDTH.min,
    Math.min(Math.round(width), CHAT_SIDEBAR_WIDTH.max),
  );
  if (next !== customizer.chatSidebarWidth) {
    customizer.SET_CHAT_SIDEBAR_WIDTH(next);
  }
}
const sessionsExpanded = ref(
  readStoredValue('chatSessionsExpanded') !== 'false',
);

watch(sessionsExpanded, (expanded) => {
  writeStoredValue('chatSessionsExpanded', String(expanded));
});

/** Request the next sidebar page when the scroll container nears its end. */
function loadMoreSessions() {
  const container = sidebarContent.value;
  if (
    !sessionsExpanded.value ||
    !container ||
    container.clientHeight === 0 ||
    props.isSidebarCollapsed ||
    !props.sessionsPagination.hasMore ||
    props.sessionsPagination.loading ||
    props.sessionsPagination.error
  ) {
    return;
  }
  if (
    container.scrollHeight - container.scrollTop - container.clientHeight >
    120
  ) {
    return;
  }
  emit('load-sessions', true);
}

watch(
  [
    () => props.sessionsPagination.loading,
    () => props.sessions.length,
    () => props.isSidebarCollapsed,
    sessionsExpanded,
  ],
  () => {
    void nextTick(loadMoreSessions);
  },
  { flush: 'post' },
);

function sessionTitle(session: Session) {
  return session.display_name?.trim() || tm('conversation.newConversation');
}
</script>

<style scoped>
.chat-sidebar {
  height: 100%;
  background: var(--chat-sidebar-bg);
}

.chat-sidebar.collapsed {
  background: transparent;
}

.chat-sidebar--paired {
  border-radius: 16px 0 0 16px;
  animation: paired-sidebar-enter 360ms cubic-bezier(0.22, 1, 0.36, 1);
}

@keyframes paired-sidebar-enter {
  from {
    opacity: 0;
    clip-path: inset(0 0 0 100%);
  }
  to {
    opacity: 1;
    clip-path: inset(0);
  }
}

@media (prefers-reduced-motion: reduce) {
  .chat-sidebar--paired {
    animation: none;
  }
}

.chat-sidebar-resize-handle {
  position: absolute;
  top: 0;
  bottom: 0;
  right: -3px;
  width: 7px;
  z-index: 2;
  cursor: col-resize;
  touch-action: none;
}
.chat-sidebar-resize-handle::after {
  content: '';
  position: absolute;
  inset: 0 3px;
  background: rgb(var(--v-theme-primary));
  opacity: 0;
  transition: opacity 150ms ease;
}
.chat-sidebar-resize-handle:focus-visible::after,
.chat-sidebar.resizing .chat-sidebar-resize-handle::after {
  opacity: 0.35;
}
/* Follow the pointer without the drawer width or VMain padding animation. */
.chat-sidebar.resizing {
  transition: none !important;
}
:global(.v-application:has(.chat-sidebar.resizing) .v-main) {
  transition: none !important;
}
@media (prefers-reduced-motion: reduce) {
  .chat-sidebar-resize-handle::after {
    transition: none;
  }
}

.chat-sidebar :deep(.v-navigation-drawer__content) {
  display: flex;
  flex-direction: column;
  height: 100%;
}

.sidebar-top {
  padding: 12px;
}

.brand-row {
  display: flex;
  align-items: center;
}

.brand-row {
  justify-content: flex-start;
  min-height: 36px;
  margin-bottom: 8px;
}

.sidebar-toggle,
.new-chat-btn,
.settings-btn {
  color: var(--chat-muted);
  border-radius: 8px;
}

.sidebar-action-icon {
  color: currentcolor;
}

.sidebar-toggle {
  width: 40px;
  height: 40px;
  min-width: 40px;
}

.new-chat-btn,
.settings-btn {
  width: 100%;
  justify-content: flex-start;
  border-radius: 8px;
  text-transform: none;
  font-weight: 500;
}

.sidebar-provider-btn {
  margin-bottom: 8px;
}

.sidebar-back-btn {
  margin-bottom: 8px;
}

.sidebar-page-navigation .sidebar-top > :not(.brand-row),
.sidebar-page-navigation .session-list {
  animation: sidebar-page-forward 180ms ease-out;
}

@keyframes sidebar-page-forward {
  from {
    opacity: 0;
    transform: translateX(16px);
  }
  to {
    opacity: 1;
    transform: translateX(0);
  }
}

@media (prefers-reduced-motion: reduce) {
  .sidebar-page-navigation .sidebar-top > :not(.brand-row),
  .sidebar-page-navigation .session-list {
    animation: none;
  }
}

.new-chat-btn:not(.icon-only),
.settings-btn:not(.icon-only) {
  padding-inline: 12px;
}

.new-chat-btn.icon-only,
.settings-btn.icon-only {
  width: 40px;
  height: 40px;
  min-width: 40px;
  justify-content: center;
}

.chat-sidebar.collapsed .brand-row,
.chat-sidebar.collapsed .sidebar-footer {
  display: flex;
  justify-content: center;
}

.sidebar-toggle:hover,
.new-chat-btn:hover,
.settings-btn:hover {
  background: var(--chat-session-active-bg);
}

.sidebar-workspace-btn--active {
  background: var(--chat-session-active-bg);
  color: rgb(var(--v-theme-on-surface));
}

.chevron-collapsed {
  transform: rotate(180deg);
}

.session-search {
  padding: 4px 12px 0;
}

.session-section-header {
  min-height: 24px;
  display: flex;
  align-items: center;
  /* Sidebar sections outside `.sidebar-top` keep the same text inset. */
  padding: 4px 24px 0;
  color: var(--chat-muted);
  font-size: 12px;
  font-weight: 500;
}

.session-section-toggle {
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

.session-section-toggle:hover {
  color: rgb(var(--v-theme-on-surface));
}

.session-section-toggle .expanded-chevron {
  opacity: 0;
}

.session-section-toggle:hover .expanded-chevron,
.session-section-toggle:focus-visible .expanded-chevron {
  opacity: 1;
}

.session-list {
  flex: 1;
  overflow-y: auto;
  padding: 0 12px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.session-item {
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
  padding-right: 68px;
  position: relative;
  box-sizing: border-box;
  cursor: pointer;
  text-align: left;
}

.session-item:hover,
.session-item.active {
  background: var(--chat-session-active-bg);
}

.session-title {
  min-width: 0;
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 14px;
  font-weight: 500;
}

.session-progress {
  position: absolute;
  right: 12px;
  top: 50%;
  transform: translateY(-50%);
  flex-shrink: 0;
  transition: right 0.16s ease;
}

.session-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
  opacity: 0;
  pointer-events: none;
  position: absolute;
  right: 8px;
  top: 50%;
  transform: translateY(-50%);
  visibility: hidden;
}

.session-item:hover .session-actions,
.session-item:focus-within .session-actions {
  opacity: 1;
  pointer-events: auto;
  visibility: visible;
}

.session-item:hover .session-progress,
.session-item:focus-within .session-progress {
  right: 62px;
}

.session-action-btn {
  color: var(--chat-muted);
}

.session-action-btn:hover {
  color: rgb(var(--v-theme-on-surface));
}

.empty-sessions {
  padding: 12px;
  color: var(--chat-muted);
  font-size: 13px;
}

.sidebar-footer {
  margin-top: auto;
  padding: 10px 12px 14px;
}

.settings-menu-content {
  min-width: 230px;
  padding: 6px;
}

.settings-menu-value {
  color: var(--chat-muted);
  font-size: 12px;
  margin-right: 4px;
  max-width: 92px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.language-flag {
  display: inline-block;
  width: 20px;
  margin-right: 8px;
}
</style>
