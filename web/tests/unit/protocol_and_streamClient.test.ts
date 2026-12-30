import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../src/api/common';
import { createSseParser } from '../../src/api/stream/parseSse';
import {
  ConsultStreamEvent,
  createStreamProtocolValidator,
  StreamProtocolError,
} from '../../src/api/stream/protocol';
import { ConsultationRequestBody, runConsultationStream } from '../../src/api/streamClient';

function makeBody(requestId = '11111111-1111-4111-8111-111111111111'): ConsultationRequestBody {
  return {
    request_id: requestId,
    turn: 1,
    region: 'TEST_A',
    subject: 'self',
    question: '甲区物业费提取主要讲什么？',
    facts: {},
    asked_slots: [],
    reply: null,
  };
}

function makeSseResponse(
  chunks: string[],
  headers: Record<string, string> = {},
): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const c of chunks) {
        controller.enqueue(encoder.encode(c));
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: {
      'Content-Type': 'text/event-stream; charset=utf-8',
      ...headers,
    },
  });
}

const VALID_RESULT_JSON = JSON.stringify({
  kind: 'answer',
  summary: '测试摘要',
  items: [
    {
      id: 'f1',
      kind: 'reviewed_fact',
      text: '甲区物业费事项仅受理家庭名下的甲区自住住房。',
      claim_ids: ['cl1'],
      citation_ids: ['c1'],
    },
  ],
  missing: [],
  next_step: '以主管部门为准',
  citations: [{ id: 'c1', revision_id: 'r1', evidence_id: 'e1', label: '物业费·第1段' }],
  degraded: [],
  next_context: { facts: {}, asked_slots: [] },
});

describe('E23: Stream protocol validation & illegal transitions', () => {
  function runRaw(raw: string): ConsultStreamEvent[] {
    const parser = createSseParser();
    const validator = createStreamProtocolValidator();
    const out: ConsultStreamEvent[] = [];
    for (const f of parser.feed(raw)) {
      const res = validator.validate(f);
      if (res.status === 'accepted') out.push(res.event);
    }
    parser.finish();
    validator.assertCompletedOnEof();
    return out;
  }

  it('rejects EOF right after result without done', () => {
    const raw = `id: 1\nevent: result\ndata: ${VALID_RESULT_JSON}\n\n`;
    expect(() => runRaw(raw)).toThrow(StreamProtocolError);
  });

  it('rejects done without prior result', () => {
    const raw = 'id: 1\nevent: done\ndata: {"status":"completed"}\n\n';
    expect(() => runRaw(raw)).toThrow(StreamProtocolError);
  });

  it('accepts identical duplicate event id and rejects conflicting duplicate id', () => {
    const okDup =
      'id: 1\nevent: progress\ndata: {"stage":"retrieving"}\n\n' +
      'id: 1\nevent: progress\ndata: {"stage":"retrieving"}\n\n' +
      `id: 2\nevent: result\ndata: ${VALID_RESULT_JSON}\n\n` +
      'id: 3\nevent: done\ndata: {"status":"completed"}\n\n';
    expect(runRaw(okDup)).toHaveLength(3);

    const conflictDup =
      'id: 1\nevent: progress\ndata: {"stage":"retrieving"}\n\n' +
      'id: 1\nevent: progress\ndata: {"stage":"fusing"}\n\n';
    expect(() => runRaw(conflictDup)).toThrow(StreamProtocolError);
  });

  it('rejects fact referencing unknown citation id', () => {
    const raw =
      'id: 1\nevent: fact\ndata: {"item":{"id":"f1","kind":"reviewed_fact","text":"x","claim_ids":[],"citation_ids":["c99"]}}\n\n';
    expect(() => runRaw(raw)).toThrow(StreamProtocolError);
  });

  it('accepts standalone error termination (e.g. EVIDENCE_CHANGED)', () => {
    const raw =
      'id: 1\nevent: progress\ndata: {"stage":"retrieving"}\n\n' +
      'id: 2\nevent: error\ndata: {"code":"EVIDENCE_CHANGED","message":"已撤回","retryable":true,"discard_partial":true}\n\n';
    const events = runRaw(raw);
    expect(events[1]?.event).toBe('error');
  });
});

