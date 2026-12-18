import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent } from 'vue';
import { flushPromises, mount } from '@vue/test-utils';

import ChatSidebar from '@/components/chat/ChatSidebar.vue';
import {
  CHAT_SIDEBAR_WIDTH,
  clampChatSidebarWidth,
} from '@/components/chat/chatHelpers';
import { initI18n } from '@/i18n/composables';
import vuetify from '@/plugins/vuetify';
import { useCustomizerStore } from '@/stores/customizer';

const defaultViewportWidth = window.innerWidth;

function setViewportWidth(width: number) {
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    writable: true,
    value: width,
  });
  vuetify.display.update();
}

function mountSidebar(
  overrides: Record<string, unknown> = {},
  collapsed = false,
) {
  const pinia = createPinia();
  setActivePinia(pinia);
  const customizer = useCustomizerStore();
  const sidebarProps = {
    collapsed,
    isSidebarCollapsed: collapsed,
    projects: [],
    selectedProjectId: null,
    sessions: [],
    currSessionId: '',
    isProviderWorkspace: false,
    loadingSessions: false,
    sessionsPagination: {
      loading: false,
      error: false,
      append: false,
      hasMore: false,
    },
    transportMode: 'sse',
    isDark: false,
    isTouchDevice: false,
    languageOptions: [],
    locale: 'en-US',
    isSessionRunning: () => false,
    ...overrides,
  };
  const Host = defineComponent({
    components: { ChatSidebar },
    setup: () => ({ sidebarProps }),
    template:
      '<v-app><v-layout style="height: 100vh"><v-main><ChatSidebar v-bind="sidebarProps" /></v-main></v-layout></v-app>',
  });
  const wrapper = mount(Host, {
    attachTo: document.body,
    global: {
      plugins: [pinia, vuetify],
      stubs: {
        StyledMenu: { template: '<div><slot /></div>' },
        ProjectList: { template: '<div />' },
        ChatLoadError: { template: '<div />' },
      },
    },
  });
  return { wrapper, customizer };
}

function sidebarWidth(wrapper: ReturnType<typeof mountSidebar>['wrapper']) {
  return wrapper.findComponent({ name: 'VNavigationDrawer' }).props('width');
}

describe('chat sidebar width', () => {
  beforeEach(async () => {
    localStorage.clear();
    setViewportWidth(defaultViewportWidth);
    await initI18n('en-US');
    Element.prototype.setPointerCapture = vi.fn();
    Element.prototype.releasePointerCapture = vi.fn();
  });

  it('clamps drag widths into the supported range', () => {
    expect(clampChatSidebarWidth(320.4)).toBe(320);
    expect(clampChatSidebarWidth(100)).toBe(CHAT_SIDEBAR_WIDTH.min);
    expect(clampChatSidebarWidth(900)).toBe(CHAT_SIDEBAR_WIDTH.max);
  });

  it('falls back to the default for unusable values', () => {
    expect(clampChatSidebarWidth(Number.NaN)).toBe(CHAT_SIDEBAR_WIDTH.default);
    expect(clampChatSidebarWidth('300')).toBe(CHAT_SIDEBAR_WIDTH.default);
    expect(clampChatSidebarWidth(undefined)).toBe(CHAT_SIDEBAR_WIDTH.default);
  });

  it('resizes, clamps, and persists the sidebar through pointer drags', async () => {
    setViewportWidth(1440);
    const { wrapper, customizer } = mountSidebar();
    await flushPromises();
    expect(sidebarWidth(wrapper)).toBe(280);

    const handle = wrapper.get('.chat-sidebar-resize-handle').element;
    const pointer = (type: string, clientX: number) =>
      handle.dispatchEvent(
        new MouseEvent(type, { bubbles: true, button: 0, clientX }),
      );
    pointer('pointerdown', 280);
    await flushPromises();
    expect(wrapper.get('.chat-sidebar').classes()).toContain('resizing');
    pointer('pointermove', 400);
    await flushPromises();
    expect(customizer.chatSidebarWidth).toBe(400);
    expect(sidebarWidth(wrapper)).toBe(400);
    expect(localStorage.getItem('chatSidebarWidth')).toBe('400');

    pointer('pointermove', 900);
    await flushPromises();
    expect(customizer.chatSidebarWidth).toBe(CHAT_SIDEBAR_WIDTH.max);
    pointer('pointermove', 0);
    await flushPromises();
    expect(customizer.chatSidebarWidth).toBe(CHAT_SIDEBAR_WIDTH.min);
    pointer('pointerup', 0);
    await flushPromises();
    expect(wrapper.get('.chat-sidebar').classes()).not.toContain('resizing');
    expect(localStorage.getItem('chatSidebarWidth')).toBe('200');
    wrapper.unmount();
  });

  it('supports keyboard adjustment and double-click reset', async () => {
    setViewportWidth(1440);
    const { wrapper, customizer } = mountSidebar();
    await flushPromises();

    const handle = wrapper.get('.chat-sidebar-resize-handle');
    await handle.trigger('keydown', { key: 'ArrowRight' });
    expect(customizer.chatSidebarWidth).toBe(304);
    expect(localStorage.getItem('chatSidebarWidth')).toBe('304');
    await handle.trigger('keydown', { key: 'ArrowLeft' });
    expect(customizer.chatSidebarWidth).toBe(280);

    await handle.trigger('dblclick');
    expect(customizer.chatSidebarWidth).toBe(CHAT_SIDEBAR_WIDTH.default);
    expect(localStorage.getItem('chatSidebarWidth')).toBe('280');
    wrapper.unmount();
  });

  it('hides the handle when collapsed or on mobile and uses the default mobile width', async () => {
    setViewportWidth(1440);
    const collapsedSidebar = mountSidebar({}, true);
    await flushPromises();
    expect(
      collapsedSidebar.wrapper.find('.chat-sidebar-resize-handle').exists(),
    ).toBe(false);
    collapsedSidebar.wrapper.unmount();

    setViewportWidth(800);
    const { wrapper } = mountSidebar();
    await flushPromises();
    expect(wrapper.find('.chat-sidebar-resize-handle').exists()).toBe(false);
    expect(sidebarWidth(wrapper)).toBe(CHAT_SIDEBAR_WIDTH.default);
    wrapper.unmount();
  });
});
