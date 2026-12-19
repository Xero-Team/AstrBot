import { describe, expect, it } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import ConfigItemRenderer from '@/components/shared/ConfigItemRenderer.vue';
import ListConfigItem from '@/components/shared/ListConfigItem.vue';
import ObjectEditor from '@/components/shared/ObjectEditor.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

describe('config editor dialog layouts', () => {
  it('renders the list editor inside a constrained scrollable dialog', async () => {
    const wrapper = mountWithVuetify(ListConfigItem, {
      props: {
        modelValue: ['alpha', 'beta'],
        preferSingleItem: false,
      },
    });

    await wrapper.find('button').trigger('click');
    await flushPromises();

    expect(
      document.body.querySelector('.list-config-dialog__card'),
    ).not.toBeNull();
    expect(
      document.body.querySelector('.list-config-dialog__content'),
    ).not.toBeNull();

    wrapper.unmount();
  });

  it('masks secret string fields without browser-password autofill attributes', async () => {
    const wrapper = mountWithVuetify(ConfigItemRenderer, {
      props: {
        modelValue: 'sk-secret',
        itemMeta: { type: 'string', secret: true },
        pluginName: 'demo',
        configKey: 'api_key',
      },
    });
    await flushPromises();

    const field = wrapper.find('.v-text-field');
    const input = field.find('input');
    expect(field.classes()).toContain('config-secret-masked');
    expect(input.attributes('type')).toBe('text');
    expect(input.attributes('autocomplete')).toBe('off');
    expect(input.attributes('autocapitalize')).toBe('off');
    expect(input.attributes('spellcheck')).toBe('false');

    await field.find('.v-field__append-inner .v-icon').trigger('click');
    await flushPromises();
    expect(field.classes()).not.toContain('config-secret-masked');
    wrapper.unmount();
  });

  it('masks secret list fields without browser-password autofill attributes', async () => {
    const wrapper = mountWithVuetify(ListConfigItem, {
      props: {
        modelValue: ['sk-secret'],
        secret: true,
      },
    });
    await flushPromises();

    const field = wrapper.find('.v-text-field');
    const input = field.find('input');
    expect(field.classes()).toContain('config-secret-masked');
    expect(input.attributes('type')).toBe('text');
    expect(input.attributes('autocomplete')).toBe('off');
    expect(input.attributes('autocapitalize')).toBe('off');
    expect(input.attributes('spellcheck')).toBe('false');

    await field.find('.v-field__append-inner .v-icon').trigger('click');
    await flushPromises();
    expect(field.classes()).not.toContain('config-secret-masked');
    wrapper.unmount();
  });

  it('renders the object editor inside a constrained scrollable dialog', async () => {
    const wrapper = mountWithVuetify(ObjectEditor, {
      props: {
        modelValue: {
          Authorization: 'Bearer token',
          'X-Custom-Header': 'astrbot',
        },
      },
    });

    await wrapper.find('button').trigger('click');
    await flushPromises();

    expect(
      document.body.querySelector('.object-editor-dialog__card'),
    ).not.toBeNull();
    expect(
      document.body.querySelector('.object-editor-dialog__content'),
    ).not.toBeNull();

    wrapper.unmount();
  });
});