describe('E15, E17, E07: Stream client timeouts, single retry, idle abort, and cancellation', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('E15-a: retries once with SAME request_id after first-event timeout when retryEnabled=true', async () => {
    vi.useFakeTimers();
    let mockNow = 0;
    const seenAttempts: Array<{ reqId: string | null; attemptHdr: string | null }> = [];

    const fetchMock: typeof fetch = vi.fn(async (_url, init) => {
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      seenAttempts.push({
        reqId: hdrs['X-Request-ID'] ?? null,
        attemptHdr: hdrs['X-Attempt-No'] ?? null,
      });

      if (seenAttempts.length === 1) {
        // Attempt 1: send headers + comment heartbeat only, never send business event
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(new TextEncoder().encode(': keepalive\n\n'));
            init?.signal?.addEventListener('abort', () => {
              try {
                controller.error(new DOMException('Aborted', 'AbortError'));
              } catch {
                // ignore
              }
            });
          },
        });
        return new Response(stream, {
          status: 200,
          headers: {
            'Content-Type': 'text/event-stream; charset=utf-8',
            'X-Request-ID': hdrs['X-Request-ID'] ?? '',
          },
        });
      }

      // Attempt 2 succeeds
      return makeSseResponse(
        [
          'id: 1\nevent: progress\ndata: {"stage":"retrieving"}\n\n',
          `id: 2\nevent: result\ndata: ${VALID_RESULT_JSON}\n\n`,
          'id: 3\nevent: done\ndata: {"status":"completed"}\n\n',
        ],
        { 'X-Request-ID': hdrs['X-Request-ID'] ?? '' },
      );
    });

    const events: ConsultStreamEvent[] = [];
    const controller = new AbortController();
    const promise = runConsultationStream({
      body: makeBody(),
      signal: controller.signal,
      onEvent: (ev) => events.push(ev),
      retryEnabled: true,
      firstEventTimeoutMs: 10_000,
      idleTimeoutMs: 30_000,
      totalTimeoutMs: 60_000,
      fetchImpl: fetchMock,
      now: () => mockNow,
      randomBackoffMs: () => 400,
    });

    // Advance past 10s first-event timeout + 400ms backoff
    mockNow = 10_000;
    await vi.advanceTimersByTimeAsync(10_000);
    mockNow = 10_400;
    await vi.advanceTimersByTimeAsync(450);

    const metrics = await promise;
    expect(seenAttempts).toEqual([
      { reqId: '11111111-1111-4111-8111-111111111111', attemptHdr: '1' },
      { reqId: '11111111-1111-4111-8111-111111111111', attemptHdr: '2' },
    ]);
    expect(metrics.attempts).toBe(2);
    expect(events.map((e) => e.event)).toEqual(['progress', 'result', 'done']);
  });

  it('E15-b: stops after 2 consecutive first-event timeouts without issuing a 3rd attempt', async () => {
    vi.useFakeTimers();
    let mockNow = 0;
    let calls = 0;

    const fetchMock: typeof fetch = vi.fn(async (_url, init) => {
      calls += 1;
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          init?.signal?.addEventListener('abort', () => {
            try {
              controller.error(new DOMException('Aborted', 'AbortError'));
            } catch {
              // ignore
            }
          });
        },
      });
      return new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream; charset=utf-8' },
      });
    });

    const controller = new AbortController();
    const promise = runConsultationStream({
      body: makeBody(),
      signal: controller.signal,
      onEvent: () => {},
      retryEnabled: true,
      firstEventTimeoutMs: 10_000,
      totalTimeoutMs: 60_000,
      fetchImpl: fetchMock,
      now: () => mockNow,
      randomBackoffMs: () => 400,
    });
    const settled = promise.catch((e: unknown) => e);

    mockNow = 10_000;
    await vi.advanceTimersByTimeAsync(10_000);
    mockNow = 10_400;
    await vi.advanceTimersByTimeAsync(400);
    mockNow = 20_400;
    await vi.advanceTimersByTimeAsync(10_000);

    const err = await settled;
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).code).toBe('FIRST_EVENT_TIMEOUT');
    expect(calls).toBe(2);
  });

  it('E17: idle timeout after first event with only heartbeats aborts without auto-retry; cancel during backoff makes no 2nd request', async () => {
    vi.useFakeTimers();
    let mockNow = 0;
    let calls = 0;

    const fetchMock: typeof fetch = vi.fn(async (_url, init) => {
      calls += 1;
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const enc = new TextEncoder();
          controller.enqueue(enc.encode('id: 1\nevent: progress\ndata: {"stage":"retrieving"}\n\n'));
          const hb = setInterval(() => {
            try {
              controller.enqueue(enc.encode(': ping\n\n'));
            } catch {
              clearInterval(hb);
            }
          }, 5_000);
          init?.signal?.addEventListener('abort', () => {
            clearInterval(hb);
            try {
              controller.error(new DOMException('Aborted', 'AbortError'));
            } catch {
              // ignore
            }
          });
        },
      });
      return new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream; charset=utf-8' },
      });
    });

    const controller = new AbortController();
    const promise = runConsultationStream({
      body: makeBody(),
      signal: controller.signal,
      onEvent: () => {},
      retryEnabled: true,
      firstEventTimeoutMs: 10_000,
      idleTimeoutMs: 30_000,
      totalTimeoutMs: 60_000,
      fetchImpl: fetchMock,
      now: () => mockNow,
    });
    const settled = promise.catch((e: unknown) => e);

    // Advance 30s while only comments arrive -> must hit IDLE_TIMEOUT with 1 attempt only
    for (let i = 0; i < 6; i++) {
      mockNow += 5_000;
      await vi.advanceTimersByTimeAsync(5_000);
    }

    const err = await settled;
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).code).toBe('IDLE_TIMEOUT');
    expect(calls).toBe(1);

    // Verify cancelling during backoff prevents 2nd HTTP call
    let backoffCalls = 0;
    const fetchBackoff: typeof fetch = vi.fn(async (_url, init) => {
      backoffCalls += 1;
      const stream = new ReadableStream<Uint8Array>({
        start(c) {
          init?.signal?.addEventListener('abort', () => {
            try {
              c.error(new DOMException('Aborted', 'AbortError'));
            } catch {
              // ignore
            }
          });
        },
      });
      return new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream; charset=utf-8' },
      });
    });

    const cancelCtrl = new AbortController();
    mockNow = 0;
    const p2 = runConsultationStream({
      body: makeBody('22222222-2222-4222-8222-222222222222'),
      signal: cancelCtrl.signal,
      onEvent: () => {},
      retryEnabled: true,
      firstEventTimeoutMs: 10_000,
      fetchImpl: fetchBackoff,
      now: () => mockNow,
      randomBackoffMs: () => 500,
    });
    const s2 = p2.catch((e: unknown) => e);

    mockNow = 10_000;
    await vi.advanceTimersByTimeAsync(10_000);
    // Now inside 500ms backoff; abort at +200ms
    await vi.advanceTimersByTimeAsync(200);
    cancelCtrl.abort();
    await vi.advanceTimersByTimeAsync(500);

    const err2 = await s2;
    expect(err2).toBeInstanceOf(ApiError);
    expect((err2 as ApiError).kind).toBe('cancelled');
    expect(backoffCalls).toBe(1);
  });
});
