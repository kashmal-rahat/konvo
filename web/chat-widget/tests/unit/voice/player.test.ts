import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { VoiceAudioPlayer } from "../../../src/voice/player.js";
import { FakeAudioContext, makePcm16Silence, makePcm16Tone } from "./fakes.js";

describe("VoiceAudioPlayer (AC 3)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("schedules 24 kHz chunks in order with a 100 ms initial lead and back-to-back continuation", () => {
    const ctx = new FakeAudioContext({ outputLatency: 0 });
    ctx.currentTime = 1.0;
    const doneReplies: number[] = [];
    const firstAudio: { replyId: number; scheduledAtMs: number }[] = [];

    const player = new VoiceAudioPlayer({
      context: ctx as unknown as AudioContext,
      onPlaybackDone: (id) => doneReplies.push(id),
      onFirstAudio: (replyId, scheduledAtMs) => firstAudio.push({ replyId, scheduledAtMs }),
      now: () => 1000,
    });

    // 2400 samples @ 24 kHz = 0.1 s
    player.enqueue(1, makePcm16Tone(2400, 24_000, 440));
    player.enqueue(1, makePcm16Tone(4800, 24_000, 440)); // 0.2 s
    player.enqueue(2, makePcm16Tone(2400, 24_000, 880)); // 0.1 s, queued after reply 1

    expect(ctx.scheduledSources).toHaveLength(3);
    expect(ctx.scheduledSources[0]!.startedAt).toBeCloseTo(1.1, 6);
    expect(ctx.scheduledSources[1]!.startedAt).toBeCloseTo(1.2, 6);
    expect(ctx.scheduledSources[2]!.startedAt).toBeCloseTo(1.4, 6);
    expect(firstAudio).toEqual([
      { replyId: 1, scheduledAtMs: 1100 },
      { replyId: 2, scheduledAtMs: 1400 },
    ]);

    player.markReplyEnd(1);
    expect(doneReplies).toEqual([]);
    ctx.scheduledSources[0]!.triggerEnded();
    expect(doneReplies).toEqual([]);
    ctx.scheduledSources[1]!.triggerEnded();
    expect(doneReplies).toEqual([1]);

    // Duplicate reply_end must not emit playback_done twice
    player.markReplyEnd(1);
    expect(doneReplies).toEqual([1]);

    player.dispose();
  });

  it("handles gaps between chunks without prematurely firing playback_done", () => {
    const ctx = new FakeAudioContext({ outputLatency: 0 });
    ctx.currentTime = 0.5;
    const doneReplies: number[] = [];

    const player = new VoiceAudioPlayer({
      context: ctx as unknown as AudioContext,
      onPlaybackDone: (id) => doneReplies.push(id),
    });

    player.enqueue(1, makePcm16Silence(2400)); // starts at 0.6, ends at 0.7
    ctx.currentTime = 0.75;
    ctx.scheduledSources[0]!.triggerEnded();
    // reply_end has NOT arrived yet, so reply 1 is NOT done despite the gap
    expect(doneReplies).toEqual([]);

    // Second chunk arrives after network gap -> resumes at currentTime (0.9)
    ctx.currentTime = 0.9;
    player.enqueue(1, makePcm16Silence(2400));
    expect(ctx.scheduledSources[1]!.startedAt).toBeCloseTo(0.9, 6);

    player.markReplyEnd(1);
    expect(doneReplies).toEqual([]);

    ctx.currentTime = 1.0;
    ctx.scheduledSources[1]!.triggerEnded();
    expect(doneReplies).toEqual([1]);

    player.dispose();
  });

  it("waits for context.outputLatency after the last buffer ends before firing playback_done", () => {
    const ctx = new FakeAudioContext({ outputLatency: 0.08 }); // 80 ms
    const doneReplies: number[] = [];
    let fakeNow = 100;

    const player = new VoiceAudioPlayer({
      context: ctx as unknown as AudioContext,
      onPlaybackDone: (id) => doneReplies.push(id),
      now: () => fakeNow,
    });

    player.enqueue(1, makePcm16Silence(2400));
    player.markReplyEnd(1);
    ctx.scheduledSources[0]!.triggerEnded();

    expect(doneReplies).toEqual([]);
    fakeNow += 79;
    vi.advanceTimersByTime(79);
    expect(doneReplies).toEqual([]);

    fakeNow += 1;
    vi.advanceTimersByTime(1);
    expect(doneReplies).toEqual([1]);

    // When reply_end arrives AFTER the last buffer ended, only the remaining outputLatency waits
    player.enqueue(2, makePcm16Silence(2400));
    ctx.scheduledSources[1]!.triggerEnded(); // ended at fakeNow = 180
    fakeNow += 30;
    vi.advanceTimersByTime(30);
    player.markReplyEnd(2); // 50 ms left of 80 ms outputLatency
    expect(doneReplies).toEqual([1]);

    fakeNow += 49;
    vi.advanceTimersByTime(49);
    expect(doneReplies).toEqual([1]);

    fakeNow += 1;
    vi.advanceTimersByTime(1);
    expect(doneReplies).toEqual([1, 2]);

    player.dispose();
  });

  it("clear() stops active sources, prevents playback_done on cleared replies, and drops late chunks", () => {
    const ctx = new FakeAudioContext({ outputLatency: 0.05 });
    const doneReplies: number[] = [];

    const player = new VoiceAudioPlayer({
      context: ctx as unknown as AudioContext,
      onPlaybackDone: (id) => doneReplies.push(id),
    });

    player.enqueue(1, makePcm16Silence(2400));
    player.markReplyEnd(1);
    ctx.scheduledSources[0]!.triggerEnded(); // outputLatency timer now pending for reply 1
    player.enqueue(2, makePcm16Silence(2400)); // reply 2 active

    player.clear();

    // Source 0 had already ended (disconnected); active source 1 is stopped immediately.
    expect(ctx.scheduledSources[0]!.disconnected).toBe(true);
    expect(ctx.scheduledSources[1]!.stopped).toBe(true);

    // Advance well past outputLatency -> cleared reply 1 must NEVER fire done
    vi.advanceTimersByTime(500);
    // Even if onended fires late or reply_end arrives late for reply 2 -> never done
    ctx.scheduledSources[1]!.triggerEnded();
    player.markReplyEnd(2);
    vi.advanceTimersByTime(500);
    expect(doneReplies).toEqual([]);

    // Late audio for reply <= 2 is dropped completely
    const countBeforeLate = ctx.scheduledSources.length;
    player.enqueue(1, makePcm16Silence(2400));
    player.enqueue(2, makePcm16Silence(2400));
    expect(ctx.scheduledSources.length).toBe(countBeforeLate);

    // Reply 3 (strictly greater than cleared reply 2) plays normally
    player.enqueue(3, makePcm16Silence(2400));
    expect(ctx.scheduledSources.length).toBe(countBeforeLate + 1);
    player.markReplyEnd(3);
    ctx.scheduledSources[countBeforeLate]!.triggerEnded();
    vi.advanceTimersByTime(50);
    expect(doneReplies).toEqual([3]);

    player.dispose();
  });

  it("holds chunks and never fires playback_done while the AudioContext is suspended", () => {
    const ctx = new FakeAudioContext({ state: "suspended", outputLatency: 0.04 });
    const doneReplies: number[] = [];

    const player = new VoiceAudioPlayer({
      context: ctx as unknown as AudioContext,
      onPlaybackDone: (id) => doneReplies.push(id),
    });

    player.enqueue(1, makePcm16Silence(2400));
    player.markReplyEnd(1);
    vi.advanceTimersByTime(1000);

    // Nothing scheduled and nothing done while suspended
    expect(ctx.scheduledSources).toHaveLength(0);
    expect(doneReplies).toEqual([]);

    // Context resumes -> chunk schedules, plays, finishes, waits outputLatency, then done
    ctx.currentTime = 2.0;
    ctx.setState("running");
    expect(ctx.scheduledSources).toHaveLength(1);
    expect(ctx.scheduledSources[0]!.startedAt).toBeCloseTo(2.1, 6);
    expect(doneReplies).toEqual([]);

    ctx.scheduledSources[0]!.triggerEnded();
    vi.advanceTimersByTime(40);
    expect(doneReplies).toEqual([1]);

    // Also hold completion if context suspends mid-outputLatency timer
    player.enqueue(2, makePcm16Silence(2400));
    player.markReplyEnd(2);
    ctx.scheduledSources[1]!.triggerEnded();
    ctx.setState("suspended");
    vi.advanceTimersByTime(100);
    expect(doneReplies).toEqual([1]);

    ctx.setState("running");
    vi.advanceTimersByTime(40);
    expect(doneReplies).toEqual([1, 2]);

    player.dispose();
  });
});
