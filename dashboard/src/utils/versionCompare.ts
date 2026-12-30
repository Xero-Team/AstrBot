export function normalizeVersionForCompare(version?: string | null): string {
  return String(version || '')
    .trim()
    .replace(/^v/i, '')
    .replace(/\+.*$/, '');
}

export function versionsMismatch(
  versionA?: string | null,
  versionB?: string | null,
): boolean {
  const normalizedA = normalizeVersionForCompare(versionA);
  const normalizedB = normalizeVersionForCompare(versionB);
  return Boolean(normalizedA && normalizedB && normalizedA !== normalizedB);
}
