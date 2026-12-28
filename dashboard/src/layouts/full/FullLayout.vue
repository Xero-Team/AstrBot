<script setup lang="ts">
import { RouterView, useRoute } from 'vue-router';
import {
  ref,
  onMounted,
  onBeforeUnmount,
  computed,
  watch,
  defineAsyncComponent,
} from 'vue';
import { useDisplay } from 'vuetify';
import VerticalSidebarVue from './vertical-sidebar/VerticalSidebar.vue';
import VerticalHeaderVue from './vertical-header/VerticalHeader.vue';
import { useCustomizerStore } from '@/stores/customizer';
import { useRouterLoadingStore } from '@/stores/routerLoading';
import { useCommonStore } from '@/stores/common';
import { useAppearanceStore } from '@/stores/appearance';
import { statsApi } from '@/api/v1';
import {
  ensurePlatformLogosLoaded,
  PLATFORM_LOGO_CHECK_INTERVAL_MS,
  refreshPlatformLogosOnError,
} from '@/utils/platformUtils';
import { useI18n } from '@/i18n/composables';
import DashboardWallpaperLayer from '@/components/appearance/DashboardWallpaperLayer.vue';

const FIRST_NOTICE_SEEN_KEY = 'astrbot:first_notice_seen:v1';
const ReadmeDialog = defineAsyncComponent(
  () => import('@/components/shared/ReadmeDialog.vue'),
);
const Chat = defineAsyncComponent(() => import('@/components/chat/Chat.vue'));

const customizer = useCustomizerStore();
const appearance = useAppearanceStore();
const commonStore = useCommonStore();
const { locale } = useI18n();
const route = useRoute();
const routerLoadingStore = useRouterLoadingStore();
const isCurrentChatRoute = computed(
  () => route.path === '/chat' || route.path.startsWith('/chat/'),
);
const isProviderPageRoute = computed(() => route.path === '/providers');
const isPlatformPageRoute = computed(() => route.path === '/platforms');
const isPromptPageRoute = computed(() => route.path === '/prompt');
const isViewportLockedRoute = computed(
  () =>
    isCurrentChatRoute.value ||
    isProviderPageRoute.value ||
    isPlatformPageRoute.value ||
    isPromptPageRoute.value,
);
const shouldMountChat = ref(isCurrentChatRoute.value);
const { mobile } = useDisplay();

const showSidebar = computed(
  () =>
    !isCurrentChatRoute.value ||
    (customizer.chatNavigationInSidebar && !mobile.value),
);

const hasFirstNotice = ref(false);
const showFirstNoticeDialog = ref(false);
let platformLogoTimer: number | undefined;

watch(isCurrentChatRoute, (isChatRoute) => {
  if (isChatRoute) {
    shouldMountChat.value = true;
  }
});

const maybeShowFirstNotice = async () => {
  if (localStorage.getItem(FIRST_NOTICE_SEEN_KEY) === '1') {
    return;
  }

  try {
    const response = await statsApi.firstNotice(locale.value);
    if (response.data.status !== 'ok') {
      return;
    }

    const content = response.data?.data?.content;
    if (typeof content === 'string' && content.trim().length > 0) {
      hasFirstNotice.value = true;
      showFirstNoticeDialog.value = true;
      return;
    }

    localStorage.setItem(FIRST_NOTICE_SEEN_KEY, '1');
  } catch (error) {
    console.error('Failed to load first notice:', error);
  }
};

const onFirstNoticeDialogUpdate = (visible: boolean) => {
  showFirstNoticeDialog.value = visible;
  if (!visible) {
    localStorage.setItem(FIRST_NOTICE_SEEN_KEY, '1');
  }
};

const refreshVisiblePlatformLogos = () => {
  if (!document.hidden) {
    void ensurePlatformLogosLoaded();
  }
};

