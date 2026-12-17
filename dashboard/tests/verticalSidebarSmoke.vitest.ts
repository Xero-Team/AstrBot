import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { defineComponent } from 'vue';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import VerticalSidebar from '@/layouts/full/vertical-sidebar/VerticalSidebar.vue';
import vuetify from '@/plugins/vuetify';
import { useCustomizerStore } from '@/stores/customizer';
import { mountWithVuetify } from './utils/mountWithVuetify';

const routerState = vi.hoisted(() => ({
  push: vi.fn(),
  route: { fullPath: '/welcome', path: '/welcome', matched: [] },
}));
const chatPreloadState = vi.hoisted(() => ({ events: [] as string[] }));

const defaultViewportWidth = window.innerWidth;

function setViewportWidth(width: number) {
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    writable: true,
    value: width,
  });
  vuetify.display.update();
}

vi.mock('vue-router', () => ({
  useRoute: () => routerState.route,
  useRouter: () => ({ push: routerState.push }),
}));

vi.mock('@/layouts/full/vertical-sidebar/sidebarItem', () => ({
  default: [
    {
      title: 'core.navigation.data',
      icon: 'mdi-view-dashboard-outline',
      to: '/dashboard',
    },
    {
      title: 'core.navigation.config',
      icon: 'mdi-cog',
      children: [
        {
          title: 'core.navigation.welcome',
          icon: 'mdi-home',
          to: '/welcome',
        },
      ],
    },
  ],
}));

vi.mock('@/components/chat/Chat.vue', () => {
  chatPreloadState.events.push('import');
  return {
    default: {
      name: 'ChatViewStub',
      template: '<div class="chat-view-stub" />',
    },
  };
});

vi.mock('@/utils/sidebarCustomization', () => ({
  applySidebarCustomization: (items: unknown) => items,
}));

const VerticalSidebarHost = defineComponent({
  name: 'VerticalSidebarHost',
  components: {
    VerticalSidebar,
  },
  template: `
    <v-app>
      <v-layout>
        <VerticalSidebar />
      </v-layout>
    </v-app>
  `,
});

