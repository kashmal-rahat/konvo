import { describe, expect, it, vi } from "vitest";
import {
  ChatApiClient,
  type ChatApiError,
  parseSseStream,
} from "../../src/sse-client.js";
import type { SseEvent } from "../../src/types.js";

function makeStream(chunks: (string | Uint8Array)[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(typeof chunk === "string" ? encoder.encode(chunk) : chunk);
      }
      controller.close();
    },
  });
}

describe("parseSseStream", () => {
  it("parses all 6 gateway SSE event types across fragmented chunks and CRLF", async () => {
    const encoder = new TextEncoder();
    const emDashBytes = encoder.encode("—");
    const stream = makeStream([
      "event: token\r\ndata: {\"text\":\"Hello ",
      emDashBytes.slice(0, 1),
      emDashBytes.slice(1),
      " world\"}\r\n\r\n",
      ": keep-alive comment\n\n",
      'event: slots\ndata: {"type_id":"follow-up","time_zone":"America/Denver","days":[],"slots":[{"slot_id":"slot:v1:abc","type_id":"follow-up","starts_at":"2026-12-01T10:00:00-07:00","ends_at":"2026-12-01T10:30:00-07:00","duration_minutes":30,"display_label":"Tue Dec 1, 10:00 AM MST"}]}\n\n',
      'event: pending_action\ndata: {"pending_action_id":"pa-1","action_type":"book","readback":"Follow-up Visit","expires_at":"2026-12-01T09:15:00-07:00"}\n\n',
      'event: handoff\ndata: {"clinic_phone":"(303) 555-0142","office_hours_summary":"Mon-Fri 08:00-17:00","callback_available":false}\n\n',
      'event: error\ndata: {"code":"turn_timeout","message":"Timed out"}\n\n',
      'event: done\ndata: {"degraded":false}',
    ]);

    const events: SseEvent[] = [];
    for await (const ev of parseSseStream(stream)) {
      events.push(ev);
    }

    expect(events.map((e) => e.event)).toEqual([
      "token",
      "slots",
      "pending_action",
      "handoff",
      "error",
      "done",
    ]);
    expect(events[0]).toEqual({ event: "token", data: { text: "Hello — world" } });
    expect(events[1]?.event).toBe("slots");
    expect(events[5]).toEqual({ event: "done", data: { degraded: false } });
  });

  it("ignores malformed JSON frames and unknown event names without throwing", async () => {
    const stream = makeStream([
      'event: unknown_evt\ndata: {"foo":"bar"}\n\n',
      "event: token\ndata: {not valid json\n\n",
      'event: done\ndata: {"degraded":false}\n\n',
    ]);

    const events: SseEvent[] = [];
    for await (const ev of parseSseStream(stream)) {
      events.push(ev);
    }

    expect(events).toEqual([{ event: "done", data: { degraded: false } }]);
  });
});

