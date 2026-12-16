import { mount } from '@vue/test-utils';
import { defineComponent, h } from 'vue';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useRecording } from '@/composables/useRecording';

interface RecorderDouble {
  mimeType: string;
  state: string;
  ondataavailable: ((event: { data: Blob }) => void) | null;
  onstop: (() => void) | null;
  onerror: (() => void) | null;
  start: () => void;
  stop: () => void;
  triggerError: () => void;
}

function setupRecorder(options?: {
  supportedType?: string;
  permission?: Promise<MediaStream>;
}) {
  const stats = {
    tracksStopped: 0,
    contextsClosed: 0,
    instances: [] as RecorderDouble[],
  };
  const callbacks = new Map<number, FrameRequestCallback>();
  let grant = (_stream: MediaStream) => {};
  const permission =
    options?.permission ??
    new Promise<MediaStream>((resolve) => {
      grant = resolve;
    });
  const stream = {
    getTracks: () => [
      {
        stop: () => {
          stats.tracksStopped += 1;
        },
      },
    ],
  } as unknown as MediaStream;

  class Recorder implements RecorderDouble {
    static isTypeSupported = (type: string) =>
      type === (options?.supportedType ?? 'audio/mp4');
    mimeType: string;
    state = 'inactive';
    ondataavailable: ((event: { data: Blob }) => void) | null = null;
    onstop: (() => void) | null = null;
    onerror: (() => void) | null = null;

    constructor(_stream: MediaStream, config?: MediaRecorderOptions) {
      this.mimeType = config?.mimeType ?? '';
      stats.instances.push(this);
    }

    start() {
      this.state = 'recording';
    }

    stop() {
      this.state = 'inactive';
      queueMicrotask(() => {
        this.ondataavailable?.({
          data: new Blob(['recorded audio'], { type: this.mimeType }),
        });
        this.onstop?.();
      });
    }

    triggerError() {
      this.onerror?.();
    }
  }

  class AudioContextDouble {
    createAnalyser() {
      return {
        fftSize: 256,
        getByteTimeDomainData: (array: Uint8Array) => array.fill(150),
      };
    }
    createMediaStreamSource() {
      return { connect() {} };
    }
    async resume() {}
    async close() {
      stats.contextsClosed += 1;
    }
  }

  vi.stubGlobal('MediaRecorder', Recorder);
  vi.stubGlobal('AudioContext', AudioContextDouble);
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    const id = callbacks.size + 1;
    callbacks.set(id, callback);
    return id;
  });
  vi.stubGlobal('cancelAnimationFrame', (id: number) => {
    callbacks.delete(id);
  });
  vi.stubGlobal('crypto', { randomUUID: () => 'recording-id' });
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: {
      getUserMedia: vi.fn(() => permission),
    },
  });

  let recording!: ReturnType<typeof useRecording>;
  const wrapper = mount(
    defineComponent({
      setup() {
        recording = useRecording();
        return () => h('div');
      },
    }),
  );

  return {
    recording: () => recording,
    wrapper,
    grant: () => grant(stream),
    stats,
    callbacks,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('useRecording lifecycle', () => {
  it('permission granted after cancellation immediately releases the microphone', async () => {
    const h = setupRecorder();
    const started = h.recording().startRecording();
    expect(h.recording().isStarting.value).toBe(true);
    h.recording().cancelRecording();
    h.grant();
    expect(await started).toBe(false);
    expect(h.stats.tracksStopped).toBe(1);
    expect(h.stats.instances).toHaveLength(0);
    expect(h.recording().isRecording.value).toBe(false);
  });

  it('finishing capture returns correctly typed audio and releases resources', async () => {
    const h = setupRecorder();
    const started = h.recording().startRecording();
    h.grant();
    expect(await started).toBe(true);
    const [frameId, frame] = [...h.callbacks.entries()][0]!;
    h.callbacks.delete(frameId);
    frame(200);
    expect(h.recording().levels.value).toHaveLength(256);
    expect(h.recording().levels.value.at(-1)).toBeGreaterThan(0);
    const file = await h.recording().stopRecording();
    expect(file.name).toBe('recording-id.m4a');
    expect(file.type).toBe('audio/mp4');
    expect(file.size).toBeGreaterThan(0);
    expect(h.stats.tracksStopped).toBe(1);
    expect(h.stats.contextsClosed).toBe(1);
    expect(h.callbacks.size).toBe(0);
    expect(h.recording().isRecording.value).toBe(false);
  });

  it('unmounting during capture stops audio, analysis, and callbacks', async () => {
    const h = setupRecorder();
    const started = h.recording().startRecording();
    h.grant();
    await started;
    h.wrapper.unmount();
    expect(h.stats.instances[0]?.state).toBe('inactive');
    expect(h.stats.tracksStopped).toBe(1);
    expect(h.stats.contextsClosed).toBe(1);
    expect(h.callbacks.size).toBe(0);
    expect(h.recording().isRecording.value).toBe(false);
  });

  it('records an error and releases audio when the recorder fails', async () => {
    const h = setupRecorder();
    const started = h.recording().startRecording();
    h.grant();
    await started;
    h.stats.instances[0]?.triggerError();
    expect(h.recording().error.value?.message).toBe('Audio recording failed');
    expect(h.recording().isRecording.value).toBe(false);
    expect(h.stats.tracksStopped).toBe(1);
    expect(h.stats.contextsClosed).toBe(1);
  });

  it('releases the stream when microphone access is denied', async () => {
    const permission = Promise.reject(new Error('Permission denied'));
    const h = setupRecorder({ permission });
    await expect(h.recording().startRecording()).rejects.toThrow(
      /Permission denied/,
    );
    expect(h.recording().isStarting.value).toBe(false);
    expect(h.recording().isRecording.value).toBe(false);
  });

  it('rejects stopping when no capture is active', async () => {
    const h = setupRecorder();
    await expect(h.recording().stopRecording()).rejects.toThrow(
      /No active recording/,
    );
  });
});
