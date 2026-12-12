import { vi } from "vitest";

export class FakeMediaStreamTrack extends EventTarget {
  readonly kind = "audio";
  readyState: MediaStreamTrackState = "live";
  stop = vi.fn(() => {
    this.readyState = "ended";
  });

  simulateEnded(): void {
    this.readyState = "ended";
    this.dispatchEvent(new Event("ended"));
  }
}

export class FakeMediaStream {
  readonly tracks: FakeMediaStreamTrack[];

  constructor(tracks?: FakeMediaStreamTrack[]) {
    this.tracks = tracks ?? [new FakeMediaStreamTrack()];
  }

  getAudioTracks(): MediaStreamTrack[] {
    return this.tracks as unknown as MediaStreamTrack[];
  }

  getTracks(): MediaStreamTrack[] {
    return this.tracks as unknown as MediaStreamTrack[];
  }
}

export interface ScheduledSourceRecord {
  node: FakeAudioBufferSourceNode;
  buffer: FakeAudioBuffer | null;
  startedAt: number | null;
  stopped: boolean;
  disconnected: boolean;
}

export class FakeAudioBuffer {
  readonly numberOfChannels: number;
  readonly length: number;
  readonly sampleRate: number;
  readonly duration: number;
  private readonly channels: Float32Array[];

  constructor(numberOfChannels: number, length: number, sampleRate: number) {
    this.numberOfChannels = numberOfChannels;
    this.length = length;
    this.sampleRate = sampleRate;
    this.duration = length / sampleRate;
    this.channels = Array.from({ length: numberOfChannels }, () => new Float32Array(length));
  }

  getChannelData(channel: number): Float32Array {
    const data = this.channels[channel];
    if (!data) {
      throw new RangeError(`Channel ${String(channel)} out of range`);
    }
    return data;
  }

  copyToChannel(source: Float32Array, channelNumber: number): void {
    this.getChannelData(channelNumber).set(source);
  }
}

export class FakeAudioBufferSourceNode {
  buffer: FakeAudioBuffer | null = null;
  onended: (() => void) | null = null;
  startedAt: number | null = null;
  stopped = false;
  disconnected = false;
  connectedTo: unknown[] = [];

  connect = vi.fn((dest: unknown) => {
    this.connectedTo.push(dest);
    return dest;
  });

  disconnect = vi.fn(() => {
    this.disconnected = true;
  });

  start = vi.fn((when = 0) => {
    this.startedAt = when;
  });

  stop = vi.fn(() => {
    this.stopped = true;
  });

  triggerEnded(): void {
    this.onended?.();
  }
}

export class FakeGainNode {
  readonly gain = { value: 1 };
  disconnected = false;
  connectedTo: unknown[] = [];

  connect = vi.fn((dest: unknown) => {
    this.connectedTo.push(dest);
    return dest;
  });

  disconnect = vi.fn(() => {
    this.disconnected = true;
  });
}

export class FakeMediaStreamAudioSourceNode {
  readonly stream: MediaStream;
  disconnected = false;
  connectedTo: unknown[] = [];

  constructor(stream: MediaStream) {
    this.stream = stream;
  }

  connect = vi.fn((dest: unknown) => {
    this.connectedTo.push(dest);
    return dest;
  });

  disconnect = vi.fn(() => {
    this.disconnected = true;
  });
}

export class FakeMessagePort {
  onmessage: ((event: MessageEvent) => void) | null = null;
  posted: unknown[] = [];

  postMessage = vi.fn((msg: unknown) => {
    this.posted.push(msg);
  });

  emit(data: unknown): void {
    this.onmessage?.({ data } as MessageEvent);
  }
}

export class FakeAudioWorkletNode {
  readonly name: string;
  readonly port = new FakeMessagePort();
  disconnected = false;
  connectedTo: unknown[] = [];

  constructor(name: string) {
    this.name = name;
  }

  connect = vi.fn((dest: unknown) => {
    this.connectedTo.push(dest);
    return dest;
  });

  disconnect = vi.fn(() => {
    this.disconnected = true;
  });
}

export class FakeAudioContext extends EventTarget {
  sampleRate: number;
  currentTime = 0;
  outputLatency: number | undefined;
  state: AudioContextState;
  readonly destination = { kind: "destination" };
  readonly scheduledSources: FakeAudioBufferSourceNode[] = [];
  readonly createdGains: FakeGainNode[] = [];
  readonly createdMediaSources: FakeMediaStreamAudioSourceNode[] = [];
  readonly addModuleUrls: string[] = [];
  addModuleImpl?: (url: string) => Promise<void>;
  resumeCount = 0;
  closeCount = 0;

