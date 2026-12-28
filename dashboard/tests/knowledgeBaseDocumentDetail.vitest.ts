import { flushPromises } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import DocumentDetail from '@/views/knowledge-base/DocumentDetail.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const api = vi.hoisted(() => ({
  document: vi.fn(),
  chunks: vi.fn(),
  reindexDocument: vi.fn(),
  deleteChunk: vi.fn(),
}));

vi.mock('@/api/v1', () => ({ knowledgeApi: api }));

vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { kbId: 'kb-1', docId: 'doc-1' } }),
}));

vi.mock('@/i18n/composables', () => ({
  useModuleI18n: () => ({ tm: (key: string) => key }),
}));

vi.mock('@/utils/toast', () => ({ useToast: () => ({ toast: vi.fn() }) }));

vi.mock('@/utils/confirmDialog', () => ({
  useConfirmDialog: () => undefined,
  askForConfirmation: vi.fn().mockResolvedValue(true),
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function ok(data: unknown) {
  return { data: { status: 'ok', data } };
}

function chunk(id: string, index: number) {
  return {
    chunk_id: id,
    chunk_index: index,
    content: `content-${id}`,
    char_count: 12,
  };
}

describe('DocumentDetail chunk loading', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.document.mockResolvedValue(
      ok({ doc_name: 'Doc', file_type: 'md', source_stored: true }),
    );
  });

  it('ignores stale chunk responses and failures from earlier requests', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const first = deferred<unknown>();
    const second = deferred<unknown>();
    api.chunks
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const wrapper = mountWithVuetify(DocumentDetail);
    await flushPromises();
    expect(api.chunks).toHaveBeenCalledTimes(1);

    (
      wrapper.vm as unknown as { handlePageChange: (page: number) => void }
    ).handlePageChange(2);
    expect(api.chunks).toHaveBeenCalledTimes(2);

    second.resolve(ok({ items: [chunk('fresh', 1)], total: 1 }));
    await flushPromises();
    first.reject(new Error('stale failure'));
    await flushPromises();

    expect(wrapper.text()).toContain('content-fresh');
    expect(wrapper.text()).not.toContain('content-stale');
    expect(wrapper.text()).not.toContain('states.chunksLoadError');
    expect(errorSpy).not.toHaveBeenCalled();

    const third = deferred<unknown>();
    const fourth = deferred<unknown>();
    api.chunks
      .mockReturnValueOnce(third.promise)
      .mockReturnValueOnce(fourth.promise);
    (
      wrapper.vm as unknown as { handlePageChange: (page: number) => void }
    ).handlePageChange(1);
    (
      wrapper.vm as unknown as { handlePageChange: (page: number) => void }
    ).handlePageChange(2);
    fourth.resolve(ok({ items: [chunk('newer', 2)], total: 1 }));
    await flushPromises();
    third.resolve(ok({ items: [chunk('stale', 0)], total: 1 }));
    await flushPromises();

    expect(wrapper.text()).toContain('content-newer');
    expect(wrapper.text()).not.toContain('content-stale');

    errorSpy.mockRestore();
    wrapper.unmount();
  });
});
