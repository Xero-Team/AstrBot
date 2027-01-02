import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import ProjectView from '@/components/chat/ProjectView.vue';
import { chatApi } from '@/api/v1/chat';
import { initI18n } from '@/i18n/composables';
import { mountWithVuetify } from './utils/mountWithVuetify';

vi.mock('@/api/v1/chat', () => ({
  chatApi: {
    listProjectWorkspaceFiles: vi.fn(async () => ({
      data: { status: 'ok', data: { entries: [] } },
    })),
    previewProjectWorkspaceFile: vi.fn(),
  },
}));

describe('ProjectView layout', () => {
  beforeEach(async () => {
    await initI18n('zh-CN');
  });

  afterEach(async () => {
    await initI18n('en-US');
  });

  it('keeps a large session list scrollable above the composer slot', () => {
    const sessions = Array.from({ length: 120 }, (_, index) => ({
      session_id: `session-${index}`,
      display_name: `Session ${index}`,
      updated_at: '2026-08-04T12:00:00Z',
    }));
    const wrapper = mountWithVuetify(ProjectView, {
      props: {
        project: { project_id: 'project-1', title: 'Planning', emoji: 'P' },
        sessions,
      },
      slots: { default: '<div data-testid="project-composer">composer</div>' },
    });

    const list = wrapper.get('.project-sessions-list');
    const composer = wrapper.get('[data-testid="project-composer"]');
    expect(list.findAll('.project-session-item')).toHaveLength(120);
    expect(
      list.element.compareDocumentPosition(composer.element) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).not.toBe(0);
  });

  it('localizes the empty workspace state', async () => {
    const wrapper = mountWithVuetify(ProjectView, {
      props: {
        project: { project_id: 'project-1', title: 'Planning', emoji: 'P' },
        sessions: [],
      },
    });

    await flushPromises();

    expect(wrapper.find('.workspace-title').text()).toBe('工作区');
    expect(wrapper.text()).toContain('工作区暂无文件');
    expect(wrapper.text()).not.toContain('No workspace files');
  });

  it('highlights workspace file previews with the requested language', async () => {
    vi.mocked(chatApi.listProjectWorkspaceFiles).mockResolvedValueOnce({
      data: {
        status: 'ok',
        data: {
          entries: [
            {
              name: 'script.js',
              path: 'script.js',
              type: 'file',
              size: 19,
              readable: true,
            },
          ],
        },
      },
    } as never);
    vi.mocked(chatApi.previewProjectWorkspaceFile).mockResolvedValueOnce({
      data: {
        status: 'ok',
        data: {
          path: 'script.js',
          content: 'const value = 1;\n',
          size: 17,
          binary: false,
        },
      },
    } as never);
    const wrapper = mountWithVuetify(ProjectView, {
      props: {
        project: { project_id: 'project-1', title: 'Planning', emoji: 'P' },
        sessions: [],
      },
    });

    await flushPromises();
    await wrapper.get('.workspace-list .v-list-item').trigger('click');
    await vi.waitFor(
      () => {
        const preview = wrapper.get('div.workspace-preview');
        expect(preview.html()).toContain('shiki');
        expect(preview.html()).toMatch(/<span[^>]+>const<\/span>/);
      },
      { timeout: 10_000 },
    );
  });

  it('opens workspace entries with Enter and Space from the keyboard', async () => {
    const entries = [
      {
        name: 'notes.txt',
        path: 'notes.txt',
        type: 'file',
        size: 5,
        readable: true,
      },
      {
        name: 'other.txt',
        path: 'other.txt',
        type: 'file',
        size: 4,
        readable: true,
      },
    ];
    vi.mocked(chatApi.listProjectWorkspaceFiles).mockResolvedValueOnce({
      data: { status: 'ok', data: { entries } },
    } as never);
    vi.mocked(chatApi.previewProjectWorkspaceFile)
      .mockResolvedValueOnce({
        data: {
          status: 'ok',
          data: {
            path: 'notes.txt',
            content: '',
            size: 5,
            binary: false,
          },
        },
      } as never)
      .mockResolvedValueOnce({
        data: {
          status: 'ok',
          data: {
            path: 'other.txt',
            content: '',
            size: 4,
            binary: false,
          },
        },
      } as never);
    const wrapper = mountWithVuetify(ProjectView, {
      props: {
        project: { project_id: 'project-1', title: 'Planning', emoji: 'P' },
        sessions: [],
      },
    });

    await flushPromises();
    const items = wrapper.findAll('.workspace-list .v-list-item');
    await items[0].trigger('keydown', { key: 'Enter' });
    await flushPromises();
    expect(chatApi.previewProjectWorkspaceFile).toHaveBeenCalledWith(
      'project-1',
      'notes.txt',
    );

    await items[1].trigger('keydown', { key: ' ' });
    await flushPromises();
    expect(chatApi.previewProjectWorkspaceFile).toHaveBeenCalledWith(
      'project-1',
      'other.txt',
    );
    wrapper.unmount();
  });
});
