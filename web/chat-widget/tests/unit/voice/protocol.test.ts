import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  buildVoiceWebSocketUrl,
  decodeAudioDownFrame,
  encodeAudioDownFrame,
  encodeClientMessage,
  errorFromCloseCode,
  parseGatewayMessage,
  type ClientVoiceMessage,
} from "../../../src/voice/protocol.js";

interface VoiceProtocolFixture {
  client_to_gateway: Record<string, ClientVoiceMessage>;
  gateway_to_client: Record<string, Record<string, unknown>>;
  close_codes: Record<string, string | null>;
  binary_audio_down_example: {
    reply_id: number;
    pcm_hex: string;
    frame_hex: string;
  };
}

const FIXTURE_PATH = resolve(
  import.meta.dirname,
  "../../../../../tests/fixtures/voice_protocol.json"
);
const FIXTURE = JSON.parse(readFileSync(FIXTURE_PATH, "utf-8")) as VoiceProtocolFixture;

function hexToBytes(hex: string): Uint8Array {
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i += 1) {
    out[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

function bytesToHex(bytes: Uint8Array): string {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

describe("voice protocol matches tests/fixtures/voice_protocol.json (AC 1 & AC 5)", () => {
  it("encodes every client_to_gateway fixture message identically", () => {
    const entries = Object.entries(FIXTURE.client_to_gateway);
    expect(entries.length).toBe(3);
    for (const [, expectedObj] of entries) {
      const encoded = encodeClientMessage(expectedObj);
      expect(JSON.parse(encoded)).toEqual(expectedObj);
    }
  });

  it("parses every gateway_to_client fixture message identically", () => {
    const entries = Object.entries(FIXTURE.gateway_to_client);
    expect(entries.length).toBe(10);
    for (const [, payload] of entries) {
      const parsed = parseGatewayMessage(JSON.stringify(payload));
      expect(parsed).toEqual(payload);
    }
  });

  it("returns null on malformed or unknown gateway JSON messages", () => {
    expect(parseGatewayMessage("{invalid json")).toBeNull();
    expect(parseGatewayMessage("[]")).toBeNull();
    expect(parseGatewayMessage("null")).toBeNull();
    expect(parseGatewayMessage('{"type":"unknown"}')).toBeNull();
    expect(parseGatewayMessage('{"type":"ready","max_seconds":"600"}')).toBeNull();
    expect(parseGatewayMessage('{"type":"state","state":"sleeping"}')).toBeNull();
    expect(parseGatewayMessage('{"type":"caller_caption","text":123,"final":true}')).toBeNull();
    expect(parseGatewayMessage('{"type":"agent_caption","reply_id":0,"text":"hi","final":true}')).toBeNull();
    expect(parseGatewayMessage('{"type":"reply_end","reply_id":-1}')).toBeNull();
    expect(parseGatewayMessage('{"type":"proposal","summary":null}')).toBeNull();
    expect(parseGatewayMessage('{"type":"outcome","outcome":{"status":"ok"}}')).toBeNull();
    expect(parseGatewayMessage('{"type":"ending","reason":"not_a_reason"}')).toBeNull();
    expect(parseGatewayMessage('{"type":"error","code":42,"message":"bad"}')).toBeNull();
  });

  it("decodes and encodes binary_audio_down_example exactly", () => {
    const example = FIXTURE.binary_audio_down_example;
    const frameBytes = hexToBytes(example.frame_hex);
    const pcmBytes = hexToBytes(example.pcm_hex);

    const decoded = decodeAudioDownFrame(frameBytes.slice().buffer);
    expect(decoded).not.toBeNull();
    expect(decoded?.replyId).toBe(example.reply_id);
    expect(bytesToHex(decoded!.pcmBytes)).toBe(example.pcm_hex);

    const reencoded = encodeAudioDownFrame(example.reply_id, pcmBytes);
    expect(bytesToHex(reencoded)).toBe(example.frame_hex);
  });

  it("rejects truncated or odd-length binary audio frames", () => {
    expect(decodeAudioDownFrame(new Uint8Array([1, 2, 3]))).toBeNull();
    expect(decodeAudioDownFrame(new Uint8Array([1, 0, 0, 0, 0xaa]))).toBeNull();
    // 4-byte header with empty PCM payload is structurally valid (0 samples)
    const empty = decodeAudioDownFrame(new Uint8Array([5, 0, 0, 0]));
    expect(empty).not.toBeNull();
    expect(empty?.replyId).toBe(5);
    expect(empty?.pcmBytes.byteLength).toBe(0);
  });

  it("maps every close code in voice_protocol.json plus 1006 and 1012 to §5.4 errors", () => {
    const expectedMessages: Record<number, string> = {
      4400: "Something went wrong",
      4401: "Session expired, start a new chat",
      4408: "Too many attempts, wait a minute",
      4409: "Wait for the current reply, then try again",
      4429: "Today's voice limit is reached, please type",
      4503: "All lines are busy, please type",
      1011: "Voice isn't available, please type",
    };

    for (const [codeStr, expectedErrorCode] of Object.entries(FIXTURE.close_codes)) {
      const closeCode = Number.parseInt(codeStr, 10);
      const mapped = errorFromCloseCode(closeCode);
      if (expectedErrorCode === null) {
        expect(mapped).toBeNull();
      } else {
        expect(mapped).toEqual({
          code: expectedErrorCode,
          message: expectedMessages[closeCode],
        });
      }
    }

    for (const unexpected of [1006, 1012, 1001, 4999]) {
      expect(errorFromCloseCode(unexpected)).toEqual({
        code: "connection_lost",
        message: "Call ended unexpectedly",
      });
    }
  });

  it("builds WebSocket URLs from apiBase and page location", () => {
    expect(
      buildVoiceWebSocketUrl("", { protocol: "https:", host: "clinic.example.com" })
    ).toBe("wss://clinic.example.com/v1/chat/sessions/current/voice");

    expect(
      buildVoiceWebSocketUrl("", { protocol: "http:", host: "localhost:8000" })
    ).toBe("ws://localhost:8000/v1/chat/sessions/current/voice");

    expect(
      buildVoiceWebSocketUrl("https://api.example.com/")
    ).toBe("wss://api.example.com/v1/chat/sessions/current/voice");

    expect(
      buildVoiceWebSocketUrl("http://127.0.0.1:8000")
    ).toBe("ws://127.0.0.1:8000/v1/chat/sessions/current/voice");

    expect(
      buildVoiceWebSocketUrl("/proxy/", { protocol: "https:", host: "clinic.example.com" })
    ).toBe("wss://clinic.example.com/proxy/v1/chat/sessions/current/voice");
  });
});
