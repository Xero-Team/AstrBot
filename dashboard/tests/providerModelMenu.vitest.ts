import { beforeEach, describe, expect, it, vi } from 'vitest';
import ProviderModelMenu from '@/components/chat/ProviderModelMenu.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

vi.mock('@/utils/toast', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn() }),
}));

vi.mock('@/api/v1', () => ({
  providerApi: {
    listByProviderType: vi.fn(async () => ({
      data: {
        status: 'ok',
        model_metadata: {},
        data: [],
      },
    })),
    test: vi.fn(),
  },
}));

describe('ProviderModelMenu', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('shows the saved model name with the provider ID as tooltip', () => {
    localStorage.setItem('selectedProvider', 'provider-1');
    localStorage.setItem('selectedProviderModel', 'gpt-4o');

    const wrapper = mountWithVuetify(ProviderModelMenu);

    expect(wrapper.find('.provider-trigger-title').text()).toBe('gpt-4o');
    expect(wrapper.find('.provider-trigger').attributes('title')).toBe(
      'provider-1',
    );
  });
});
