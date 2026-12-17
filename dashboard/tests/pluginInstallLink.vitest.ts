import { describe, expect, it } from 'vitest';
import {
  getPluginInstallReturnUrl,
  hasPluginInstallLink,
  parsePluginInstallLink,
} from '@/utils/pluginInstallLink';

const resolve = (to: string) => {
  const [pathAndQuery = ''] = to.split('#');
  const [path, queryString = ''] = pathAndQuery.split('?');
  const query: Record<string, string> = {};
  for (const pair of queryString.split('&')) {
    if (!pair) continue;
    const [key, value = ''] = pair.split('=');
    query[decodeURIComponent(key)] = decodeURIComponent(value);
  }
  return { path, query };
};

const router = { resolve };

describe('pluginInstallLink', () => {
  it('detects install links on extension routes only', () => {
    expect(
      hasPluginInstallLink({
        path: '/extension',
        query: { market_plugin_id: 'alice/weather' },
      }),
    ).toBe(true);
    expect(
      hasPluginInstallLink({
        path: '/extension-marketplace',
        query: { install_url: 'https://github.com/alice/weather' },
      }),
    ).toBe(true);
    expect(
      hasPluginInstallLink({
        path: '/extension/alice/weather',
        query: { market_plugin_id: 'alice/weather' },
      }),
    ).toBe(false);
    expect(hasPluginInstallLink({ path: '/extension', query: {} })).toBe(false);
  });

  it('returns only internal install redirects from auth queries', () => {
    expect(
      getPluginInstallReturnUrl(
        router,
        '/extension?market_plugin_id=alice%2Fweather',
      ),
    ).toBe('/extension?market_plugin_id=alice%2Fweather');
    expect(
      getPluginInstallReturnUrl(router, '/extension?open_config=demo'),
    ).toBeUndefined();
    expect(
      getPluginInstallReturnUrl(router, 'https://evil.example'),
    ).toBeUndefined();
    expect(
      getPluginInstallReturnUrl(router, '/extension\\evil'),
    ).toBeUndefined();
    expect(getPluginInstallReturnUrl(router, null)).toBeUndefined();
  });

  it('parses GitHub repository install links', () => {
    expect(
      parsePluginInstallLink({
        install_url: 'https://github.com/alice/weather/',
      }),
    ).toEqual({ repository: 'https://github.com/alice/weather/' });
    expect(
      parsePluginInstallLink({
        install_url: 'http://github.com/alice/weather',
      }),
    ).toEqual({ error: 'messages.invalidGithubRepo' });
    expect(
      parsePluginInstallLink({
        install_url: 'https://github.com/alice/weather/tree/main',
      }),
    ).toEqual({ error: 'messages.invalidGithubRepo' });
    expect(
      parsePluginInstallLink({
        install_url: 'https://github.com/alice/weather',
        market_plugin_id: 'alice/weather',
      }),
    ).toEqual({ error: 'dialogs.install.linkConflict' });
    expect(parsePluginInstallLink({ install_url: ['a', 'b'] })).toEqual({
      error: 'messages.invalidGithubRepo',
    });
  });

  it('parses marketplace plugin install links', () => {
    expect(
      parsePluginInstallLink({ market_plugin_id: 'alice/weather' }),
    ).toEqual({ pluginId: 'alice/weather', registryUrl: null });
    expect(
      parsePluginInstallLink({
        market_plugin_id: 'alice/weather',
        registry_url: 'https://market.example/plugins.json/',
      }),
    ).toEqual({
      pluginId: 'alice/weather',
      registryUrl: 'https://market.example/plugins.json',
    });
    expect(parsePluginInstallLink({})).toEqual({
      error: 'dialogs.install.invalidMarketPluginId',
    });
    expect(
      parsePluginInstallLink({ market_plugin_id: ' alice/weather' }),
    ).toEqual({ error: 'dialogs.install.invalidMarketPluginId' });
    expect(
      parsePluginInstallLink({
        market_plugin_id: 'alice/weather',
        registry_url: 'http://market.example/plugins.json',
      }),
    ).toEqual({ error: 'dialogs.install.invalidRegistryUrl' });
    expect(
      parsePluginInstallLink({
        market_plugin_id: 'alice/weather',
        registry_url: 'https://user@market.example/plugins.json',
      }),
    ).toEqual({ error: 'dialogs.install.invalidRegistryUrl' });
  });
});
