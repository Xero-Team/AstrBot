import { afterEach, describe, expect, it, vi } from 'vitest';

import { logger } from '@/utils/logger';

describe('logger', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('forwards every level to the console in development', () => {
    vi.stubEnv('DEV', true);
    const debug = vi.spyOn(console, 'debug').mockImplementation(() => {});
    const log = vi.spyOn(console, 'log').mockImplementation(() => {});
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});

    logger.debug('debug', 1);
    logger.log('log', 2);
    logger.warn('warn', 3);
    logger.error('error', 4);

    expect(debug).toHaveBeenCalledWith('debug', 1);
    expect(log).toHaveBeenCalledWith('log', 2);
    expect(warn).toHaveBeenCalledWith('warn', 3);
    expect(error).toHaveBeenCalledWith('error', 4);
  });

  it('keeps production output to errors only', () => {
    vi.stubEnv('DEV', false);
    const debug = vi.spyOn(console, 'debug').mockImplementation(() => {});
    const log = vi.spyOn(console, 'log').mockImplementation(() => {});
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});

    logger.debug('debug', 1);
    logger.log('log', 2);
    logger.warn('warn', 3);
    logger.error('error', 4);

    expect(debug).not.toHaveBeenCalled();
    expect(log).not.toHaveBeenCalled();
    expect(warn).not.toHaveBeenCalled();
    expect(error).toHaveBeenCalledWith('error', 4);
  });
});
