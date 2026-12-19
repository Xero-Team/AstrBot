import { defineStore } from 'pinia';
import config, {
  getInitialSystemPrefersDark,
  type ThemeMode,
  resolveUiTheme,
} from '@/config';
import { themeNames } from '@/design/theme';
import { clampChatSidebarWidth } from '@/components/chat/chatHelpers';

const DARK_THEMES: ReadonlySet<string> = new Set([themeNames.dark]);

export const useCustomizerStore = defineStore('customizer', {
  state: () => ({
    Sidebar_drawer: config.Sidebar_drawer,
    Customizer_drawer: config.Customizer_drawer,
    mini_sidebar: config.mini_sidebar,
    themeMode: config.themeMode,
    systemPrefersDark: getInitialSystemPrefersDark(),
    inputBg: config.inputBg,
    chatNavigationInSidebar:
      localStorage.getItem('chatNavigationInSidebar') === 'true',
    chatSidebarOpen: false, // chat mode mobile sidebar state
    chatSidebarWidth: clampChatSidebarWidth(
      Number(localStorage.getItem('chatSidebarWidth') || NaN),
    ),
    sidebarResizing: false,
  }),

  getters: {
    uiTheme: (state) => {
      if (state.themeMode !== 'system') {
        return resolveUiTheme(state.themeMode);
      }
      return state.systemPrefersDark ? themeNames.dark : themeNames.light;
    },
    isDark(): boolean {
      return DARK_THEMES.has(this.uiTheme);
    },
  },

  actions: {
    SET_SIDEBAR_DRAWER() {
      this.Sidebar_drawer = !this.Sidebar_drawer;
    },
    SET_MINI_SIDEBAR(payload: boolean) {
      this.mini_sidebar = payload;
    },
    SET_THEME_MODE(mode: ThemeMode) {
      this.themeMode = mode;
      localStorage.setItem('themeMode', mode);
    },

    SET_SYSTEM_PREFERS_DARK(prefersDark: boolean) {
      this.systemPrefersDark = prefersDark;
    },

    SET_CHAT_NAVIGATION_IN_SIDEBAR(payload: boolean) {
      this.chatNavigationInSidebar = payload;
      localStorage.setItem('chatNavigationInSidebar', String(payload));
    },

    TOGGLE_CHAT_SIDEBAR() {
      this.chatSidebarOpen = !this.chatSidebarOpen;
    },
    SET_CHAT_SIDEBAR(payload: boolean) {
      this.chatSidebarOpen = payload;
    },
    SET_SIDEBAR_RESIZING(payload: boolean) {
      this.sidebarResizing = payload;
    },
    SET_CHAT_SIDEBAR_WIDTH(payload: number) {
      const width = clampChatSidebarWidth(payload);
      this.chatSidebarWidth = width;
      localStorage.setItem('chatSidebarWidth', String(width));
    },
  },
});
