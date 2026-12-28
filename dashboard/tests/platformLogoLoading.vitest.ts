import { beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  types: vi.fn(),
  tokenUrl: vi.fn((token: string) => `/api/v1/files/tokens/${token}`),
}));

vi.mock('@/api/v1', () => ({
  botApi: { types: api.types },
  fileApi: { tokenUrl: api.tokenUrl },
}));

async function loadPlatformUtils() {
  vi.resetModules();
  return import('@/utils/platformUtils');
}

describe('platform logo token loading', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('registers dynamic logo tokens and replaces stale entries', async () => {
    const { getPlatformIcon, setPlatformLogoTokens } =
      await loadPlatformUtils();

    setPlatformLogoTokens({
      custom: 'token-1',
      ignored: 42 as unknown as string,
      '': 'empty-name',
    });

    expect(getPlatformIcon('custom')).toBe('/api/v1/files/tokens/token-1');
    expect(api.tokenUrl).toHaveBeenCalledWith('token-1');

    setPlatformLogoTokens({ other: 'token-2' }, { replace: true });

    expect(getPlatformIcon('custom')).toBeUndefined();
    expect(getPlatformIcon('other')).toBe('/api/v1/files/tokens/token-2');

    setPlatformLogoTokens(null);

    expect(getPlatformIcon('other')).toBe('/api/v1/files/tokens/token-2');
  });

  it('loads adapter logos once and caches them until forced', async () => {
    api.types.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          bot_types: [
            { type: 'custom', logo_token: 'token-1' },
            { type: 'without-logo' },
            { type: 'bad-token', logo_token: 123 },
          ],
        },
      },
    });
    const { ensurePlatformLogosLoaded, getPlatformIcon } =
      await loadPlatformUtils();

    await ensurePlatformLogosLoaded();

    expect(getPlatformIcon('custom')).toBe('/api/v1/files/tokens/token-1');
    expect(api.types).toHaveBeenCalledTimes(1);

    await ensurePlatformLogosLoaded();

    expect(api.types).toHaveBeenCalledTimes(1);

    api.types.mockResolvedValue({
      data: { status: 'ok', data: { bot_types: [] } },
    });

    await ensurePlatformLogosLoaded(true);

    expect(api.types).toHaveBeenCalledTimes(2);
    expect(getPlatformIcon('custom')).toBeUndefined();
  });

  it('reloads shared tokens when a rendered dynamic logo fails to load', async () => {
    api.types.mockResolvedValueOnce({
      data: {
        status: 'ok',
        data: { bot_types: [{ type: 'custom', logo_token: 'token-1' }] },
      },
    });
    const {
      ensurePlatformLogosLoaded,
      getPlatformIcon,
      refreshPlatformLogosOnError,
    } = await loadPlatformUtils();
    await ensurePlatformLogosLoaded();

    const otherImage = document.createElement('img');
    otherImage.setAttribute('src', '/static/logo.png');
    refreshPlatformLogosOnError({ target: otherImage } as unknown as Event);
    refreshPlatformLogosOnError({ target: {} } as unknown as Event);
    expect(api.types).toHaveBeenCalledTimes(1);

    api.types.mockResolvedValueOnce({
      data: {
        status: 'ok',
        data: { bot_types: [{ type: 'custom', logo_token: 'token-2' }] },
      },
    });
    const logoImage = document.createElement('img');
    logoImage.setAttribute('src', '/api/v1/files/tokens/token-1');
    refreshPlatformLogosOnError({ target: logoImage } as unknown as Event);
    await vi.waitFor(() => expect(api.types).toHaveBeenCalledTimes(2));
    expect(getPlatformIcon('custom')).toBe('/api/v1/files/tokens/token-2');

    logoImage.setAttribute('src', '/api/v1/files/tokens/token-2');
    refreshPlatformLogosOnError({ target: logoImage } as unknown as Event);
    expect(api.types).toHaveBeenCalledTimes(2);
  });

  it('deduplicates concurrent loads and recovers after a failure', async () => {
    let resolveTypes!: (value: unknown) => void;
    api.types.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveTypes = resolve;
      }),
    );
    const { ensurePlatformLogosLoaded, getPlatformIcon } =
      await loadPlatformUtils();

    const first = ensurePlatformLogosLoaded();
    const second = ensurePlatformLogosLoaded();

    resolveTypes({
      data: {
        status: 'ok',
        data: { bot_types: [{ type: 'custom', logo_token: 'token-1' }] },
      },
    });
    await Promise.all([first, second]);

    expect(api.types).toHaveBeenCalledTimes(1);
    expect(getPlatformIcon('custom')).toBe('/api/v1/files/tokens/token-1');

    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    api.types.mockRejectedValueOnce(new Error('offline'));
    const fresh = await loadPlatformUtils();

    await fresh.ensurePlatformLogosLoaded(true);

    expect(warn).toHaveBeenCalledWith(
      'Failed to load platform logos:',
      expect.any(Error),
    );
  });
});