describe("ChatApiClient", () => {
  it("sends credentials: include on session, history, end, and message requests", async () => {
    const mockFetch = vi.fn<typeof fetch>();
    mockFetch
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ session_active: true, idle_timeout_seconds: 900 }), {
          status: 201,
          headers: { "Content-Type": "application/json" },
        })
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ messages: [], pending_action: null }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ session_active: false }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      );

    const client = new ChatApiClient("http://localhost:8000/", mockFetch);
    const created = await client.createSession();
    expect(created.session_active).toBe(true);
    const history = await client.getHistory();
    expect(history).toEqual({ messages: [], pending_action: null });
    await client.endSession();

    expect(mockFetch).toHaveBeenNthCalledWith(
      1,
      "http://localhost:8000/v1/chat/sessions",
      expect.objectContaining({ method: "POST", credentials: "include" })
    );
    expect(mockFetch).toHaveBeenNthCalledWith(
      2,
      "http://localhost:8000/v1/chat/sessions/current/history",
      expect.objectContaining({ method: "GET", credentials: "include" })
    );
    expect(mockFetch).toHaveBeenNthCalledWith(
      3,
      "http://localhost:8000/v1/chat/sessions/current:end",
      expect.objectContaining({ method: "POST", credentials: "include" })
    );
  });

  it("returns null on 401 from getHistory", async () => {
    const mockFetch = vi.fn<typeof fetch>().mockResolvedValueOnce(
      new Response(
        JSON.stringify({ code: "session_expired", detail: "Session expired." }),
        { status: 401, headers: { "Content-Type": "application/problem+json" } }
      )
    );
    const client = new ChatApiClient("", mockFetch);
    expect(await client.getHistory()).toBeNull();
  });

  it("returns turnInProgress: true on 409 turn_in_progress so widget can absorb it", async () => {
    const mockFetch = vi.fn<typeof fetch>().mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          code: "turn_in_progress",
          detail: "Another message is currently being processed.",
        }),
        { status: 409, headers: { "Content-Type": "application/problem+json" } }
      )
    );
    const client = new ChatApiClient("", mockFetch);
    const events: SseEvent[] = [];
    const result = await client.streamTextMessage("Hello", (e) => events.push(e));
    expect(result).toEqual({ turnInProgress: true });
    expect(events).toEqual([]);
  });

  it("throws structured ChatApiError on 401 session_expired and 429 rate_limited", async () => {
    const mockFetch = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ code: "session_expired", detail: "Expired" }),
          { status: 401, headers: { "Content-Type": "application/problem+json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ code: "rate_limited", detail: "Slow down" }),
          {
            status: 429,
            headers: {
              "Content-Type": "application/problem+json",
              "Retry-After": "12",
            },
          }
        )
      );

    const client = new ChatApiClient("", mockFetch);
    await expect(client.streamTextMessage("Hi", () => undefined)).rejects.toMatchObject({
      status: 401,
      code: "session_expired",
    } satisfies Partial<ChatApiError>);

    await expect(
      client.streamActionEvent("confirm", "pa-1", () => undefined)
    ).rejects.toMatchObject({
      status: 429,
      code: "rate_limited",
      retryAfterSeconds: 12,
    } satisfies Partial<ChatApiError>);
  });

  it("rejects non-http(s) apiBase schemes", () => {
    expect(() => new ChatApiClient("javascript:alert(1)")).toThrow(/apiBase/i);
  });

  it("strips multiple trailing slashes from apiBase in linear time", async () => {
    const mockFetch = vi.fn<typeof fetch>().mockImplementation(() =>
      Promise.resolve(
        new Response(JSON.stringify({ messages: [], pending_action: null }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
      )
    );

    const client = new ChatApiClient("  https://example.test/chat///  ", mockFetch);
    await client.getHistory();
    expect(mockFetch).toHaveBeenLastCalledWith(
      "https://example.test/chat/v1/chat/sessions/current/history",
      expect.any(Object)
    );

    const rootOnlyClient = new ChatApiClient("///", mockFetch);
    await rootOnlyClient.getHistory();
    expect(mockFetch).toHaveBeenLastCalledWith(
      "/v1/chat/sessions/current/history",
      expect.any(Object)
    );
  });

  it("sends optional access_code body on createSession and surfaces 403 access_code errors", async () => {
    const mockFetch = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ code: "access_code_required", detail: "Access code required." }),
          { status: 403, headers: { "Content-Type": "application/problem+json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ code: "access_code_invalid", detail: "Invalid access code." }),
          { status: 403, headers: { "Content-Type": "application/problem+json" } }
        )
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ session_active: true, idle_timeout_seconds: 900 }), {
          status: 201,
          headers: { "Content-Type": "application/json" },
        })
      );

    const client = new ChatApiClient("", mockFetch);

    // Probe with no code omits body
    await expect(client.createSession()).rejects.toMatchObject({
      status: 403,
      code: "access_code_required",
    } satisfies Partial<ChatApiError>);
    expect(mockFetch).toHaveBeenNthCalledWith(
      1,
      "/v1/chat/sessions",
      expect.objectContaining({ method: "POST", credentials: "include" })
    );
    expect(mockFetch.mock.calls[0]?.[1]?.body).toBeUndefined();

    // Wrong code sends JSON body and surfaces access_code_invalid
    await expect(client.createSession("WRONG-CODE-1234")).rejects.toMatchObject({
      status: 403,
      code: "access_code_invalid",
    } satisfies Partial<ChatApiError>);
    expect(mockFetch).toHaveBeenNthCalledWith(
      2,
      "/v1/chat/sessions",
      expect.objectContaining({
        method: "POST",
        credentials: "include",
        headers: expect.objectContaining({ "Content-Type": "application/json" }),
        body: JSON.stringify({ access_code: "WRONG-CODE-1234" }),
      })
    );

    // Correct code succeeds
    const created = await client.createSession("TEST-CODE-0000-0000");
    expect(created.session_active).toBe(true);
  });
});