onMounted(() => {
  document.addEventListener('error', refreshPlatformLogosOnError, true);
  document.addEventListener('visibilitychange', refreshVisiblePlatformLogos);
  refreshVisiblePlatformLogos();
  platformLogoTimer = window.setInterval(
    refreshVisiblePlatformLogos,
    PLATFORM_LOGO_CHECK_INTERVAL_MS,
  );
  void appearance.hydrate();
  setTimeout(async () => {
    try {
      const response = await statsApi.version();
      if (response.data.status === 'ok') {
        commonStore.setAstrBotVersion(
          response.data.data?.version,
          response.data.data?.dashboard_version,
        );
      }
    } catch (error) {
      console.error('Failed to load version info:', error);
    }
    await maybeShowFirstNotice();
  }, 1000);
});

onBeforeUnmount(() => {
  window.clearInterval(platformLogoTimer);
  document.removeEventListener('error', refreshPlatformLogosOnError, true);
  document.removeEventListener('visibilitychange', refreshVisiblePlatformLogos);
});
</script>

<template>
  <v-locale-provider :locale="locale === 'zh-CN' ? 'zh-Hans' : 'en'">
    <v-app
      class="dashboard-app"
      :class="[
        {
          'sidebar-navigation-shell': customizer.chatNavigationInSidebar,
          'sidebar-resizing': customizer.sidebarResizing,
        },
        customizer.mini_sidebar ? 'mini-sidebar' : '',
        customizer.inputBg ? 'inputWithbg' : '',
        appearance.active ? 'dashboard-appearance-active' : '',
        appearance.textEnhancementClass,
      ]"
      :style="appearance.rootStyle"
    >
      <DashboardWallpaperLayer />
      <v-progress-linear
        v-if="routerLoadingStore.isLoading"
        :model-value="routerLoadingStore.progress"
        color="primary"
        height="2"
        absolute
        location="top"
        class="router-progress"
      />
      <VerticalHeaderVue />
      <VerticalSidebarVue v-if="showSidebar" />
      <v-main
        class="dashboard-main"
        :class="{ 'dashboard-main--chat': isViewportLockedRoute }"
      >
        <v-container
          fluid
          class="page-wrapper"
          :class="{
            'chat-mode-container': isCurrentChatRoute,
            'viewport-locked-container':
              isProviderPageRoute || isPlatformPageRoute || isPromptPageRoute,
          }"
        >
          <div class="chat-layout-content">
            <div
              v-if="shouldMountChat"
              v-show="isCurrentChatRoute"
              class="chat-layout-panel"
            >
              <Chat :active="isCurrentChatRoute" />
            </div>
            <RouterView v-if="!isCurrentChatRoute" />
          </div>
        </v-container>
      </v-main>

      <ReadmeDialog
        v-if="hasFirstNotice"
        :show="showFirstNoticeDialog"
        mode="first-notice"
        @update:show="onFirstNoticeDialogUpdate"
      />
    </v-app>
  </v-locale-provider>
</template>

<style scoped>
/* Keep the content offset and both drawers on the same motion curve. */
:global(.sidebar-navigation-shell .v-main),
:global(.sidebar-navigation-shell .v-navigation-drawer),
:global(.sidebar-navigation-shell .top-header) {
  transition:
    width 360ms cubic-bezier(0.22, 1, 0.36, 1),
    left 360ms cubic-bezier(0.22, 1, 0.36, 1),
    padding-left 360ms cubic-bezier(0.22, 1, 0.36, 1),
    margin-left 360ms cubic-bezier(0.22, 1, 0.36, 1),
    transform 360ms cubic-bezier(0.22, 1, 0.36, 1);
}

:global(.sidebar-navigation-shell.sidebar-resizing .v-main),
:global(.sidebar-navigation-shell.sidebar-resizing .v-navigation-drawer),
:global(.sidebar-navigation-shell.sidebar-resizing .top-header) {
  transition: none;
}

@media (prefers-reduced-motion: reduce) {
  :global(.sidebar-navigation-shell .v-main),
  :global(.sidebar-navigation-shell .v-navigation-drawer),
  :global(.sidebar-navigation-shell .top-header) {
    transition: none;
  }
}
</style>
