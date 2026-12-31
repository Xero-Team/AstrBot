import { describe, expect, it } from 'vitest';
import {
  normalizeVersionForCompare,
  versionsMismatch,
} from '@/utils/versionCompare';

describe('versionCompare', () => {
  it('ignores a leading v and SemVer build metadata', () => {
    const sha = '4a7cd5f341dfef38fee4a32174098269f0956f4e';

    expect(normalizeVersionForCompare(`v4.30.5+${sha}`)).toBe('4.30.5');
    expect(versionsMismatch('4.30.5', `v4.30.5+${sha}`)).toBe(false);
    expect(versionsMismatch('v4.30.0-beta.2', `v4.30.0-beta.2+${sha}`)).toBe(
      false,
    );
    expect(versionsMismatch('4.30.5', `v4.30.4+${sha}`)).toBe(true);
    expect(versionsMismatch('4.30.0-beta.2', `v4.30.0-beta.3+${sha}`)).toBe(
      true,
    );
    expect(versionsMismatch('4.30.5', '')).toBe(false);
    expect(versionsMismatch(null, `v4.30.5+${sha}`)).toBe(false);
  });
});
