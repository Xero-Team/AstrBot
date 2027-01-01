import { describe, expect, it } from 'vitest';
import {
  isJevClassifierConfig,
  validateJevClassifierConfig,
} from '@/utils/jevClassifierConfig';

const validConfig = {
  type: 'jev_systemone',
  provider_type: 'classifier',
  api_base: 'https://api.typesafe.ai',
  key: ['$TYPESAFE_API_KEY'],
  model: 'jev-latest',
  timeout: 20,
  total_timeout: 30,
  max_concurrency: 4,
};

describe('JEV classifier configuration', () => {
  it('recognizes the JEV adapter and accepts environment key references', () => {
    expect(isJevClassifierConfig(validConfig)).toBe(true);
    expect(validateJevClassifierConfig(validConfig)).toBeNull();
  });

  it.each(['openai_decision', 'gemini_decision'])(
    'validates %s classifier configs',
    (type) => {
      const config = {
        ...validConfig,
        type,
        api_base: 'https://api.example.test/v1',
      };
      expect(isJevClassifierConfig(config)).toBe(true);
      expect(validateJevClassifierConfig(config)).toBeNull();
    },
  );

  it('recognizes classifier configs by provider_type', () => {
    expect(
      isJevClassifierConfig({
        provider_type: 'classifier',
        type: 'custom_decision',
      }),
    ).toBe(true);
  });

  it.each([
    [{ api_base: 'http://api.typesafe.ai' }, 'https'],
    [{ key: [] }, 'key'],
    [{ model: '' }, 'model'],
    [{ timeout: 0 }, 'timeout'],
    [{ total_timeout: 0 }, 'totalTimeout'],
    [{ total_timeout: Number.NaN }, 'totalTimeout'],
    [{ max_concurrency: 0 }, 'maxConcurrency'],
    [{ max_concurrency: 1.5 }, 'maxConcurrency'],
  ])('rejects invalid JEV field', (changes, expected) => {
    expect(validateJevClassifierConfig({ ...validConfig, ...changes })).toBe(
      expected,
    );
  });

  it('does not impose JEV validation on other provider types', () => {
    expect(
      validateJevClassifierConfig({
        type: 'vllm_rerank',
        api_base: 'http://local',
      }),
    ).toBeNull();
  });
});
