import { ref } from 'vue';
import { describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import ConfigItemRenderer from '@/components/shared/ConfigItemRenderer.vue';
import ObjectEditor from '@/components/shared/ObjectEditor.vue';
import { useProviderModelConfigDialog } from '@/composables/useProviderModelConfigDialog';
import { mountWithVuetify } from './utils/mountWithVuetify';

vi.mock('@/utils/monacoLoader', () => ({}));

function createDialog(model?: string) {
  const dialog = useProviderModelConfigDialog({
    selectedProviderSource: ref({
      id: 'gemini',
      type: 'googlegenai_chat_completion',
    }),
    configSchema: ref({
      provider: {
        items: {
          id: {},
          model: {},
          custom_extra_body: { template_schema: {} },
        },
      },
    }),
    buildModelProviderConfig: () => ({ id: 'm', model: 'm' }),
    loadConfig: vi.fn(),
    tm: (key) => key,
    showMessage: vi.fn(),
  });
  if (model !== undefined) {
    dialog.openProviderEdit({ id: 'gemini', model });
  }
  return dialog;
}

function customExtraBodyTemplate(
  dialog: ReturnType<typeof useProviderModelConfigDialog>,
) {
  return dialog.providerModelConfigSchema.value.provider.items.custom_extra_body
    .template_schema as Record<string, unknown>;
}

describe('Gemini 4 reasoning configuration', () => {
  it('offers model-specific reasoning effort options for Gemini 4', () => {
    const dialog = createDialog('google/gemini-4-argon');
    const template = customExtraBodyTemplate(dialog);

    expect(template.reasoning_effort).toMatchObject({
      type: 'string',
      options: ['auto', 'low', 'medium', 'high'],
      name: 'provider_group.provider.custom_extra_body.template_schema.reasoning_effort.name',
    });
  });

  it('offers xhigh reasoning effort for Gemini 4 Neon', () => {
    const dialog = createDialog('google/gemini-4-neon');

    expect(customExtraBodyTemplate(dialog).reasoning_effort).toMatchObject({
      options: ['auto', 'low', 'medium', 'high', 'xhigh'],
    });
  });

  it('offers minimal reasoning effort for both Gemini Helium IDs', () => {
    for (const model of ['gemini-helium', 'gemini-4-helium']) {
      const dialog = createDialog(model);

      expect(customExtraBodyTemplate(dialog).reasoning_effort).toMatchObject({
        options: ['auto', 'minimal', 'low', 'medium', 'high', 'xhigh'],
      });
    }
  });

  it('falls back to the full reasoning effort list for unlisted Gemini 4 models', () => {
    const dialog = createDialog('gemini-4-unknown');

    expect(customExtraBodyTemplate(dialog).reasoning_effort).toMatchObject({
      options: ['auto', 'low', 'medium', 'high', 'xhigh'],
    });
  });

  it('omits reasoning effort for older Gemini models without mutating shared presets', () => {
    const gemini4 = createDialog('gemini-4-argon');
    const older = createDialog('gemini-2.5-flash');

    expect(customExtraBodyTemplate(gemini4).reasoning_effort).toBeDefined();
    expect(customExtraBodyTemplate(older).reasoning_effort).toBeUndefined();
  });

  it('initializes custom_extra_body when editing a Gemini provider', () => {
    const dialog = createDialog();
    dialog.openProviderEdit({ id: 'gemini', model: 'gemini-4-argon' });

    expect(dialog.providerEditData.value?.custom_extra_body).toEqual({});
  });

  it('renders template option fields with a select in ObjectEditor', async () => {
    const wrapper = mountWithVuetify(ObjectEditor, {
      props: {
        modelValue: {},
        itemMeta: {
          template_schema: {
            reasoning_effort: {
              name: 'Reasoning Effort',
              type: 'string',
              options: ['auto', 'low'],
            },
          },
        },
        configKey: 'provider_group.provider.custom_extra_body',
      },
      global: {
        stubs: {
          VDialog: {
            props: ['modelValue'],
            template: '<div v-if="modelValue"><slot /></div>',
          },
        },
      },
    });

    await wrapper.find('button').trigger('click');
    await flushPromises();

    expect(wrapper.find('[aria-label="Reasoning Effort"]').exists()).toBe(true);
    wrapper.unmount();
  });

  it('emits null when a nullable numeric field is cleared', async () => {
    const wrapper = mountWithVuetify(ConfigItemRenderer, {
      props: {
        modelValue: 8,
        itemMeta: { type: 'int', nullable: true },
      },
    });

    const input = wrapper.find('input[type="number"]');
    await input.setValue('');
    await input.trigger('blur');

    expect(wrapper.emitted('update:modelValue')).toEqual([[null]]);
    wrapper.unmount();
  });

  it('keeps numeric conversion for non-nullable numeric fields', async () => {
    const wrapper = mountWithVuetify(ConfigItemRenderer, {
      props: {
        modelValue: 8,
        itemMeta: { type: 'int' },
      },
    });

    const input = wrapper.find('input[type="number"]');
    await input.setValue('12');
    await input.trigger('blur');

    expect(wrapper.emitted('update:modelValue')).toEqual([[12]]);
    wrapper.unmount();
  });
});
