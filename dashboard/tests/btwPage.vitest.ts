import { flushPromises } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AstrBotCoreConfigWrapper from '@/components/config/AstrBotCoreConfigWrapper.vue';
import ConfigRevisionConflict from '@/components/config/ConfigRevisionConflict.vue';
import BtwPage from '@/views/BtwPage.vue';
import { mountWithVuetify } from './utils/mountWithVuetify';

const testState = vi.hoisted(() => ({
  listMock: vi.fn(),
  getProfileMock: vi.fn(),
  updateProfileMock: vi.fn(),
  stepUpMock: vi.fn(),
}));

vi.mock('@/utils/monacoLoader', () => ({}));

vi.mock('@guolao/vue-monaco-editor', () => ({
  VueMonacoEditor: {
    name: 'VueMonacoEditor',
    template: '<div class="monaco-editor-stub"></div>',
  },
}));

vi.mock('@/api/v1', () => ({
  configProfileApi: {
    list: testState.listMock,
    get: testState.getProfileMock,
    update: testState.updateProfileMock,
  },
}));

/**
 * The save/discard/stay prompt, under test control.
 *
 * It is stubbed rather than driven through the DOM because the real one renders
 * inside a teleported dialog, and what matters here is which way the page goes
 * for each answer.
 */
const dialogControl = vi.hoisted(() => ({
  answer: false as boolean | 'close',
  asked: false,
}));

vi.mock('@/components/config/UnsavedChangesConfirmDialog.vue', () => ({
  default: {
    name: 'UnsavedChangesConfirmDialog',
    setup(_props: unknown, { expose }: { expose: (api: object) => void }) {
      expose({
        open: () => {
          dialogControl.asked = true;
          return Promise.resolve(dialogControl.answer);
        },
      });
      return () => null;
    },
  },
}));

vi.mock('@/api/v1/authorization', () => ({
  STEP_UP_TTL_SECONDS: 300,
  authorizationApi: {
    stepUp: testState.stepUpMock,
    webChatStepUp: vi.fn(),
  },
}));

/** The metadata shape the config endpoints return for the BTW section. */
const METADATA = {
  ai_group: {
    metadata: {
      btw: {
        description: 'BTW 双循环',
        type: 'object',
        items: {
          'btw.enabled': {
            description: 'Enable BTW',
            type: 'bool',
            hint: 'Experimental.',
          },
        },
      },
    },
  },
};

const CONFIG = { btw: { enabled: false } };

function profileResponse(timezone: string, revision: string) {
  return {
    data: {
      status: 'ok',
      data: {
        config: { btw: { enabled: false }, timezone },
        revision,
        metadata: METADATA,
      },
    },
  };
}

function mountPage() {
  return mountWithVuetify(BtwPage);
}

