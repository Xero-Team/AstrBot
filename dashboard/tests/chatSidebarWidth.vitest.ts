import { describe, expect, it } from 'vitest';

import {
  CHAT_SIDEBAR_WIDTH,
  clampChatSidebarWidth,
} from '../src/components/chat/chatHelpers';

describe('chat sidebar width', () => {
  it('clamps drag widths into the supported range', () => {
    expect(clampChatSidebarWidth(320.4)).toBe(320);
    expect(clampChatSidebarWidth(100)).toBe(CHAT_SIDEBAR_WIDTH.min);
    expect(clampChatSidebarWidth(900)).toBe(CHAT_SIDEBAR_WIDTH.max);
  });

  it('falls back to the default for unusable values', () => {
    expect(clampChatSidebarWidth(Number.NaN)).toBe(CHAT_SIDEBAR_WIDTH.default);
    expect(clampChatSidebarWidth('300')).toBe(CHAT_SIDEBAR_WIDTH.default);
    expect(clampChatSidebarWidth(undefined)).toBe(CHAT_SIDEBAR_WIDTH.default);
  });
});
