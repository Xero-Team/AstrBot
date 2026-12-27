import type { AxiosAdapter } from 'axios';
import { expect, it } from 'vitest';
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
