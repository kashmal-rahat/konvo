import { expect, test } from "@playwright/test";

function dftMagnitudeAt(samples: number[], sampleRate: number, freqHz: number): number {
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

test.describe("Voice AudioWorklet — Real Gateway CSP & Chromium", () => {
  test("loads built worklet from /widget/ under real CSP, feeds an oscillator, and checks 16 kHz PCM frames", async ({
    page,
  }) => {
    const consoleErrors: string[] = [];
    page.on("console", (msg) => {
      if (msg.type() === "error") {
        if (
          msg.text().includes("401 (Unauthorized)") ||
          msg.text().includes("403 (Forbidden)")
        ) {
          return;
        }
        consoleErrors.push(msg.text());
      }
    });
    page.on("pageerror", (err) => {
      consoleErrors.push(err.message);
    });

    const response = await page.goto("/widget/embed-test.html");
    expect(response?.status()).toBe(200);
    const csp = response?.headers()["content-security-policy"] ?? "";
    expect(csp).toContain("default-src 'self'");
    expect(csp).toContain("script-src 'self'");
    expect(csp).not.toContain("'unsafe-inline'");

    const workletResp = await page.request.get("/widget/riverbend-voice-capture.js");
    expect(workletResp.status()).toBe(200);

    const result = await page.evaluate(async () => {
      const cspViolations: string[] = [];
      const onViolation = (ev: SecurityPolicyViolationEvent): void => {
        cspViolations.push(`${ev.violatedDirective}: ${ev.blockedURI}`);
      };
      document.addEventListener("securitypolicyviolation", onViolation);

      try {
        const workletUrl = new URL(
          "riverbend-voice-capture.js",
          `${window.location.origin}/widget/riverbend-chat-widget.js`
        ).href;

        const runOscillator = async (
          inputRate: number,
          freqHz: number,
          amplitude: number
        ): Promise<{
          byteLengths: number[];
          rmsValues: number[];
          samples: number[];
        }> => {
          const ctx = new OfflineAudioContext(1, inputRate, inputRate);
          await ctx.audioWorklet.addModule(workletUrl);

          const osc = ctx.createOscillator();
          osc.type = "sine";
          osc.frequency.value = freqHz;

          const gain = ctx.createGain();
          gain.gain.value = amplitude;

          const worklet = new AudioWorkletNode(ctx, "riverbend-voice-capture", {
            numberOfInputs: 1,
            numberOfOutputs: 1,
            channelCount: 1,
          });
          const silentOut = ctx.createGain();
          silentOut.gain.value = 0;

          const byteLengths: number[] = [];
          const rmsValues: number[] = [];
          const samples: number[] = [];

          worklet.port.onmessage = (event: MessageEvent): void => {
            const payload = event.data as { pcm: ArrayBuffer; rms: number };
            byteLengths.push(payload.pcm.byteLength);
            rmsValues.push(payload.rms);
            const view = new DataView(payload.pcm);
            for (let i = 0; i < 1024; i += 1) {
              samples.push(view.getInt16(i * 2, true) / 32_768);
            }
          };

          osc.connect(gain);
          gain.connect(worklet);
          worklet.connect(silentOut);
          silentOut.connect(ctx.destination);

          osc.start(0);
          await ctx.startRendering();
          // Allow final posted MessagePort frames to flush to the main thread.
          await new Promise<void>((resolve) => {
            setTimeout(resolve, 25);
          });

          return { byteLengths, rmsValues, samples };
        };

        const tone440 = await runOscillator(48_000, 440, 0.5);
        const alias10k = await runOscillator(44_100, 10_000, 0.8);

        return { cspViolations, tone440, alias10k };
      } finally {
        document.removeEventListener("securitypolicyviolation", onViolation);
      }
    });

    expect(result.cspViolations).toEqual([]);
    expect(consoleErrors).toEqual([]);

    // 1.0 s @ 48 kHz -> 16 kHz => 15 frames of 1,024 PCM16LE samples (2,048 bytes each)
    expect(result.tone440.byteLengths).toHaveLength(15);
    expect(result.tone440.byteLengths.every((len) => len === 2048)).toBe(true);
    expect(result.tone440.rmsValues.every((rms) => rms > 0.25 && rms < 0.45)).toBe(true);

    const steady440 = result.tone440.samples.slice(128);
    expect(dftMagnitudeAt(steady440, 16_000, 440)).toBeGreaterThan(0.45);
    expect(dftMagnitudeAt(steady440, 16_000, 880)).toBeLessThan(0.02);

    // 10 kHz tone @ 44.1 kHz must be attenuated so no audible 6 kHz alias appears
    expect(result.alias10k.byteLengths).toHaveLength(15);
    const steady10k = result.alias10k.samples.slice(128);
    expect(dftMagnitudeAt(steady10k, 16_000, 6_000)).toBeLessThan(0.0015);
  });
});
