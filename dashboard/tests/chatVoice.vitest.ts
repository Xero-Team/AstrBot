import { mount } from '@vue/test-utils';
import { defineComponent, h, nextTick, ref } from 'vue';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useChatVoice } from '@/composables/useChatVoice';
import type { StagedFileInfo } from '@/composables/useMediaHandling';

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

const api = vi.hoisted(() => ({
  transcribeAudio: vi.fn(),
  upload: vi.fn(),
  listByProviderType: vi.fn(),
  toastError: vi.fn(),
  configureStt: vi.fn(),
}));

const recordingMock = vi.hoisted(() => ({
  latest: null as null | {
    isRecording: { value: boolean };
    isStarting: { value: boolean };
    levels: { value: number[] };
    error: { value: Error | null };
    startRecording: ReturnType<typeof vi.fn>;
    stopRecording: ReturnType<typeof vi.fn>;
    cancelRecording: ReturnType<typeof vi.fn>;
  },
}));

vi.mock('@/api/v1', () => ({
  chatApi: {
    transcribeAudio: api.transcribeAudio,
  },
  fileApi: {
    upload: api.upload,
  },
  providerApi: {
    listByProviderType: api.listByProviderType,
  },
}));

vi.mock('@/i18n/composables', () => ({
  useModuleI18n: () => ({ tm: (key: string) => key }),
}));

vi.mock('@/utils/toast', () => ({
  useToast: () => ({ error: api.toastError }),
}));

vi.mock('@/composables/useRecording', async () => {
  const { ref: createRef } = await vi.importActual<typeof import('vue')>('vue');
  return {
    RECORDING_SAMPLE_INTERVAL_MS: 150,
    useRecording: () => {
      const isRecording = createRef(false) as { value: boolean };
      const isStarting = createRef(false) as { value: boolean };
      const levels = createRef<number[]>([]) as { value: number[] };
      const error = createRef<Error | null>(null) as {
        value: Error | null;
      };
      const cancelRecording = vi.fn(() => {
        isRecording.value = false;
      });
      const recorder = {
        isRecording,
        isStarting,
        levels,
        error,
        startRecording: vi.fn(async () => {
          isRecording.value = true;
          return true;
        }),
        stopRecording: vi.fn(async () => {
          isRecording.value = false;
          return new File(['audio'], 'voice.webm', { type: 'audio/webm' });
        }),
        cancelRecording,
      };
      recordingMock.latest = recorder;
      return recorder;
    },
  };
});

function setupVoice(options?: {
  draft?: string;
  providers?: unknown[];
  providerError?: boolean;
}) {
  api.transcribeAudio.mockReset();
  api.upload.mockReset();
  api.listByProviderType.mockReset();
  api.toastError.mockReset();
  api.configureStt.mockReset();
  const providers = options?.providers ?? [
    { id: 'first' },
    { id: 'second' },
    { id: 'disabled', enable: false },
  ];
  if (options?.providerError) {
    api.listByProviderType.mockRejectedValue(new Error('network down'));
  } else {
    api.listByProviderType.mockResolvedValue({
      data: { status: 'ok', data: providers },
    });
  }
  const draft = ref(options?.draft ?? 'Existing draft');
  const stagedFiles = ref<StagedFileInfo[]>([]);
  const contextKey = ref('chat-a');
  const send = vi.fn(async () => {});
  let voice!: ReturnType<typeof useChatVoice>;
  const wrapper = mount(
    defineComponent({
      setup() {
        voice = useChatVoice({
          draft,
          stagedFiles,
          contextKey: () => contextKey.value,
          send,
          configureStt: api.configureStt,
        });
        return () => h('div');
      },
    }),
  );

  return {
    wrapper,
    voice: () => voice,
    draft,
    stagedFiles,
    contextKey,
    send,
    recorder: () => recordingMock.latest!,
    cleanup: () => {
      wrapper.unmount();
    },
  };
}

async function flush() {
  await Promise.resolve();
  await Promise.resolve();
  await nextTick();
}

const originalCreateObjectURL = URL.createObjectURL;

beforeEach(() => {
  Object.defineProperty(URL, 'createObjectURL', {
    configurable: true,
    writable: true,
    value: vi.fn(() => 'blob:preview'),
  });
});

