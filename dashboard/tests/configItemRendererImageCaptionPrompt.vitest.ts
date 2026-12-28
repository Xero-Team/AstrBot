import { describe, expect, it, vi } from 'vitest';
import ConfigItemRenderer from '@/components/shared/ConfigItemRenderer.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

vi.mock('@/utils/monacoLoader', () => ({}));

function mountCaptionPrompt(
  modelValue: string,
  configRoot: Record<string, unknown>,
) {
  return mountWithVuetify(ConfigItemRenderer, {
    props: {
      modelValue,
      itemMeta: { type: 'text' },
      configKey: 'provider_ltm_settings.image_caption_prompt',
      configRoot,
    },
  });
}

describe('ConfigItemRenderer inherited image caption prompt', () => {
  it('displays the general image caption prompt for an empty or whitespace override', () => {
    for (const modelValue of ['', '   ']) {
      const wrapper = mountCaptionPrompt(modelValue, {
        provider_settings: { image_caption_prompt: 'Describe the image' },
      });
      const textarea = wrapper.find('textarea');
      expect((textarea.element as HTMLTextAreaElement).value).toBe(
        'Describe the image',
      );
      wrapper.unmount();
    }
  });

  it('emits an edited override and restores the inherited prompt after clearing on blur', async () => {
    const wrapper = mountCaptionPrompt('', {
      provider_settings: { image_caption_prompt: 'Describe the image' },
    });
    const textarea = wrapper.find('textarea');

    await textarea.setValue('Custom prompt');
    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual([
      'Custom prompt',
    ]);
    await wrapper.setProps({ modelValue: 'Custom prompt' });
    expect((textarea.element as HTMLTextAreaElement).value).toBe(
      'Custom prompt',
    );

    await textarea.setValue('');
    expect(wrapper.emitted('update:modelValue')?.[1]).toEqual(['']);
    await wrapper.setProps({ modelValue: '' });
    await textarea.trigger('blur');
    expect((textarea.element as HTMLTextAreaElement).value).toBe(
      'Describe the image',
    );
    wrapper.unmount();
  });
});
