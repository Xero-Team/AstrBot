import { describe, expect, it } from 'vitest';
import ConversationHistoryPreview from '@/components/conversation/ConversationHistoryPreview.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

describe('ConversationHistoryPreview', () => {
  it('sanitizes markdown HTML and uses a data attribute for font size', () => {
    const wrapper = mountWithVuetify(ConversationHistoryPreview, {
      props: {
        messages: [
          {
            role: 'assistant',
            content:
              '<script>alert(1)</script> ![xss](javascript:alert(1)) [xss](javascript:alert(1)) [ok](https://example.com) **ok**',
          },
        ],
      },
    });

    const preview = wrapper.get('.history-preview');
    expect(preview.attributes('style')).toBeUndefined();
    expect(preview.attributes('data-font-size')).toBe('13');
    expect(wrapper.find('script').exists()).toBe(false);
    expect(wrapper.find('img').exists()).toBe(false);
    expect(wrapper.find('a[href^="javascript:"]').exists()).toBe(false);
    const safeLink = wrapper.get('.record-markdown a');
    expect(safeLink.attributes('href')).toBe('https://example.com');
    expect(safeLink.attributes('target')).toBe('_blank');
    expect(safeLink.attributes('rel')).toBe('noopener noreferrer');
    expect(wrapper.get('.record-markdown').html()).toContain(
      '<strong>ok</strong>',
    );
  });

  it('shows the latest 30 messages and loads earlier pages on demand', async () => {
    const messages = Array.from({ length: 45 }, (_, index) => ({
      role: 'user',
      content: `message ${index + 1}`,
    }));
    const wrapper = mountWithVuetify(ConversationHistoryPreview, {
      props: { messages },
    });

    expect(wrapper.findAll('.history-record')).toHaveLength(30);
    expect(wrapper.findAll('.history-record')[0].text()).toContain('16');
    expect(wrapper.findAll('.history-record')[29].text()).toContain('45');
    await wrapper.get('.show-earlier').trigger('click');
    expect(wrapper.findAll('.history-record')).toHaveLength(45);
    expect(wrapper.findAll('.history-record')[0].text()).toContain('01');
    expect(wrapper.find('.show-earlier').exists()).toBe(false);
  });

  it('excludes internal checkpoints from preview pagination', () => {
    const messages = [
      { role: '_checkpoint', content: 'internal' },
      ...Array.from({ length: 35 }, (_, index) => ({
        role: 'user',
        content: `message ${index + 1}`,
      })),
    ];
    const wrapper = mountWithVuetify(ConversationHistoryPreview, {
      props: { messages },
    });

    expect(wrapper.findAll('.history-record')).toHaveLength(30);
    expect(wrapper.findAll('.history-record')[0].text()).toContain('06');
    expect(wrapper.find('.show-earlier').exists()).toBe(true);
  });
});
