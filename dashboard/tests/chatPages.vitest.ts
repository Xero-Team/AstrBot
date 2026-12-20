import { describe, expect, it, vi } from 'vitest';
import ChatPage from '@/views/ChatPage.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

vi.mock('@/components/chat/Chat.vue', () => ({
  default: {
    template: '<div data-testid="chat-stub" />',
  },
}));

describe('Chat pages', () => {
  it('mounts ChatPage with the session Chat surface', () => {
    const wrapper = mountWithVuetify(ChatPage);
    expect(wrapper.get('[data-testid="chat-stub"]').exists()).toBe(true);
  });
});
