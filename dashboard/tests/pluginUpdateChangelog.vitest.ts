import { flushPromises } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import PluginUpdateChangelog from '@/views/extension/PluginUpdateChangelog.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const CHANGELOG_URL = 'https://market.example/changelog.md';

function markdownResponse(body: string, contentType = 'text/markdown') {
  return new Response(body, {
    status: 200,
    headers: { 'content-type': `${contentType}; charset=utf-8` },
  });
}

function mountChangelog(url = CHANGELOG_URL) {
  return mountWithVuetify(PluginUpdateChangelog, {
    props: { url },
  });
}

describe('PluginUpdateChangelog', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('requests the changelog anonymously on mount and renders safe markdown', async () => {
    const fetchMock = vi.fn(async () =>
      markdownResponse(
        '# Changes\n\n[site](https://example.com/a) [bad](http://insecure.example) ![logo](https://cdn.example/logo.png) <script>alert(1)</script>',
      ),
    );
    vi.stubGlobal('fetch', fetchMock);

    const wrapper = mountChangelog();
    await flushPromises();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      RequestInit,
    ];
    expect(url).toBe(CHANGELOG_URL);
    expect(init.credentials).toBe('omit');

    const body = wrapper.get('.update-changelog__body');
    expect(body.text()).toContain('Changes');
    expect(body.html()).not.toContain('insecure.example');
    expect(body.html()).not.toContain('<script');
    const links = body.findAll('a');
    expect(links[0]?.attributes('href')).toBe('https://example.com/a');
    expect(links[0]?.attributes('target')).toBe('_blank');
    expect(links[0]?.attributes('rel')).toBe('noopener noreferrer');
    expect(links[1]?.attributes('href')).toBeUndefined();
    expect(body.get('img').attributes('src')).toBe(
      'https://cdn.example/logo.png',
    );
    wrapper.unmount();
  });

  it.each([204, 404, 410])(
    'reports a missing changelog for HTTP %i',
    async (status) => {
      vi.stubGlobal(
        'fetch',
        vi.fn(async () => new Response(status === 204 ? null : '', { status })),
      );
      const wrapper = mountChangelog();
      await flushPromises();

      expect(wrapper.emitted('missing')).toEqual([[]]);
      wrapper.unmount();
    },
  );

  it('reports a missing changelog when the markdown renders empty', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => markdownResponse('   ')),
    );
    const wrapper = mountChangelog();
    await flushPromises();

    expect(wrapper.emitted('missing')).toEqual([[]]);
    wrapper.unmount();
  });

  it('reports load failures and retries the request', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response('nope', { status: 500 }))
      .mockResolvedValueOnce(markdownResponse('Recovered'));
    vi.stubGlobal('fetch', fetchMock);

    const wrapper = mountChangelog();
    await flushPromises();

    expect(wrapper.text()).toContain('Could not load the changelog.');
    const retry = wrapper
      .findAll('button')
      .find((button) => button.text().includes('Retry'));
    await retry?.trigger('click');
    await flushPromises();

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(wrapper.get('.update-changelog__body').text()).toContain(
      'Recovered',
    );
    wrapper.unmount();
  });

  it('rejects unexpected content types', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => markdownResponse('<html></html>', 'text/html')),
    );

    const wrapper = mountChangelog();
    await flushPromises();

    expect(wrapper.text()).toContain('Could not load the changelog.');
    expect(wrapper.emitted('missing')).toBeUndefined();
    wrapper.unmount();
  });
});