describe('BtwPage', () => {
  beforeEach(() => {
    dialogControl.answer = false;
    dialogControl.asked = false;
    CONFIG.btw.enabled = false;
    testState.listMock.mockReset();
    testState.getProfileMock.mockReset();
    testState.updateProfileMock.mockReset();
    testState.listMock.mockResolvedValue({
      data: { status: 'ok', data: { info_list: [] } },
    });
    testState.getProfileMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { config: CONFIG, metadata: METADATA, revision: 'r1' },
      },
    });
    testState.updateProfileMock.mockResolvedValue({
      data: { status: 'ok', data: { revision: 'r2' }, message: 'saved' },
    });
  });

  it('loads through the profile endpoint and renders the BTW settings', async () => {
    // Not the system-config endpoint: that one serves the system metadata
    // tree alone, so the AI section holding `btw` would be missing and the
    // page would report nothing to edit.
    const wrapper = mountPage();
    await flushPromises();

    expect(testState.getProfileMock).toHaveBeenCalledWith('default');
    expect(wrapper.text()).toContain('BTW');
    // The group renders through the shared config renderer, so the settings
    // themselves are the ones the config file page used to show.
    expect(wrapper.find('.config-item-renderer, .v-input').exists()).toBe(true);
    wrapper.unmount();
  });

  it('groups the BTW settings into config-page categories', async () => {
    testState.getProfileMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          revision: 'r1',
          config: { btw: { enabled: false, work_loop: { enabled: false } } },
          metadata: {
            ai_group: {
              metadata: {
                btw: {
                  description: 'BTW',
                  type: 'object',
                  items: {
                    'btw.enabled': { description: 'Enable', type: 'bool' },
                    'btw.work_loop.enabled': {
                      description: 'Work loop',
                      type: 'bool',
                    },
                  },
                },
              },
            },
          },
        },
      },
    });

    const wrapper = mountPage();
    await flushPromises();

    const navLabels = wrapper
      .findAll('.config-workspace__nav-item')
      .map((item) => item.text());
    expect(navLabels).toContain('General');
    expect(navLabels).toContain('Work loop');
    wrapper.unmount();
  });

  it('reports a load failure instead of rendering an empty form', async () => {
    testState.getProfileMock.mockRejectedValue(new Error('nope'));

    const wrapper = mountPage();
    await flushPromises();

    expect(wrapper.text()).toContain('Could not load the BTW settings');
    wrapper.unmount();
  });

  it('saves the edited value back to the system profile', async () => {
    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);

    await wrapper.find('.btw-page__save').trigger('click');
    await flushPromises();

    expect(testState.updateProfileMock).toHaveBeenCalledWith(
      'default',
      CONFIG,
      expect.objectContaining({ headers: { 'X-Config-Revision': 'r1' } }),
    );
    wrapper.unmount();
  });

  it('disables save while a save is in flight', async () => {
    let releaseSave: ((value: unknown) => void) | undefined;
    testState.updateProfileMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          releaseSave = resolve;
        }),
    );

    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);

    const saveButton = wrapper.findComponent('.btw-page__save');
    await saveButton.trigger('click');
    await flushPromises();

    expect(saveButton.props('disabled')).toBe(true);
    expect(testState.updateProfileMock).toHaveBeenCalledTimes(1);

    releaseSave?.({
      data: { status: 'ok', data: { revision: 'r2' }, message: 'saved' },
    });
    await flushPromises();
    wrapper.unmount();
  });

  it('keeps edits made during a save marked as unsaved', async () => {
    let releaseSave: ((value: unknown) => void) | undefined;
    testState.updateProfileMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          releaseSave = resolve;
        }),
    );

    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);

    await wrapper.find('.btw-page__save').trigger('click');
    await flushPromises();

    wrapper
      .findComponent({ name: 'VSwitch' })
      .vm.$emit('update:modelValue', false);
    await flushPromises();

    // The submitted payload must be the snapshot taken at click time, not the
    // live config object mutated afterwards.
    expect(testState.updateProfileMock.mock.calls[0][1]).toMatchObject({
      btw: { enabled: true },
    });

    releaseSave?.({
      data: { status: 'ok', data: { revision: 'r2' }, message: 'saved' },
    });
    await flushPromises();

    expect(wrapper.find('.unsaved-banner').exists()).toBe(true);
    wrapper.unmount();
  });

  it('keeps the newly loaded profile clean when a save finishes after a switch', async () => {
    testState.listMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { info_list: [{ id: 'work', name: 'Work' }] },
      },
    });
    testState.getProfileMock.mockImplementation((scope: string) =>
      Promise.resolve({
        data: {
          status: 'ok',
          data: {
            revision: 'r1',
            config:
              scope === 'work'
                ? { btw: { enabled: false, work_loop: { enabled: false } } }
                : { btw: { enabled: false } },
            metadata: METADATA,
          },
        },
      }),
    );
    let releaseSave: ((value: unknown) => void) | undefined;
    testState.updateProfileMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          releaseSave = resolve;
        }),
    );
    dialogControl.answer = false;

    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);
    await wrapper.find('.btw-page__save').trigger('click');
    await flushPromises();

    // A save is in flight for "default"; discard and move to "work".
    await switchScope(wrapper, 'work');
    expect(scopeValue(wrapper)).toBe('work');

    releaseSave?.({
      data: { status: 'ok', data: { revision: 'r2' }, message: 'saved' },
    });
    await flushPromises();

    // The finished save must not mark the loaded profile as dirty.
    expect(wrapper.find('.unsaved-banner').exists()).toBe(false);
    wrapper.unmount();
  });

  it('save-and-switch waits for the save already in flight', async () => {
    testState.listMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { info_list: [{ id: 'work', name: 'Work' }] },
      },
    });
    testState.getProfileMock.mockImplementation((scope: string) =>
      Promise.resolve({
        data: {
          status: 'ok',
          data: {
            revision: 'r1',
            config: { btw: { enabled: scope === 'work' } },
            metadata: METADATA,
          },
        },
      }),
    );
    let releaseSave: ((value: unknown) => void) | undefined;
    testState.updateProfileMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          releaseSave = resolve;
        }),
    );
    dialogControl.answer = true;

    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);
    await wrapper.find('.btw-page__save').trigger('click');
    await flushPromises();

    await switchScope(wrapper, 'work');
    expect(testState.updateProfileMock).toHaveBeenCalledTimes(1);
    expect(scopeValue(wrapper)).toBe('default');

    releaseSave?.({
      data: { status: 'ok', data: { revision: 'r2' }, message: 'saved' },
    });
    await flushPromises();

    expect(scopeValue(wrapper)).toBe('work');
    expect(testState.getProfileMock).toHaveBeenLastCalledWith('work');
    expect(testState.updateProfileMock).toHaveBeenCalledTimes(1);
    expect(wrapper.find('.unsaved-banner').exists()).toBe(false);
    wrapper.unmount();
  });

  it.each(['success', 'failure'])(
    'ignores a late %s after selecting another profile',
    async (outcome) => {
      const pending =
        Promise.withResolvers<ReturnType<typeof profileResponse>>();
      testState.listMock.mockResolvedValue({
        data: {
          status: 'ok',
          data: { info_list: ['B', 'C'].map((id) => ({ id })) },
        },
      });
      testState.getProfileMock
        .mockResolvedValueOnce(profileResponse('UTC', 'default-1'))
        .mockReturnValueOnce(pending.promise)
        .mockResolvedValueOnce(profileResponse('Asia/Tokyo', 'C-1'));
      const wrapper = mountPage();
      await flushPromises();

      await switchScope(wrapper, 'B');
      expect(scopeValue(wrapper)).toBe('B');
      expect(wrapper.findComponent({ name: 'VSwitch' }).exists()).toBe(false);
      expect(wrapper.getComponent('.btw-page__save').props('disabled')).toBe(
        true,
      );

      await switchScope(wrapper, 'C');
      await markDirty(wrapper);
      if (outcome === 'success')
        pending.resolve(profileResponse('Asia/Shanghai', 'B-1'));
      else pending.reject(new Error('offline'));
      await flushPromises();

      expect(scopeValue(wrapper)).toBe('C');
      expect(wrapper.find('.unsaved-banner').exists()).toBe(true);
      await wrapper.get('.btw-page__save').trigger('click');
      await flushPromises();
      expect(testState.updateProfileMock).toHaveBeenCalledTimes(1);
      expect(testState.updateProfileMock).toHaveBeenCalledWith(
        'C',
        { btw: { enabled: true }, timezone: 'Asia/Tokyo' },
        expect.objectContaining({ headers: { 'X-Config-Revision': 'C-1' } }),
      );
      wrapper.unmount();
    },
  );

  it('keeps edits made during save-and-switch and uses the next revision', async () => {
    const pending = Promise.withResolvers<unknown>();
    testState.updateProfileMock.mockReturnValueOnce(pending.promise);
    dialogControl.answer = true;
    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);
    await switchScope(wrapper, 'work');
    wrapper
      .getComponent({ name: 'VSwitch' })
      .vm.$emit('update:modelValue', false);
    await flushPromises();
    pending.resolve({ data: { status: 'ok', data: { revision: 'r2' } } });
    await flushPromises();

    expect(scopeValue(wrapper)).toBe('default');
    expect(wrapper.find('.unsaved-banner').exists()).toBe(true);
    expect(testState.getProfileMock).toHaveBeenCalledTimes(1);
    await switchScope(wrapper, 'work');
    expect(testState.updateProfileMock).toHaveBeenLastCalledWith(
      'default',
      { btw: { enabled: false } },
      expect.objectContaining({ headers: { 'X-Config-Revision': 'r2' } }),
    );
    expect(scopeValue(wrapper)).toBe('work');
    expect(testState.getProfileMock).toHaveBeenCalledTimes(2);
    wrapper.unmount();
  });

  it('keeps the draft in the current profile on a revision conflict', async () => {
    testState.updateProfileMock.mockResolvedValue({
      status: 409,
      data: { status: 'error', data: { revision_conflict: true } },
    });
    dialogControl.answer = true;
    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);
    await switchScope(wrapper, 'work');
    expect(scopeValue(wrapper)).toBe('default');
    expect(wrapper.getComponent({ name: 'VSwitch' }).props('modelValue')).toBe(
      true,
    );
    expect(wrapper.find('.unsaved-banner').exists()).toBe(true);
    expect(wrapper.text()).toContain('This profile changed elsewhere');
    expect(wrapper.getComponent('.btw-page__save').props('disabled')).toBe(
      true,
    );
    expect(testState.getProfileMock).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('remounts the editor when the loaded profile changes or reloads', async () => {
    testState.listMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { info_list: [{ id: 'work', name: 'Work' }] },
      },
    });
    testState.getProfileMock
      .mockResolvedValueOnce({
        data: {
          status: 'ok',
          data: {
            config: { btw: { enabled: false } },
            revision: 'r1',
            metadata: METADATA,
          },
        },
      })
      .mockResolvedValueOnce({
        data: {
          status: 'ok',
          data: {
            config: { btw: { enabled: true } },
            revision: 'r2',
            metadata: METADATA,
          },
        },
      })
      .mockResolvedValueOnce({
        data: {
          status: 'ok',
          data: {
            config: { btw: { enabled: false }, timezone: 'UTC' },
            revision: 'r3',
            metadata: METADATA,
          },
        },
      });
    const wrapper = mountPage();
    await flushPromises();
    const firstEditor = wrapper.findComponent(AstrBotCoreConfigWrapper).vm.$;

    await switchScope(wrapper, 'work');
    const switchedEditor = wrapper.findComponent(AstrBotCoreConfigWrapper).vm.$;
    expect(switchedEditor).not.toBe(firstEditor);
    expect(wrapper.findComponent({ name: 'VSwitch' }).props('modelValue')).toBe(
      true,
    );

    testState.updateProfileMock.mockResolvedValueOnce({
      status: 409,
      data: { status: 'error', data: { revision_conflict: true } },
    });
    wrapper
      .findComponent({ name: 'VSwitch' })
      .vm.$emit('update:modelValue', false);
    await flushPromises();
    await wrapper.get('.btw-page__save').trigger('click');
    await flushPromises();
    const conflictEditor = wrapper.findComponent(AstrBotCoreConfigWrapper).vm.$;
    expect(wrapper.findComponent(ConfigRevisionConflict).exists()).toBe(true);

    wrapper.findComponent(ConfigRevisionConflict).vm.$emit('reload');
    await flushPromises();
    expect(wrapper.findComponent(AstrBotCoreConfigWrapper).vm.$).not.toBe(
      conflictEditor,
    );
    expect(wrapper.text()).not.toContain('This profile changed elsewhere');
    expect(wrapper.find('.unsaved-banner').exists()).toBe(false);
    wrapper.unmount();
  });

  it('does not allow an unversioned profile to be edited', async () => {
    testState.getProfileMock.mockResolvedValue(profileResponse('UTC', ''));
    const wrapper = mountPage();
    await flushPromises();
    expect(wrapper.text()).toContain('Could not load the BTW settings');
    expect(wrapper.getComponent('.btw-page__save').props('disabled')).toBe(
      true,
    );
    expect(wrapper.findComponent({ name: 'VSwitch' }).exists()).toBe(false);
    wrapper.unmount();
  });

  it('allows saving unrelated edits when stored BTW values predate the bounds', async () => {
    const config = {
      btw: {
        enabled: false,
        classifier: { confidence_threshold: 1.5 },
        work_loop: { max_concurrent: 1.5 },
        work_session: { max_age_seconds: 0 },
      },
    };
    testState.getProfileMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { config, revision: 'r1', metadata: METADATA },
      },
    });
    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);
    expect(wrapper.findAll('.btw-page__validation')).toHaveLength(0);
    expect(wrapper.getComponent('.btw-page__save').props('disabled')).toBe(
      false,
    );
    await wrapper.get('.btw-page__save').trigger('click');
    await flushPromises();
    expect(testState.updateProfileMock).toHaveBeenCalledWith(
      'default',
      {
        btw: {
          enabled: true,
          classifier: { confidence_threshold: 1.5 },
          work_loop: { max_concurrent: 1.5 },
          work_session: { max_age_seconds: 0 },
        },
      },
      expect.objectContaining({ headers: { 'X-Config-Revision': 'r1' } }),
    );
    wrapper.unmount();
  });

  it('allows correcting a hidden invalid BTW value', async () => {
    const config = {
      btw: {
        enabled: false,
        classifier: { confidence_threshold: 1.5 },
        work_loop: { max_concurrent: 1.5 },
        work_session: { max_age_seconds: 0 },
      },
    };
    testState.getProfileMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { config, revision: 'r1', metadata: METADATA },
      },
    });
    const wrapper = mountPage();
    await flushPromises();
    const data = btwConfigData(wrapper);
    data.btw.classifier.confidence_threshold = 0.5;
    await flushPromises();
    expect(wrapper.findAll('.btw-page__validation')).toHaveLength(0);
    expect(wrapper.getComponent('.btw-page__save').props('disabled')).toBe(
      false,
    );
    await wrapper.get('.btw-page__save').trigger('click');
    await flushPromises();
    expect(testState.updateProfileMock).toHaveBeenCalledWith(
      'default',
      expect.objectContaining({
        btw: expect.objectContaining({
          classifier: { confidence_threshold: 0.5 },
        }),
      }),
      expect.anything(),
    );
    wrapper.unmount();
  });

  it('blocks edited invalid BTW numbers on save and save-and-switch', async () => {
    const config = {
      btw: {
        enabled: false,
        classifier: { confidence_threshold: 0.5 },
        work_loop: { max_concurrent: 1 },
        work_session: { max_age_seconds: 1 },
      },
    };
    testState.getProfileMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { config, revision: 'r1', metadata: METADATA },
      },
    });
    const wrapper = mountPage();
    await flushPromises();
    const data = btwConfigData(wrapper);
    data.btw.classifier.confidence_threshold = 1.5;
    data.btw.work_loop.max_concurrent = 1.5;
    data.btw.work_session.max_age_seconds = 0;
    await flushPromises();
    expect(wrapper.findAll('.btw-page__validation')).toHaveLength(3);
    expect(wrapper.getComponent('.btw-page__save').props('disabled')).toBe(
      true,
    );
    dialogControl.answer = true;
    await switchScope(wrapper, 'work');
    expect(scopeValue(wrapper)).toBe('default');
    expect(testState.updateProfileMock).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it.each([
    [0, 1, 2147483647, true],
    [1, 2147483647, 1, true],
    [-0.1, 1, 1, false],
    [0.5, 0, 1, false],
    [0.5, 1, 1.1, false],
    [0.5, 1, 2147483648, false],
    [0.5, 2147483648, 1, false],
  ])(
    'checks numeric bounds (%s, %s, %s)',
    async (threshold, concurrent, retention, valid) => {
      const config = {
        btw: {
          enabled: false,
          classifier: { confidence_threshold: 0.5 },
          work_loop: { max_concurrent: 1 },
          work_session: { max_age_seconds: 1 },
        },
      };
      testState.getProfileMock.mockResolvedValue({
        data: {
          status: 'ok',
          data: { config, revision: 'r1', metadata: METADATA },
        },
      });
      const wrapper = mountPage();
      await flushPromises();
      const data = btwConfigData(wrapper);
      data.btw.classifier.confidence_threshold = threshold;
      data.btw.work_loop.max_concurrent = concurrent;
      data.btw.work_session.max_age_seconds = retention;
      await flushPromises();
      await markDirty(wrapper);
      expect(wrapper.getComponent('.btw-page__save').props('disabled')).toBe(
        !valid,
      );
      wrapper.unmount();
    },
  );

  it('offers the named profiles alongside the default one', async () => {
    testState.listMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: {
          info_list: [
            { id: 'default', name: 'Default' },
            { id: 'work', name: 'Work profile' },
          ],
        },
      },
    });

    const wrapper = mountPage();
    await flushPromises();

    const select = wrapper.findComponent('.btw-page__scope-select');
    expect(select.exists()).toBe(true);
    const values = (select.props('items') as { value: string }[]).map(
      (item) => item.value,
    );
    expect(values).toEqual(['default', 'work']);
    wrapper.unmount();
  });

  it('switches profiles without asking when there is nothing unsaved', async () => {
    testState.listMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { info_list: [{ id: 'work', name: 'Work' }] },
      },
    });

    const wrapper = mountPage();
    await flushPromises();
    await switchScope(wrapper, 'work');

    expect(dialogControl.asked).toBe(false);
    expect(testState.getProfileMock).toHaveBeenLastCalledWith('work');
    wrapper.unmount();
  });

  it('stays on the profile being edited when the prompt is closed', async () => {
    testState.listMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { info_list: [{ id: 'work', name: 'Work' }] },
      },
    });
    dialogControl.answer = 'close';

    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);
    await switchScope(wrapper, 'work');

    expect(dialogControl.asked).toBe(true);
    // The select is bound one way, so closing the prompt leaves it where it
    // was rather than needing the page to undo the move v-model would have made.
    expect(scopeValue(wrapper)).toBe('default');
    expect(testState.updateProfileMock).not.toHaveBeenCalled();
    expect(testState.getProfileMock).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('switches and discards when the prompt is cancelled', async () => {
    // The dialog spells this out: its cancel button is "discard and switch".
    // The safer outcome, staying, is closing the prompt.
    testState.listMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { info_list: [{ id: 'work', name: 'Work' }] },
      },
    });
    dialogControl.answer = false;

    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);
    await switchScope(wrapper, 'work');

    expect(testState.updateProfileMock).not.toHaveBeenCalled();
    expect(testState.getProfileMock).toHaveBeenLastCalledWith('work');
    wrapper.unmount();
  });

  it('saves the profile it is leaving before switching away from it', async () => {
    testState.listMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { info_list: [{ id: 'work', name: 'Work' }] },
      },
    });
    dialogControl.answer = true;

    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);
    await switchScope(wrapper, 'work');

    expect(testState.updateProfileMock).toHaveBeenCalledWith(
      'default',
      CONFIG,
      expect.objectContaining({ headers: { 'X-Config-Revision': 'r1' } }),
    );
    expect(testState.getProfileMock).toHaveBeenLastCalledWith('work');
    wrapper.unmount();
  });

  it('stays put when the profile it is leaving cannot be saved', async () => {
    testState.listMock.mockResolvedValue({
      data: {
        status: 'ok',
        data: { info_list: [{ id: 'work', name: 'Work' }] },
      },
    });
    testState.updateProfileMock.mockResolvedValue({
      data: { status: 'error', message: 'no' },
    });
    dialogControl.answer = true;

    const wrapper = mountPage();
    await flushPromises();
    await markDirty(wrapper);
    await switchScope(wrapper, 'work');

    expect(scopeValue(wrapper)).toBe('default');
    expect(testState.getProfileMock).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });
});