  audioWorklet: { addModule: (url: string) => Promise<void> } | undefined;

  constructor(options?: {
    sampleRate?: number;
    state?: AudioContextState;
    outputLatency?: number | undefined;
    hasAudioWorklet?: boolean;
  }) {
    super();
    this.sampleRate = options?.sampleRate ?? 48_000;
    this.state = options?.state ?? "running";
    this.outputLatency = options && "outputLatency" in options ? options.outputLatency : 0;
    if (options?.hasAudioWorklet !== false) {
      this.audioWorklet = {
        addModule: vi.fn(async (url: string) => {
          this.addModuleUrls.push(url);
          if (this.addModuleImpl) {
            await this.addModuleImpl(url);
          }
        }),
      };
    }
  }

  setState(next: AudioContextState): void {
    this.state = next;
    this.dispatchEvent(new Event("statechange"));
  }

  resume = vi.fn((): Promise<void> => {
    this.resumeCount += 1;
    if (this.state === "suspended") {
      this.setState("running");
    }
    return Promise.resolve();
  });

  close = vi.fn((): Promise<void> => {
    this.closeCount += 1;
    this.state = "closed";
    return Promise.resolve();
  });

  createBuffer(
    numberOfChannels: number,
    length: number,
    sampleRate: number
  ): AudioBuffer {
    return new FakeAudioBuffer(
      numberOfChannels,
      length,
      sampleRate
    ) as unknown as AudioBuffer;
  }

  createBufferSource(): AudioBufferSourceNode {
    const node = new FakeAudioBufferSourceNode();
    this.scheduledSources.push(node);
    return node as unknown as AudioBufferSourceNode;
  }

  createGain(): GainNode {
    const node = new FakeGainNode();
    this.createdGains.push(node);
    return node as unknown as GainNode;
  }

  createMediaStreamSource(stream: MediaStream): MediaStreamAudioSourceNode {
    const node = new FakeMediaStreamAudioSourceNode(stream);
    this.createdMediaSources.push(node);
    return node as unknown as MediaStreamAudioSourceNode;
  }
}

export class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;

  readonly url: string;
  binaryType: BinaryType = "blob";
  readyState: number = FakeWebSocket.CONNECTING;
  bufferedAmount = 0;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;

  readonly sentText: string[] = [];
  readonly sentBinary: Uint8Array[] = [];
  readonly closeCalls: { code?: number; reason?: string }[] = [];

  constructor(url: string) {
    this.url = url;
  }

  send = vi.fn((data: string | ArrayBuffer | ArrayBufferView) => {
    if (typeof data === "string") {
      this.sentText.push(data);
      return;
    }
    if (data instanceof ArrayBuffer) {
      this.sentBinary.push(new Uint8Array(data.slice(0)));
      return;
    }
    this.sentBinary.push(
      new Uint8Array(data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength))
    );
  });

  close = vi.fn((code?: number, reason?: string) => {
    this.closeCalls.push({ code, reason });
    this.readyState = FakeWebSocket.CLOSED;
  });

  simulateOpen(): void {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.(new Event("open"));
  }

  simulateJson(payload: unknown): void {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }

  simulateText(raw: string): void {
    this.onmessage?.({ data: raw } as MessageEvent);
  }

  simulateBinary(bytes: Uint8Array): void {
    const buf = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
    this.onmessage?.({ data: buf } as MessageEvent);
  }

  simulateError(): void {
    this.onerror?.(new Event("error"));
  }

  simulateClose(code: number, reason = ""): void {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code, reason, wasClean: code === 1000 } as CloseEvent);
  }
}

export function makePcm16Silence(numSamples: number): Uint8Array {
  return new Uint8Array(numSamples * 2);
}

export function makePcm16Tone(
  numSamples: number,
  sampleRate: number,
  freqHz: number,
  amplitude = 0.5
): Uint8Array {
  const bytes = new Uint8Array(numSamples * 2);
  const view = new DataView(bytes.buffer);
  for (let i = 0; i < numSamples; i += 1) {
    const val = Math.sin((2 * Math.PI * freqHz * i) / sampleRate) * amplitude;
    const clamped = Math.max(-1, Math.min(1, val));
    view.setInt16(i * 2, Math.round(clamped * 32_767), true);
  }
  return bytes;
}
