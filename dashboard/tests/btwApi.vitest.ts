import type { AxiosAdapter } from 'axios';
import { expect, it } from 'vitest';
import { httpClient } from '@/api/http';
import { btwApi } from '@/api/v1/btw';
import { configProfileApi } from '@/api/v1/config';
import { profileUpdateHeaders } from '@/utils/stepUp';

it('sends the revision alongside step-up without including it in the profile', async () => {
  const profile = { btw: { enabled: true } };
  const adapter: AxiosAdapter = async (config) => {
    expect(config.headers.get('X-Config-Revision')).toBe('first');
    expect(config.headers.get('X-AstrBot-Step-Up')).toBe('step');
    expect(JSON.parse(config.data)).toEqual(profile);
    return {
      config,
      status: 200,
      statusText: 'OK',
      headers: {},
      data: { status: 'ok', data: { revision: 'second' } },
    };
  };
  const result = await configProfileApi.update('default', profile, {
    headers: profileUpdateHeaders('first', 'step'),
    adapter,
  });
  expect(result.data.data.revision).toBe('second');
});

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
  await btwApi.listWorkSessions(undefined, options);
  await btwApi.listWorkSessions({ summary: true, config_id }, options);
  await btwApi.listWorkSessions({ config_id, session_id: 'one+two' }, options);
  expect(urls[0].pathname).toBe('/api/v1/btw/work-sessions');
  expect(urls[0].search).toBe('');
  expect(Object.fromEntries(urls[1].searchParams)).toEqual({
    config_id,
    summary: 'true',
  });
  expect(Object.fromEntries(urls[2].searchParams)).toEqual({
    config_id,
    session_id: 'one+two',
  });
});
