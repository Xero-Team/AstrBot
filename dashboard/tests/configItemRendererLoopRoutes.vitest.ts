import { describe, expect, it, vi } from 'vitest';
import ConfigItemRenderer from '@/components/shared/ConfigItemRenderer.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

vi.mock('@/utils/monacoLoader', () => ({}));

vi.mock('@guolao/vue-monaco-editor', () => ({
  VueMonacoEditor: {
    name: 'VueMonacoEditor',
    template: '<div class="monaco-editor-stub"></div>',
  },
}));

function mountRenderer(special: string) {
  return mountWithVuetify(ConfigItemRenderer, {
    props: {
      modelValue: [],
      itemMeta: { type: 'list', _special: special },
    },
    global: {
      stubs: {
        ProviderSelector: {
          props: ['providerType', 'modelValue'],
          emits: ['update:modelValue'],
          template:
            '<button class="provider-stub" @click="$emit(\'update:modelValue\', \'jev\')">{{ providerType }}</button>',
        },
        PluginLoopSelector: {
          template: '<div class="plugin-loop-stub"></div>',
        },
        CapabilityLoopSelector: {
          props: ['kind'],
          template: '<div class="capability-loop-stub">{{ kind }}</div>',
        },
        CodingAgentsEditor: {
          template: '<div class="coding-agents-stub"></div>',
        },
        ListConfigItem: {
          template: '<div class="list-config-stub"></div>',
        },
      },
    },
  });
}

describe('ConfigItemRenderer loop-route specials', () => {
  it('selects classifier providers and forwards the configured ID', async () => {
    const wrapper = mountRenderer('select_provider_classifier');
    expect(wrapper.find('.provider-stub').text()).toBe('classifier');
    await wrapper.find('.provider-stub').trigger('click');
    expect(wrapper.emitted('update:modelValue')).toEqual([['jev']]);
    wrapper.unmount();
  });

  it('maps single provider specials to their provider type', () => {
    const cases: Array<[string, string]> = [
      ['select_provider', 'chat_completion'],
      ['select_provider_stt', 'speech_to_text'],
      ['select_provider_tts', 'text_to_speech'],
      ['select_provider_embedding', 'embedding'],
      ['select_provider_rerank', 'rerank'],
    ];
    for (const [special, expected] of cases) {
      const wrapper = mountRenderer(special);
      expect(wrapper.find('.provider-stub').text()).toBe(expected);
      wrapper.unmount();
    }
  });
  it('falls back to the generic editor for unknown or prototype-named specials', () => {
    for (const special of [
      'select_provider_unknown',
      'constructor',
      'toString',
      '__proto__',
    ]) {
      const wrapper = mountRenderer(special);
      expect(wrapper.find('.provider-stub').exists()).toBe(false);
      expect(wrapper.find('.list-config-stub').exists()).toBe(true);
      wrapper.unmount();
    }
  });

  it('renders PluginLoopSelector for plugin loop assignments', () => {
    const wrapper = mountRenderer('select_plugin_loop_routes');
    expect(wrapper.find('.plugin-loop-stub').exists()).toBe(true);
    expect(wrapper.find('.list-config-stub').exists()).toBe(false);
    wrapper.unmount();
  });

  it('renders CapabilityLoopSelector for MCP and Skill loop assignments', () => {
    const mcp = mountRenderer('select_mcp_loop_routes');
    expect(mcp.find('.capability-loop-stub').text()).toBe('mcp');
    expect(mcp.find('.list-config-stub').exists()).toBe(false);
    mcp.unmount();

    const skill = mountRenderer('select_skill_loop_routes');
    expect(skill.find('.capability-loop-stub').text()).toBe('skill');
    expect(skill.find('.list-config-stub').exists()).toBe(false);
    skill.unmount();
  });

  it('renders CodingAgentsEditor for a coding-agent profile', () => {
    // The regression guard: a `_special` with no branch falls through to the
    // string-list editor, which cannot hold the objects this value is made of.
    const wrapper = mountRenderer('select_coding_agents');
    expect(wrapper.find('.coding-agents-stub').exists()).toBe(true);
    expect(wrapper.find('.list-config-stub').exists()).toBe(false);
    wrapper.unmount();
  });
});
