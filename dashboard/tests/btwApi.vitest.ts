import type { AxiosAdapter } from 'axios';
import { expect, it } from 'vitest';
import { httpClient } from '@/api/http';
import { btwApi } from '@/api/v1/btw';

it('encodes BTW filters in the generated URL and forwards transport options', async () => {
  const urls: URL[] = [];
  const controller = new AbortController();
  const adapter: AxiosAdapter = async (config) => {
    urls.push(new URL(httpClient.getUri(config), 'https://example.test'));
    expect(config.timeout).toBe(12000);
    expect(config.signal).toBe(controller.signal);
    return {
      config,
      status: 200,
      statusText: 'OK',
      headers: {},
      data: { status: 'ok', data: { sessions: [] } },
    };
  };
  const options = { adapter, timeout: 12000, signal: controller.signal };
  const config_id = '工作 / A&B';
  await btwApi.listWorkSessions(options);
  await btwApi.listWorkSessions({}, options);
  await btwApi.listWorkSessions({ summary: true, config_id }, options);
  await btwApi.listWorkSessions({ config_id, session_id: 'one+two' }, options);
  expect(urls[0].pathname).toBe('/api/v1/btw/work-sessions');
  expect(urls[0].search).toBe('');
  expect(urls[1].pathname).toBe('/api/v1/btw/work-sessions');
  expect(urls[1].search).toBe('');
  expect(Object.fromEntries(urls[2].searchParams)).toEqual({
    config_id,
    summary: 'true',
  });
  expect(Object.fromEntries(urls[3].searchParams)).toEqual({
    config_id,
    session_id: 'one+two',
  });
});
