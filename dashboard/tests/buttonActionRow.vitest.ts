import { describe, expect, it } from 'vitest';
import ButtonActionRow from '@/components/chat/ButtonActionRow.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

describe('ButtonActionRow', () => {
  it('renders callback and URL buttons and emits callback payloads', async () => {
    const wrapper = mountWithVuetify(ButtonActionRow, {
      props: {
        part: {
          type: 'actionrow',
          buttons: [
            {
              id: 'confirm',
              label: 'Confirm',
              style: 'primary',
              action: { type: 'callback', callback_data: 'astrbot:abc' },
            },
            {
              id: 'docs',
              label: 'Docs',
              style: 'success',
              action: { type: 'url', url: 'https://example.com/docs' },
            },
          ],
        },
      },
    });

    const buttons = wrapper.findAll('button.message-button');
    expect(buttons).toHaveLength(1);
    expect(buttons[0].classes()).toContain('style-primary');
    await buttons[0].trigger('click');
    expect(wrapper.emitted('callback')).toEqual([['astrbot:abc']]);

    const link = wrapper.find('a.message-button');
    expect(link.attributes('href')).toBe('https://example.com/docs');
    expect(link.attributes('rel')).toBe('noopener noreferrer');
    expect(link.classes()).toContain('style-success');
  });

  it('drops malformed buttons and unsafe URL schemes', () => {
    const wrapper = mountWithVuetify(ButtonActionRow, {
      props: {
        part: {
          type: 'actionrow',
          buttons: [
            null,
            { id: '', label: 'Missing id', action: { type: 'callback' } },
            {
              id: 'bad-url',
              label: 'Bad URL',
              action: { type: 'url', url: 'javascript:alert(1)' },
            },
            {
              id: 'relative',
              label: 'Relative',
              action: { type: 'url', url: '/relative' },
            },
            {
              id: 'bad-callback',
              label: 'Bad callback',
              action: { type: 'callback' },
            },
          ],
        },
      },
    });

    expect(wrapper.find('.message-button').exists()).toBe(false);
  });

  it('defaults unknown button styles and tolerates missing buttons', () => {
    const wrapper = mountWithVuetify(ButtonActionRow, {
      props: {
        part: { type: 'actionrow', buttons: [{ id: 'a', label: 'A' }] },
      },
    });
    expect(wrapper.find('.message-button').exists()).toBe(false);

    const defaultStyle = mountWithVuetify(ButtonActionRow, {
      props: {
        part: {
          type: 'actionrow',
          buttons: [
            {
              id: 'a',
              label: 'A',
              style: 'unknown',
              action: { type: 'callback', callback_data: 'astrbot:a' },
            },
          ],
        },
      },
    });
    expect(defaultStyle.find('.message-button').classes()).toContain(
      'style-default',
    );
  });
});
