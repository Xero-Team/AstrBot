import { getPlatformDisplayName } from '@/utils/platformUtils';
import { stripTrailingSlashes } from '@/utils/text';
import type { InstalledPlugin } from '@/types/extensions';

export const normalizeInstallUrl = (value: unknown): string =>
  stripTrailingSlashes(String(value || '').trim());

export const isGithubRepoUrl = (value: unknown): boolean =>
  /^https:\/\/github\.com\/[^/\s]+\/[^/\s]+(?:\.git)?(?:\/tree\/[^/\s]+)?$/i.test(
    normalizeInstallUrl(value),
  );

export const hasUsableInstallMethod = (value: unknown): boolean => {
  const method = String(value || '')
    .trim()
    .toLowerCase();
  return method === 'market' || method === 'github';
};

export const hasBoundInstallSource = (extension: InstalledPlugin): boolean => {
  const source = extension.install_source;
  return (
    Boolean(source) &&
    source?.implicit !== true &&
    hasUsableInstallMethod(source?.install_method)
  );
};

export const normalizePlatformList = (platforms: unknown): string[] => {
  if (!Array.isArray(platforms)) return [];
  return platforms.filter((item): item is string => typeof item === 'string');
};

export const getPlatformDisplayList = (platforms: unknown): string[] => {
  return normalizePlatformList(platforms).map((platformId) =>
    getPlatformDisplayName(platformId),
  );
};
