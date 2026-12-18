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

describe('PluginUpdateChangelog', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('renders nothing for a URL that is not anonymous https', () => {
    for (const url of [
      '',
      'http://market.example/changelog.md',
      'https://user:pw@market.example/changelog.md',
    ]) {
      const wrapper = mountWithVuetify(PluginUpdateChangelog, {
        props: { url, version: '1.2.0', expanded: false },
      });
      expect(wrapper.find('.update-changelog').exists()).toBe(false);
      expect(wrapper.text()).toBe('');
      wrapper.unmount();
    }
  });

  it('requests the changelog anonymously when expanded and renders safe markdown', async () => {
    const fetchMock = vi.fn(async () =>
      markdownResponse(
        '# Changes\n\n[site](https://example.com/a) [bad](http://insecure.example) ![logo](https://cdn.example/logo.png) <script>alert(1)</script>',
      ),
    );
    vi.stubGlobal('fetch', fetchMock);

    const wrapper = mountWithVuetify(PluginUpdateChangelog, {
      props: { url: CHANGELOG_URL, version: '1.2.0', expanded: false },
    });

    expect(wrapper.get('button').text()).toContain('View 1.2.0 changelog');
    expect(fetchMock).not.toHaveBeenCalled();

    await wrapper.get('button').trigger('click');
    expect(wrapper.emitted('update:expanded')?.[0]).toEqual([true]);

    await wrapper.setProps({ expanded: true });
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

  it('reports load failures and retries the request', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response('nope', { status: 404 }))
      .mockResolvedValueOnce(markdownResponse('Recovered'));
    vi.stubGlobal('fetch', fetchMock);

    const wrapper = mountWithVuetify(PluginUpdateChangelog, {
      props: { url: CHANGELOG_URL, version: '2.0.0', expanded: true },
    });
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

  it('rejects unexpected content types and shows the empty state', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(markdownResponse('<html></html>', 'text/html'))
      .mockResolvedValueOnce(markdownResponse('   '));
    vi.stubGlobal('fetch', fetchMock);

    const htmlWrapper = mountWithVuetify(PluginUpdateChangelog, {
      props: { url: CHANGELOG_URL, version: '3.0.0', expanded: true },
    });
    await flushPromises();
    expect(htmlWrapper.text()).toContain('Could not load the changelog.');
    htmlWrapper.unmount();

    const emptyWrapper = mountWithVuetify(PluginUpdateChangelog, {
      props: { url: CHANGELOG_URL, version: '3.0.0', expanded: true },
    });
    await flushPromises();
    expect(emptyWrapper.text()).toContain('No changelog');
    emptyWrapper.unmount();
  });
});