/** Read the reactive config object the page passes to the shared editor. */
function btwConfigData(wrapper: ReturnType<typeof mountPage>) {
  return wrapper
    .findComponent(AstrBotCoreConfigWrapper)
    .props('configData') as {
    btw: {
      enabled: boolean;
      classifier: { confidence_threshold: number };
      work_loop: { max_concurrent: number };
      work_session: { max_age_seconds: number };
    };
  };
}

/** Move the profile select the way Vuetify would, without the DOM behind it. */
async function switchScope(
  wrapper: ReturnType<typeof mountPage>,
  value: string,
) {
  await wrapper
    .findComponent('.btw-page__scope-select')
    .vm.$emit('update:modelValue', value);
  await flushPromises();
}

/**
 * Edit a setting through the rendered control.
 *
 * The page now tracks dirty state reactively, so a test edit has to go
 * through the reactive config object the way a real change does; writing to
 * the raw fixture would leave the computed snapshot unaware.
 */
async function markDirty(wrapper: ReturnType<typeof mountPage>) {
  wrapper
    .findComponent({ name: 'VSwitch' })
    .vm.$emit('update:modelValue', true);
  await flushPromises();
}

function scopeValue(wrapper: ReturnType<typeof mountPage>) {
  return wrapper.findComponent('.btw-page__scope-select').props('modelValue');
}
