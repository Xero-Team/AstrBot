export type JevClassifierValidationKey =
  'https' | 'key' | 'model' | 'timeout' | 'totalTimeout' | 'maxConcurrency';

type JevClassifierConfig = Record<string, unknown>;

const CLASSIFIER_TYPES = new Set([
  'jev_systemone',
  'openai_decision',
  'gemini_decision',
]);

export function isJevClassifierConfig(config: JevClassifierConfig): boolean {
  return (
    config.provider_type === 'classifier' ||
    CLASSIFIER_TYPES.has(String(config.type || ''))
  );
}

export function validateJevClassifierConfig(
  config: JevClassifierConfig,
): JevClassifierValidationKey | null {
  if (!isJevClassifierConfig(config)) return null;

  const apiBase = String(config.api_base || '').trim();
  if (!apiBase.startsWith('https://')) return 'https';

  const keys = Array.isArray(config.key)
    ? config.key.filter((key) => String(key || '').trim())
    : [];
  if (keys.length === 0) return 'key';

  if (!String(config.model || '').trim()) return 'model';

  const timeout = Number(config.timeout);
  if (!Number.isFinite(timeout) || timeout <= 0) return 'timeout';

  if (config.total_timeout !== undefined) {
    const totalTimeout = Number(config.total_timeout);
    if (!Number.isFinite(totalTimeout) || totalTimeout <= 0) {
      return 'totalTimeout';
    }
  }

  if (config.max_concurrency !== undefined) {
    const maxConcurrency = Number(config.max_concurrency);
    if (!Number.isInteger(maxConcurrency) || maxConcurrency <= 0) {
      return 'maxConcurrency';
    }
  }

  return null;
}
