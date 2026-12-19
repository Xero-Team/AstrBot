import { useI18n } from '@/i18n/composables';
import type { PluginMarketCategory } from '@/types/extensions';

type I18nMap = Record<string, unknown>;

interface PluginLike {
  name?: string;
  display_name?: string;
  desc?: string;
  description?: string;
  short_desc?: string;
  i18n?: I18nMap;
}

function getLocaleData(i18n: unknown, locale: string): I18nMap | null {
  if (!i18n || typeof i18n !== 'object' || !locale) return null;
  const source = i18n as Record<string, unknown>;
  const localeData = source[locale];
  return localeData && typeof localeData === 'object'
    ? (localeData as I18nMap)
    : null;
}

function getByPath(source: unknown, key: string): unknown {
  if (!source || typeof source !== 'object' || !key) return undefined;

  const parts = key.split('.');
  let current: unknown = source;
  for (const part of parts) {
    if (!current || typeof current !== 'object' || !(part in current)) {
      return undefined;
    }
    current = (current as Record<string, unknown>)[part];
  }
  return current;
}

export function resolvePluginI18nValue(
  i18n: unknown,
  locale: string,
  key: string,
): unknown {
  const localeData = getLocaleData(i18n, locale);
  return getByPath(localeData, key);
}

export function resolvePluginI18n(
  i18n: unknown,
  locale: string,
  key: string,
  fallback = '',
): string {
  const value = resolvePluginI18nValue(i18n, locale, key);
  return value === undefined || value === null ? fallback : String(value);
}

export function usePluginI18n() {
  const { locale } = useI18n();

  const resolve = (i18n: unknown, key: string, fallback = '') => {
    return resolvePluginI18n(i18n, locale.value, key, fallback);
  };

  const resolveMetadata = (
    plugin: PluginLike,
    key: string,
    fallback = '',
  ): string => {
    const i18n = plugin?.i18n;
    return resolve(i18n, `metadata.${key}`, resolve(i18n, key, fallback));
  };

  const pluginName = (plugin: PluginLike): string => {
    const fallback = plugin?.display_name?.length
      ? plugin.display_name
      : plugin?.name;
    return resolveMetadata(plugin, 'display_name', fallback || '');
  };

  const categoryName = (category?: PluginMarketCategory | null): string => {
    const languageTag = String(locale.value || '').toLowerCase();
    const translations = Object.entries(category?.i18n || {});
    for (const candidate of [languageTag, languageTag.split('-')[0]]) {
      const translation = translations.find(
        ([tag]) => tag.toLowerCase() === candidate,
      )?.[1];
      const label =
        translation && typeof translation === 'object'
          ? (translation as I18nMap).display_name
          : undefined;
      if (typeof label === 'string' && label.trim()) {
        return label.trim();
      }
    }
    return typeof category?.display_name === 'string'
      ? category.display_name.trim()
      : '';
  };

  const pluginDesc = (plugin: PluginLike, fallback = ''): string => {
    return resolveMetadata(
      plugin,
      'desc',
      fallback || plugin?.desc || plugin?.description || '',
    );
  };

  const pluginShortDesc = (plugin: PluginLike, fallback = ''): string => {
    return resolveMetadata(
      plugin,
      'short_desc',
      fallback ||
        plugin?.short_desc ||
        plugin?.desc ||
        plugin?.description ||
        '',
    );
  };

  const configValue = (i18n: unknown, path: string, attr: string): unknown => {
    const key = path ? `config.${path}.${attr}` : `config.${attr}`;
    return resolvePluginI18nValue(i18n, locale.value, key);
  };

  const configText = (
    i18n: unknown,
    path: string,
    attr: string,
    fallback = '',
  ): string => {
    const key = path ? `config.${path}.${attr}` : `config.${attr}`;
    return resolve(i18n, key, fallback);
  };

  return {
    locale,
    resolve,
    pluginName,
    categoryName,
    pluginDesc,
    pluginShortDesc,
    configValue,
    configText,
  };
}