afterEach(() => {
  if (originalCreateObjectURL) {
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: originalCreateObjectURL,
    });
  } else {
    Reflect.deleteProperty(URL, 'createObjectURL');
  }
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe('useChatVoice', () => {
  it('dictation uses selected STT, appends to the draft, and never sends audio', async () => {
    const h = setupVoice();
    try {
      await flush();
      expect(h.voice().sttProviders.value).toHaveLength(2);
      expect(h.voice().selectedSttProvider.value).toBe('first');

      await h.voice().start('transcribe');
      expect(h.voice().mode.value).toBe('transcribe');
      expect(h.voice().isRecording.value).toBe(true);

      h.voice().selectedSttProvider.value = 'second';
      await nextTick();
      expect(localStorage.getItem('chat.sttProvider')).toBe('second');

      const request = deferred<{
        data: { status: string; data?: { text?: string } };
      }>();
      api.transcribeAudio.mockReturnValue(request.promise);
      const finished = h.voice().finish();
      await flush();
      expect(api.transcribeAudio).toHaveBeenCalledTimes(1);
      expect(api.transcribeAudio.mock.calls[0]?.[1]).toBe('second');
      request.resolve({
        data: { status: 'ok', data: { text: 'recognized speech' } },
      });
      await finished;

      expect(h.draft.value).toBe('Existing draft recognized speech');
      expect(h.voice().mode.value).toBeNull();
      expect(api.upload).not.toHaveBeenCalled();
      expect(h.send).not.toHaveBeenCalled();
    } finally {
      h.cleanup();
    }
  });

  it('appends dictation without an extra space after trailing whitespace', async () => {
    const h = setupVoice({ draft: 'Existing draft ' });
    try {
      await flush();
      await h.voice().start('transcribe');
      api.transcribeAudio.mockResolvedValue({
        data: { status: 'ok', data: { text: 'next' } },
      });
      await h.voice().finish();
      expect(h.draft.value).toBe('Existing draft next');
    } finally {
      h.cleanup();
    }
  });

  it('audio mode uploads once and sends the recording without transcribing', async () => {
    const h = setupVoice();
    try {
      await flush();
      await h.voice().start('audio');
      const upload = deferred<{
        data: {
          status: string;
          data?: { attachment_id?: string; filename?: string };
        };
      }>();
      api.upload.mockReturnValue(upload.promise);
      const finished = h.voice().finish();
      await h.voice().finish();
      await flush();
      expect(api.upload).toHaveBeenCalledTimes(1);
      upload.resolve({
        data: {
          status: 'ok',
          data: { attachment_id: 'audio-id', filename: 'voice.webm' },
        },
      });
      await finished;

      expect(h.send).toHaveBeenCalledTimes(1);
      expect(h.stagedFiles.value).toHaveLength(1);
      expect(h.stagedFiles.value[0]?.type).toBe('record');
      expect(h.stagedFiles.value[0]?.attachment_id).toBe('audio-id');
      expect(api.transcribeAudio).not.toHaveBeenCalled();
      expect(h.draft.value).toBe('Existing draft');
      expect(h.voice().mode.value).toBeNull();
    } finally {
      h.cleanup();
    }
  });

  it.each(['transcribe', 'audio'] as const)(
    'cancelling or switching conversations discards a late %s result',
    async (mode) => {
      const h = setupVoice();
      try {
        await flush();
        await h.voice().start(mode);
        const request = deferred<{
          data: {
            status: string;
            data?: { text?: string; attachment_id?: string };
          };
        }>();
        if (mode === 'transcribe') {
          api.transcribeAudio.mockReturnValue(request.promise);
        } else {
          api.upload.mockReturnValue(request.promise);
        }
        const finished = h.voice().finish();
        await flush();

        if (mode === 'transcribe') h.voice().cancel();
        else {
          h.contextKey.value = 'chat-b';
          await nextTick();
        }
        const signal = (
          mode === 'transcribe' ? api.transcribeAudio : api.upload
        ).mock.calls[0]?.[mode === 'transcribe' ? 2 : 1] as AbortSignal;
        expect(signal.aborted).toBe(true);
        request.resolve({
          data: {
            status: 'ok',
            data: { text: 'late result', attachment_id: 'late-audio' },
          },
        });
        await finished;
        expect(h.draft.value).toBe('Existing draft');
        expect(h.send).not.toHaveBeenCalled();
        expect(h.stagedFiles.value).toHaveLength(0);
        expect(h.voice().mode.value).toBeNull();
      } finally {
        h.cleanup();
      }
    },
  );

  it('cancelling active capture discards the recording without an upload', async () => {
    const h = setupVoice();
    try {
      await flush();
      await h.voice().start('audio');
      h.voice().cancel();
      await h.voice().finish();
      expect(h.recorder().isRecording.value).toBe(false);
      expect(api.upload).not.toHaveBeenCalled();
      expect(h.send).not.toHaveBeenCalled();
    } finally {
      h.cleanup();
    }
  });

  it('prompts to configure STT when no transcription provider is available', async () => {
    const h = setupVoice({ providers: [] });
    try {
      await flush();
      await h.voice().start('transcribe');
      expect(api.toastError).toHaveBeenCalledWith('voice.noSttProvider', {
        timeout: 8000,
        action: {
          label: 'voice.configure',
          onClick: api.configureStt,
        },
      });
      const options = api.toastError.mock.calls[0]?.[1] as {
        action: { onClick: () => void };
      };
      options.action.onClick();
      expect(api.configureStt).toHaveBeenCalledTimes(1);
      expect(h.voice().mode.value).toBeNull();
      expect(h.recorder().startRecording).not.toHaveBeenCalled();
    } finally {
      h.cleanup();
    }
  });

  it('logs provider loading failures and treats them as no provider', async () => {
    const consoleError = vi
      .spyOn(console, 'error')
      .mockImplementation(() => {});
    const h = setupVoice({ providerError: true });
    try {
      await flush();
      expect(consoleError).toHaveBeenCalledWith(
        'Failed to load transcription providers:',
        expect.any(Error),
      );
      expect(h.voice().sttProviders.value).toEqual([]);
    } finally {
      h.cleanup();
    }
  });

  it('reports start failures and resets the recording state', async () => {
    const consoleError = vi
      .spyOn(console, 'error')
      .mockImplementation(() => {});
    const h = setupVoice();
    try {
      await flush();
      h.recorder().startRecording.mockRejectedValue(
        new Error('microphone denied'),
      );
      await h.voice().start('audio');
      expect(consoleError).toHaveBeenCalled();
      expect(api.toastError).toHaveBeenCalledWith('voice.error');
      expect(h.voice().mode.value).toBeNull();
    } finally {
      h.cleanup();
    }
  });

  it('reports transcription and upload failures', async () => {
    const consoleError = vi
      .spyOn(console, 'error')
      .mockImplementation(() => {});
    const transcribe = setupVoice();
    try {
      await flush();
      await transcribe.voice().start('transcribe');
      api.transcribeAudio.mockResolvedValue({
        data: { status: 'error', message: 'bad audio' },
      });
      await transcribe.voice().finish();
      expect(api.toastError).toHaveBeenCalledWith('voice.transcriptionFailed');
      expect(transcribe.voice().mode.value).toBeNull();
    } finally {
      transcribe.cleanup();
    }

    const upload = setupVoice();
    try {
      await flush();
      await upload.voice().start('audio');
      api.upload.mockResolvedValue({
        data: { status: 'ok', data: {} },
      });
      await upload.voice().finish();
      expect(api.toastError).toHaveBeenCalledWith('voice.error');
      expect(upload.send).not.toHaveBeenCalled();
      expect(upload.voice().mode.value).toBeNull();
    } finally {
      upload.cleanup();
    }
    expect(consoleError).toHaveBeenCalled();
  });

  it('cancels and reports recorder errors', async () => {
    const h = setupVoice();
    try {
      await flush();
      await h.voice().start('audio');
      h.recorder().error.value = new Error('recorder failed');
      await nextTick();
      expect(api.toastError).toHaveBeenCalledWith('voice.error');
      expect(h.voice().mode.value).toBeNull();
      expect(h.recorder().cancelRecording).toHaveBeenCalled();
    } finally {
      h.cleanup();
    }
  });

  it('cancels recording when unmounted', async () => {
    const h = setupVoice();
    await flush();
    await h.voice().start('audio');
    h.cleanup();
    expect(h.recorder().cancelRecording).toHaveBeenCalled();
  });
});
