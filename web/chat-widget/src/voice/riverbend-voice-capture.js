const TARGET_SAMPLE_RATE = 16000;
const FRAME_SAMPLES = 1024;
const LOWPASS_CUTOFF_HZ = 6500;
const FIR_TAPS = 65;

/**
 * Design a Blackman-windowed sinc FIR low-pass filter normalized to unity DC gain.
 * With 65 taps and a 6.5 kHz cutoff, a 10 kHz tone at 44.1 or 48 kHz is attenuated
 * by > 60 dB before decimation to 16 kHz, preventing audible 6 kHz aliasing.
 */
function designLowPassFir(inputRate, cutoffHz, numTaps) {
  const coeffs = new Float32Array(numTaps);
  const half = (numTaps - 1) / 2;
  const fc = cutoffHz / inputRate;
  let sum = 0;

  for (let n = 0; n < numTaps; n += 1) {
    const m = n - half;
    const sinc = m === 0 ? 2 * fc : Math.sin(2 * Math.PI * fc * m) / (Math.PI * m);
    const ratio = n / (numTaps - 1);
    const window =
      0.42 - 0.5 * Math.cos(2 * Math.PI * ratio) + 0.08 * Math.cos(4 * Math.PI * ratio);
    const val = sinc * window;
    coeffs[n] = val;
    sum += val;
  }

  for (let n = 0; n < numTaps; n += 1) {
    coeffs[n] /= sum;
  }
  return coeffs;
}

function mixToMono(channels, outBuffer) {
  const channelCount = channels.length;
  const length = outBuffer.length;
  if (channelCount === 1) {
    outBuffer.set(channels[0]);
    return;
  }
  const scale = 1 / channelCount;
  for (let i = 0; i < length; i += 1) {
    let sum = 0;
    for (let c = 0; c < channelCount; c += 1) {
      sum += channels[c][i];
    }
    outBuffer[i] = sum * scale;
  }
}

function encodeFramePcm16Le(samples) {
  const buffer = new ArrayBuffer(samples.length * 2);
  const view = new DataView(buffer);
  let sumSquares = 0;

  for (let i = 0; i < samples.length; i += 1) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    sumSquares += s * s;
    const scaled = s < 0 ? Math.round(s * 32768) : Math.round(s * 32767);
    const clamped = Math.max(-32768, Math.min(32767, scaled));
    view.setInt16(i * 2, clamped, true);
  }

  return { pcm: buffer, rms: Math.sqrt(sumSquares / samples.length) };
}

class RiverbendVoiceCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._stopped = false;
    this._inputRate = sampleRate;
    this._ratio = this._inputRate / TARGET_SAMPLE_RATE;
    this._needsFilter = this._inputRate > TARGET_SAMPLE_RATE;
    this._coeffs = this._needsFilter
      ? designLowPassFir(this._inputRate, LOWPASS_CUTOFF_HZ, FIR_TAPS)
      : null;
    this._delay = this._needsFilter ? new Float32Array(FIR_TAPS) : null;
    this._delayIndex = 0;
    this._phase = 0;
    this._prevSample = 0;
    this._frameBuffer = new Float32Array(FRAME_SAMPLES);
    this._frameOffset = 0;
    this._monoScratch = new Float32Array(128);
    this._filteredScratch = new Float32Array(128);

    this.port.onmessage = (event) => {
      if (event.data && event.data.type === "stop") {
        this._stopped = true;
      }
    };
  }

  _filterBlock(mono, out) {
    const coeffs = this._coeffs;
    const delay = this._delay;
    const taps = coeffs.length;
    let idx = this._delayIndex;

    for (let i = 0; i < mono.length; i += 1) {
      delay[idx] = mono[i];
      let acc = 0;
      let tapPos = idx;
      for (let k = 0; k < taps; k += 1) {
        acc += coeffs[k] * delay[tapPos];
        tapPos = tapPos === 0 ? taps - 1 : tapPos - 1;
      }
      out[i] = acc;
      idx = idx + 1 === taps ? 0 : idx + 1;
    }
    this._delayIndex = idx;
  }

  _pushOutputSample(sample) {
    this._frameBuffer[this._frameOffset] = sample;
    this._frameOffset += 1;
    if (this._frameOffset === FRAME_SAMPLES) {
      const { pcm, rms } = encodeFramePcm16Le(this._frameBuffer);
      this.port.postMessage({ pcm, rms }, [pcm]);
      this._frameOffset = 0;
    }
  }

  _resampleAndEmit(source) {
    const len = source.length;
    if (this._inputRate === TARGET_SAMPLE_RATE) {
      for (let i = 0; i < len; i += 1) {
        this._pushOutputSample(source[i]);
      }
      this._prevSample = source[len - 1];
      return;
    }

    let phase = this._phase;
    const ratio = this._ratio;
    while (phase < len) {
      const idx = Math.floor(phase);
      const frac = phase - idx;
      const s0 = idx === 0 ? this._prevSample : source[idx - 1];
      const s1 = source[idx];
      this._pushOutputSample(s0 + frac * (s1 - s0));
      phase += ratio;
    }
    this._phase = phase - len;
    this._prevSample = source[len - 1];
  }

  process(inputs) {
    if (this._stopped) {
      return false;
    }
    const channels = inputs[0];
    if (!channels || channels.length === 0 || channels[0].length === 0) {
      return true;
    }

    const len = channels[0].length;
    if (this._monoScratch.length !== len) {
      this._monoScratch = new Float32Array(len);
      this._filteredScratch = new Float32Array(len);
    }

    mixToMono(channels, this._monoScratch);
    if (this._needsFilter) {
      this._filterBlock(this._monoScratch, this._filteredScratch);
      this._resampleAndEmit(this._filteredScratch);
    } else {
      this._resampleAndEmit(this._monoScratch);
    }
    return true;
  }
}

registerProcessor("riverbend-voice-capture", RiverbendVoiceCaptureProcessor);
