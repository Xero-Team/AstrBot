import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import AstrBotConfig from '@/components/shared/AstrBotConfig.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

vi.mock('@/utils/monacoLoader', () => ({}));

vi.mock('@guolao/vue-monaco-editor', () => ({
  VueMonacoEditor: {
    name: 'VueMonacoEditor',
    template: '<div class="monaco-editor-stub"></div>',
  },
}));

vi.mock('axios', () => ({
  default: {
    defaults: {
      headers: {},
    },
    get: vi.fn(),
    create: vi.fn(() => ({
      defaults: {
        headers: {},
      },
      interceptors: {
        request: { use: vi.fn() },
        response: { use: vi.fn() },
      },
    })),
  },
}));

vi.mock('@/api/v1', () => ({
  providerApi: {
    embeddingDimension: vi.fn(async () => ({
      data: { status: 'ok', data: { embedding_dimensions: 1024 } },
    })),
  },
}));

const metadata = {
  plugin: {
    type: 'object',
    items: {
      advanced: {
        type: 'object',
        description: 'Advanced settings',
        hint: 'The defaults are usually fine.',
        collapsed: true,
        items: {
          concurrency: {
            type: 'int',
            description: 'Concurrency',
            default: 4,
          },
          nested: {
            type: 'object',
            description: 'Nested group',
            hint: 'Folds on its own.',
            items: {
              mode: {
                type: 'string',
                description: 'Mode',
                default: 'safe',
              },
            },
          },
        },
      },
      basics: {
        type: 'object',
        description: 'Basics',
        items: {
          timeout: {
            type: 'int',
            description: 'Timeout',
            default: 30,
          },
        },
      },
    },
  },
};

const iterable = {
  advanced: { concurrency: 4, nested: { mode: 'safe' } },
  basics: { timeout: 30 },
};

function mountFoldableConfig(namespace: string) {
  return mountWithVuetify(AstrBotConfig, {
    props: {
      metadata,
      iterable,
      metadataKey: 'plugin',
      pluginName: namespace,
      foldable: true,
    },
  });
}

function groupHead(
  wrapper: ReturnType<typeof mountFoldableConfig>,
  label: string,
) {
  const heads = wrapper.findAll('.config-section-head--foldable');
  const head = heads.find((item) => item.text().includes(label));
  if (!head) throw new Error(`group head not found: ${label}`);
  return head;
}

describe('collapsible plugin config groups', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('starts a collapsed group folded and keeps the others expanded', async () => {
    const wrapper = mountFoldableConfig('fold-default');
    await flushPromises();

    expect(
      groupHead(wrapper, 'Advanced settings').attributes('aria-expanded'),
    ).toBe('false');
    expect(groupHead(wrapper, 'Basics').attributes('aria-expanded')).toBe(
      'true',
    );

    wrapper.unmount();
  });

  it('toggles a group from its title and remembers the state per page instance', async () => {
    const wrapper = mountFoldableConfig('fold-toggle');
    await flushPromises();

    await groupHead(wrapper, 'Basics').trigger('click');
    expect(groupHead(wrapper, 'Basics').attributes('aria-expanded')).toBe(
      'false',
    );

    wrapper.unmount();

    const reopened = mountFoldableConfig('fold-toggle');
    await flushPromises();
    expect(groupHead(reopened, 'Basics').attributes('aria-expanded')).toBe(
      'false',
    );

    reopened.unmount();
  });

  it('toggles a nested group independently and remembers both states', async () => {
    const wrapper = mountFoldableConfig('fold-nested');
    await flushPromises();

    await groupHead(wrapper, 'Nested group').trigger('click');
    expect(groupHead(wrapper, 'Nested group').attributes('aria-expanded')).toBe(
      'false',
    );
    expect(
      groupHead(wrapper, 'Advanced settings').attributes('aria-expanded'),
    ).toBe('false');

    await groupHead(wrapper, 'Advanced settings').trigger('click');
    expect(
      groupHead(wrapper, 'Advanced settings').attributes('aria-expanded'),
    ).toBe('true');
    expect(groupHead(wrapper, 'Nested group').attributes('aria-expanded')).toBe(
      'false',
    );

    wrapper.unmount();

    const reopened = mountFoldableConfig('fold-nested');
    await flushPromises();
    expect(
      groupHead(reopened, 'Advanced settings').attributes('aria-expanded'),
    ).toBe('true');
    expect(
      groupHead(reopened, 'Nested group').attributes('aria-expanded'),
    ).toBe('false');

    reopened.unmount();
  });

  it('does not fold a root object when the caller has not opted in', async () => {
    const wrapper = mountWithVuetify(AstrBotConfig, {
      props: {
        metadata,
        iterable,
        metadataKey: 'plugin',
        pluginName: 'fold-disabled',
      },
    });
    await flushPromises();

    expect(wrapper.findAll('.config-section-head--foldable')).toHaveLength(0);

    wrapper.unmount();
  });

  it('hides the root section header without hiding the config body', async () => {
    const wrapper = mountWithVuetify(AstrBotConfig, {
      props: {
        metadata,
        iterable,
        metadataKey: 'plugin',
        pluginName: 'hidden-header',
        foldable: true,
        showSectionHeader: false,
      },
    });
    await flushPromises();

    expect(
      Array.from(wrapper.element.children).some((child) =>
        child.classList.contains('config-section'),
      ),
    ).toBe(false);
    expect(wrapper.text()).not.toContain('(plugin)');
    expect(wrapper.text()).toContain('Advanced settings');
    expect(wrapper.text()).toContain('Basics');

    wrapper.unmount();
  });

  it('never folds the root object even when foldable is enabled', async () => {
    const wrapper = mountWithVuetify(AstrBotConfig, {
      props: {
        metadata: {
          plugin: {
            type: 'object',
            description: 'Plugin root',
            items: {
              timeout: { type: 'int', description: 'Timeout', default: 30 },
            },
          },
        },
        iterable: { timeout: 30 },
        metadataKey: 'plugin',
        pluginName: 'fold-root',
        foldable: true,
      },
    });
    await flushPromises();

    expect(wrapper.findAll('.config-section-head--foldable')).toHaveLength(0);

    wrapper.unmount();
  });
});
