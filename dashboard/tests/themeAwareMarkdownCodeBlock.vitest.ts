import { describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import ThemeAwareMarkdownCodeBlock from '@/components/shared/ThemeAwareMarkdownCodeBlock.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const copyToClipboardMock = vi.hoisted(() => vi.fn());

vi.mock('@/utils/clipboard', () => ({
  copyToClipboard: copyToClipboardMock,
}));

vi.mock('markstream-vue', () => ({
  CodeBlockNode: {
    name: 'CodeBlockNode',
    props: ['node', 'isDark', 'codeBlockOptions', 'clipboardWriter'],
    emits: ['copy'],
    template: '<pre class="code-block-stub">{{ node.language }}</pre>',
  },
}));

describe('ThemeAwareMarkdownCodeBlock fence language', () => {
  it('holds highlight until a prefix language is settled', async () => {
    const wrapper = mountWithVuetify(ThemeAwareMarkdownCodeBlock, {
      props: {
        node: {
          type: 'code_block',
          language: 'c',
          code: '',
          raw: '',
          loading: true,
        },
      },
    });
    await flushPromises();
    expect(wrapper.get('.code-block-stub').text()).toBe('text');

    await wrapper.setProps({
      node: {
        type: 'code_block',
        language: 'cpp',
        code: '',
        raw: '',
        loading: true,
      },
    });
    await flushPromises();
    expect(wrapper.get('.code-block-stub').text()).toBe('cpp');

    await wrapper.setProps({
      node: {
        type: 'code_block',
        language: 'c',
        code: 'int main() { return 0; }\n',
        raw: 'int main() { return 0; }\n',
        loading: true,
      },
    });
    await flushPromises();
    expect(wrapper.get('.code-block-stub').text()).toBe('c');
  });

  it('forwards merged code block options and a clipboard writer', async () => {
    copyToClipboardMock.mockResolvedValue(false);
    const wrapper = mountWithVuetify(ThemeAwareMarkdownCodeBlock, {
      props: {
        node: {
          type: 'code_block',
          language: 'javascript',
          code: 'const a = 1;\n',
          raw: '',
          diff: true,
        },
        codeBlockOptions: { fontSize: 16 },
      },
    });
    await flushPromises();

    const codeBlock = wrapper.findComponent({ name: 'CodeBlockNode' });
    expect(codeBlock.props('codeBlockOptions')).toEqual({
      fontSize: 16,
      overflow: 'scroll',
      diffStyle: 'unified',
      disableLineNumbers: false,
    });

    const writer = codeBlock.props('clipboardWriter') as (
      text: string,
    ) => Promise<void>;
    await expect(writer('const a = 1;')).rejects.toThrow(
      'Failed to copy code to the clipboard',
    );
    expect(copyToClipboardMock).toHaveBeenCalledWith('const a = 1;');
    copyToClipboardMock.mockResolvedValue(true);
    await expect(writer('const a = 1;')).resolves.toBeUndefined();
  });

  it('disables line numbers for non-diff code blocks by default', async () => {
    const wrapper = mountWithVuetify(ThemeAwareMarkdownCodeBlock, {
      props: {
        node: {
          type: 'code_block',
          language: 'javascript',
          code: 'const a = 1;\n',
          raw: '',
        },
      },
    });
    await flushPromises();

    const codeBlock = wrapper.findComponent({ name: 'CodeBlockNode' });
    expect(codeBlock.props('codeBlockOptions')).toMatchObject({
      disableLineNumbers: true,
    });
  });
});