describe('VerticalSidebar smoke', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    routerState.push.mockReset();
    chatPreloadState.events.length = 0;
    routerState.route.fullPath = '/welcome';
    routerState.route.path = '/welcome';
    sessionStorage.clear();
    setViewportWidth(defaultViewportWidth);
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('network')));
  });

  afterEach(() => {
    setViewportWidth(defaultViewportWidth);
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('keeps the GitHub shortcut usable when the star count request fails', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const debugSpy = vi.spyOn(console, 'debug').mockImplementation(() => {});

    const wrapper = mountWithVuetify(VerticalSidebarHost, {
      global: {
        stubs: {
          ChangelogDialog: {
            template: '<div class="changelog-dialog-stub"></div>',
          },
        },
      },
    });

    const customizer = useCustomizerStore();
    customizer.mini_sidebar = false;
    customizer.Sidebar_drawer = true;

    await flushPromises();

    expect(fetch).toHaveBeenCalledWith(
      'https://api.github.com/repos/Xero-Team/AstrBot',
      expect.objectContaining({
        headers: expect.objectContaining({
          Accept: 'application/vnd.github+json',
        }),
      }),
    );
    expect(wrapper.text()).toContain('GitHub');
    expect(
      warnSpy.mock.calls.some((args) =>
        args.some((arg) => String(arg).includes('star count')),
      ),
    ).toBe(false);
    expect(
      errorSpy.mock.calls.some((args) =>
        args.some((arg) => String(arg).includes('star count')),
      ),
    ).toBe(false);
    expect(
      debugSpy.mock.calls.some((args) =>
        args.some((arg) => String(arg).includes('star count')),
      ),
    ).toBe(false);

    wrapper.unmount();
  });

  it('shows the Chat entry when enabled and restores the last chat route', async () => {
    vi.spyOn(console, 'log').mockImplementation(() => {});
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const wrapper = mountWithVuetify(VerticalSidebarHost, {
      global: {
        stubs: {
          ChangelogDialog: {
            template: '<div class="changelog-dialog-stub"></div>',
          },
        },
      },
    });

    const customizer = useCustomizerStore();
    customizer.mini_sidebar = false;
    customizer.Sidebar_drawer = true;
    await flushPromises();
    expect(wrapper.find('.sidebar-chat-entry').exists()).toBe(false);

    customizer.SET_CHAT_NAVIGATION_IN_SIDEBAR(true);
    sessionStorage.setItem('astrbot:last_chat_route', 'session-1');
    await flushPromises();

    const entry = wrapper.get('.sidebar-chat-entry');
    expect(entry.text()).toContain('Chat');
    routerState.push.mockImplementation(async () => {
      chatPreloadState.events.push('push');
    });
    await entry.trigger('click');
    await vi.waitFor(() => {
      expect(routerState.push).toHaveBeenCalledWith('/chat/session-1');
    });

    expect(chatPreloadState.events).toEqual(['import', 'push']);
    expect(sessionStorage.getItem('astrbot:last_bot_route')).toBe('/welcome');
    wrapper.unmount();
  });

  it('collapses to a navigation rail on desktop chat routes and returns to the previous route', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    setViewportWidth(1440);
    routerState.route.path = '/chat/session-1';
    routerState.route.fullPath = '/chat/session-1';
    sessionStorage.setItem('astrbot:last_bot_route', '/providers');

    const wrapper = mountWithVuetify(VerticalSidebarHost, {
      global: {
        stubs: {
          ChangelogDialog: {
            template: '<div class="changelog-dialog-stub"></div>',
          },
        },
      },
    });

    const customizer = useCustomizerStore();
    customizer.SET_CHAT_NAVIGATION_IN_SIDEBAR(true);
    customizer.mini_sidebar = false;
    customizer.Sidebar_drawer = true;
    await flushPromises();

    const drawer = wrapper.get('.leftSidebar');
    expect(drawer.classes()).toEqual(
      expect.arrayContaining([
        'navigation-rail',
        'chat-navigation-rail',
        'v-navigation-drawer--rail',
      ]),
    );
    expect(wrapper.find('.sidebar-footer').exists()).toBe(false);
    expect(wrapper.find('.sidebar-footer-rail').exists()).toBe(false);

    const entry = wrapper.get('.sidebar-chat-entry');
    expect(entry.attributes('aria-label')).toBe('Back to navigation');
    expect(entry.html()).toContain('mdi-arrow-left');
    await entry.trigger('click');
    await flushPromises();

    expect(routerState.push).toHaveBeenCalledWith('/providers');
    wrapper.unmount();
  });

  it('falls back to the dashboard root when the stored bot route is stale', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    setViewportWidth(1440);
    routerState.route.path = '/chat';
    routerState.route.fullPath = '/chat';
    sessionStorage.setItem('astrbot:last_bot_route', '/chat/old-session');

    const wrapper = mountWithVuetify(VerticalSidebarHost, {
      global: {
        stubs: {
          ChangelogDialog: {
            template: '<div class="changelog-dialog-stub"></div>',
          },
        },
      },
    });

    const customizer = useCustomizerStore();
    customizer.SET_CHAT_NAVIGATION_IN_SIDEBAR(true);
    customizer.Sidebar_drawer = true;
    await flushPromises();

    await wrapper.get('.sidebar-chat-entry').trigger('click');
    await flushPromises();

    expect(routerState.push).toHaveBeenCalledWith('/');
    wrapper.unmount();
  });

  it('keeps the mini sidebar rail footer outside chat navigation', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    setViewportWidth(1440);

    const wrapper = mountWithVuetify(VerticalSidebarHost, {
      global: {
        stubs: {
          ChangelogDialog: {
            template: '<div class="changelog-dialog-stub"></div>',
          },
        },
      },
    });

    const customizer = useCustomizerStore();
    customizer.SET_CHAT_NAVIGATION_IN_SIDEBAR(true);
    customizer.mini_sidebar = true;
    customizer.Sidebar_drawer = true;
    await flushPromises();

    const drawer = wrapper.get('.leftSidebar');
    expect(drawer.classes()).toContain('navigation-rail');
    expect(drawer.classes()).not.toContain('chat-navigation-rail');
    const footer = wrapper.get('.sidebar-footer-rail');
    expect(footer.exists()).toBe(true);
    expect(footer.isVisible()).toBe(true);
    const buttons = wrapper.findAll('.sidebar-footer-icon-btn');
    expect(buttons).toHaveLength(3);
    for (const button of buttons) {
      expect(button.isVisible()).toBe(true);
    }
    wrapper.unmount();
  });

  it('suspends navigation transitions while resizing the sidebar', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    setViewportWidth(1440);

    const wrapper = mountWithVuetify(VerticalSidebarHost, {
      global: {
        stubs: {
          ChangelogDialog: {
            template: '<div class="changelog-dialog-stub"></div>',
          },
        },
      },
    });

    const customizer = useCustomizerStore();
    customizer.Sidebar_drawer = true;
    await flushPromises();

    const handle = wrapper.get('.sidebar-resize-handle');
    handle.element.dispatchEvent(
      new MouseEvent('mousedown', { clientX: 300, bubbles: true }),
    );
    await flushPromises();

    expect(wrapper.get('.leftSidebar').classes()).toContain('sidebar-resizing');
    expect(handle.classes()).toContain('resizing');
    expect(customizer.sidebarResizing).toBe(true);

    const sidebar = readFileSync(
      resolve(
        process.cwd(),
        'src/layouts/full/vertical-sidebar/VerticalSidebar.vue',
      ),
      'utf8',
    );
    const layout = readFileSync(
      resolve(process.cwd(), 'src/layouts/full/FullLayout.vue'),
      'utf8',
    );
    expect(sidebar).toContain(
      '.leftSidebar.sidebar-resizing {\n  transition: none;\n}',
    );
    expect(layout).toContain(
      '.sidebar-navigation-shell.sidebar-resizing .v-main',
    );

    document.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
    await flushPromises();

    expect(wrapper.get('.leftSidebar').classes()).not.toContain(
      'sidebar-resizing',
    );
    expect(customizer.sidebarResizing).toBe(false);
    wrapper.unmount();
  });

  it('fades navigation rail labels instead of hiding them with display none', () => {
    const source = readFileSync(
      resolve(
        process.cwd(),
        'src/layouts/full/vertical-sidebar/VerticalSidebar.vue',
      ),
      'utf8',
    );
    const railStart = source.indexOf(
      '.navigation-rail :deep(.nav-item .v-list-item__content)',
    );
    const railEnd = source.indexOf('.chat-navigation-rail {', railStart);
    const railBlock = source.slice(railStart, railEnd);

    expect(railStart).toBeGreaterThan(-1);
    expect(railBlock).toContain('opacity: 0;');
    expect(railBlock).toContain('visibility: hidden;');
    expect(railBlock).toContain('transform: translateX(-8px);');
    expect(railBlock).toContain('transition-delay: 0s, 0s, 140ms;');
    expect(railBlock).not.toContain('display: none;');
  });

  it('aligns chat entries, group activators, and leaf items from the rail start', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    setViewportWidth(1440);
    routerState.route.path = '/chat/session-1';
    routerState.route.fullPath = '/chat/session-1';

    const wrapper = mountWithVuetify(VerticalSidebarHost, {
      global: {
        stubs: {
          ChangelogDialog: {
            template: '<div class="changelog-dialog-stub"></div>',
          },
        },
      },
    });

    const customizer = useCustomizerStore();
    customizer.SET_CHAT_NAVIGATION_IN_SIDEBAR(true);
    customizer.mini_sidebar = false;
    customizer.Sidebar_drawer = true;
    await flushPromises();

    const drawer = wrapper.get('.leftSidebar');
    expect(drawer.classes()).toContain('navigation-rail');
    const chatEntry = drawer.get('.sidebar-chat-entry');
    const navItems = drawer.findAll('.nav-item');
    expect(chatEntry.classes()).toContain('nav-item');
    expect(navItems.length).toBeGreaterThanOrEqual(3);
    for (const item of navItems) {
      expect(item.find('.v-list-item__prepend .v-icon').exists()).toBe(true);
    }

    const source = readFileSync(
      resolve(
        process.cwd(),
        'src/layouts/full/vertical-sidebar/VerticalSidebar.vue',
      ),
      'utf8',
    );
    const selectorStart = source.indexOf(
      '.navigation-rail :deep(.nav-item),\n.navigation-rail .sidebar-chat-entry {',
    );
    const ruleEnd = source.indexOf('\n}', selectorStart);
    const railItemRule = source.slice(selectorStart, ruleEnd);

    expect(selectorStart).toBeGreaterThan(-1);
    expect(railItemRule).toContain('grid-template-columns: 24px 0 0;');
    expect(railItemRule).toContain('justify-content: start;');
    expect(railItemRule).not.toContain('justify-content: center;');
    expect(source).toContain(
      '.navigation-rail :deep(.sidebar-chat-entry .v-list-item__prepend) {',
    );
    expect(source).toContain(
      '  :deep(.sidebar-chat-entry .v-list-item__prepend > .v-list-item__spacer) {',
    );
    expect(source).toContain('  width: 0 !important;');
    expect(source).toContain(
      '.navigation-rail :deep(.sidebar-chat-entry .v-list-item__content),',
    );
    wrapper.unmount();
  });

  it('persists the sidebar chat navigation setting', () => {
    const customizer = useCustomizerStore();
    customizer.SET_CHAT_NAVIGATION_IN_SIDEBAR(true);
    expect(localStorage.getItem('chatNavigationInSidebar')).toBe('true');
    expect(customizer.chatNavigationInSidebar).toBe(true);
  });
});
