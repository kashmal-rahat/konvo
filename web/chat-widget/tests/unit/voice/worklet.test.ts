import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import vm from "node:vm";
import { describe, expect, it } from "vitest";

const WORKLET_PATH = resolve(
  import.meta.dirname,
  "../../../src/voice/riverbend-voice-capture.js"
);

interface PostedFrame {
  pcm: ArrayBuffer;
  rms: number;
}

interface WorkletInstance {
  port: {
    onmessage: ((event: { data: unknown }) => void) | null;
    postMessage: (msg: PostedFrame, transfer?: Transferable[]) => void;
  };
  process(inputs: Float32Array[][], outputs: Float32Array[][]): boolean;
}

function instantiateWorklet(inputSampleRate: number): {
  processor: WorkletInstance;
  frames: PostedFrame[];
} {
  const source = readFileSync(WORKLET_PATH, "utf-8");
  const frames: PostedFrame[] = [];
  let registeredCtor: (new () => WorkletInstance) | undefined;

  class BaseAudioWorkletProcessor {
    port = {
      onmessage: null as ((event: { data: unknown }) => void) | null,
      postMessage: (msg: PostedFrame) => {
        frames.push(msg);
      },
    };
  }

  const sandbox = {
    AudioWorkletProcessor: BaseAudioWorkletProcessor,
    sampleRate: inputSampleRate,
    registerProcessor: (name: string, ctor: new () => WorkletInstance) => {
      if (name === "riverbend-voice-capture") {
        registeredCtor = ctor;
      }
    },
    Float32Array,
    Int16Array,
    Uint8Array,
    ArrayBuffer,
    DataView,
    Math,
  };

  vm.runInNewContext(source, sandbox, { filename: WORKLET_PATH });
  if (!registeredCtor) {
    throw new Error("Worklet did not register processor 'riverbend-voice-capture'");
  }
  return { processor: new registeredCtor(), frames };
}

function feedSignal(
  processor: WorkletInstance,
  channels: Float32Array[]
): void {
  const quantum = 128;
  const total = channels[0]?.length ?? 0;
  for (let offset = 0; offset < total; offset += quantum) {
    const sliceChannels = channels.map((ch) => {
      const end = Math.min(offset + quantum, total);
      const block = new Float32Array(quantum);
      block.set(ch.subarray(offset, end));
      return block;
    });
    const keepAlive = processor.process([sliceChannels], [[]]);
    expect(keepAlive).toBe(true);
  }
}

function decodeFramesToFloat(frames: PostedFrame[]): Float32Array {
  const samples = new Float32Array(frames.length * 1024);
  for (let f = 0; f < frames.length; f += 1) {
    const frame = frames[f]!;
    expect(frame.pcm.byteLength).toBe(2048);
    const view = new DataView(frame.pcm);
    for (let i = 0; i < 1024; i += 1) {
      samples[f * 1024 + i] = view.getInt16(i * 2, true) / 32_768;
    }
  }
  return samples;
}

function dftMagnitudeAt(samples: Float32Array, sampleRate: number, freqHz: number): number {
  let re = 0;
  let im = 0;
  const n = samples.length;
  for (let i = 0; i < n; i += 1) {
    const angle = (2 * Math.PI * freqHz * i) / sampleRate;
    const x = samples[i]!;
    re += x * Math.cos(angle);
    im -= x * Math.sin(angle);
  }
  return (2 / n) * Math.hypot(re, im);
}

function dominantFrequency(samples: Float32Array, sampleRate: number): number {
  let bestFreq = 0;
  let bestMag = -1;
  for (let f = 100; f <= 7500; f += 10) {
    const mag = dftMagnitudeAt(samples, sampleRate, f);
    if (mag > bestMag) {
      bestMag = mag;
      bestFreq = f;
    }
  }
  return bestFreq;
}

describe("riverbend-voice-capture AudioWorklet (AC 2)", () => {
  for (const inputRate of [44_100, 48_000]) {
    it(`resamples a 440 Hz tone from ${String(inputRate)} Hz to 16 kHz with exact length and frequency`, () => {
      const durationSec = 1.0;
      const totalIn = Math.round(inputRate * durationSec);
      const tone = new Float32Array(totalIn);
      for (let i = 0; i < totalIn; i += 1) {
        tone[i] = 0.5 * Math.sin((2 * Math.PI * 440 * i) / inputRate);
      }

      const { processor, frames } = instantiateWorklet(inputRate);
      feedSignal(processor, [tone]);

      // 1.0 s at 16 kHz = 16,000 samples -> floor(16000 / 1024) = 15 full 64 ms frames
      expect(frames.length).toBe(15);
      for (const frame of frames) {
        expect(frame.pcm.byteLength).toBe(2048);
        expect(frame.rms).toBeGreaterThan(0.25);
        expect(frame.rms).toBeLessThan(0.45);
      }

      const pcm = decodeFramesToFloat(frames);
      // Skip initial filter settle (first 128 output samples)
      const steady = pcm.subarray(128);
      const peakFreq = dominantFrequency(steady, 16_000);
      expect(Math.abs(peakFreq - 440)).toBeLessThanOrEqual(10);
      const mag440 = dftMagnitudeAt(steady, 16_000, 440);
      expect(mag440).toBeGreaterThan(0.45);
      expect(mag440).toBeLessThan(0.55);
    });

    it(`attenuates a 10 kHz tone at ${String(inputRate)} Hz so no audible 6 kHz alias appears`, () => {
      const durationSec = 1.0;
      const totalIn = Math.round(inputRate * durationSec);
      const tone10k = new Float32Array(totalIn);
      for (let i = 0; i < totalIn; i += 1) {
        tone10k[i] = 0.8 * Math.sin((2 * Math.PI * 10_000 * i) / inputRate);
      }

      const { processor, frames } = instantiateWorklet(inputRate);
      feedSignal(processor, [tone10k]);

      expect(frames.length).toBe(15);
      const pcm = decodeFramesToFloat(frames);
      // Skip filter startup transient (first 128 output samples)
      const steady = pcm.subarray(128);
      const alias6k = dftMagnitudeAt(steady, 16_000, 6_000);
      // > 55 dB attenuation relative to 0.8 input (< 0.0015 amplitude)
      expect(alias6k).toBeLessThan(0.0015);
      // Steady-state frame RMS is also negligible
      for (const frame of frames.slice(1)) {
        expect(frame.rms).toBeLessThan(0.002);
      }
    });
  }

  it("mixes stereo channels to mono and passes 16 kHz directly without drift", () => {
    const totalIn = 16_000;
    const left = new Float32Array(totalIn);
    const right = new Float32Array(totalIn);
    for (let i = 0; i < totalIn; i += 1) {
      const s = 0.6 * Math.sin((2 * Math.PI * 500 * i) / 16_000);
      left[i] = s;
      right[i] = -s; // Opposite polarity cancels to 0 when mixed to mono
    }

    const { processor, frames } = instantiateWorklet(16_000);
    feedSignal(processor, [left, right]);

    expect(frames.length).toBe(15);
    for (const frame of frames) {
      expect(frame.rms).toBeCloseTo(0, 6);
    }
  });

  it("stops processing when sent a stop message", () => {
    const { processor } = instantiateWorklet(48_000);
    processor.port.onmessage?.({ data: { type: "stop" } });
    expect(processor.process([[new Float32Array(128)]], [[]])).toBe(false);
  });
});
