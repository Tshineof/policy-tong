import { ApiError, buildApiUrl, parseBackendErrorBody } from './common';
import { createSseParser, DEFAULT_MAX_FRAME_BYTES, SseFrameLimitError } from './stream/parseSse';
import {
  ConsultStreamEvent,
  createStreamProtocolValidator,
  StreamProtocolError,
} from './stream/protocol';

export interface ConsultationRequestBody {
  request_id: string;
  turn: number;
  region: string;
  subject: 'self' | 'other';
  question: string;
  facts: Record<string, unknown>;
  asked_slots: string[];
  reply: { slot: string | null; value?: string | number | boolean; text?: string } | null;
}

export interface StreamTimingMetrics {
  requestId: string;
  attempts: number;
  headersMs: number | null;
  firstEventMs: number | null;
  firstFactMs: number | null;
  totalMs: number;
}

export interface StreamClientOptions {
  body: ConsultationRequestBody;
  signal: AbortSignal;
  onEvent: (event: ConsultStreamEvent, attemptNo: number) => void;
  onAttemptStart?: (attemptNo: number) => void;
  onMetrics?: (metrics: StreamTimingMetrics) => void;
  retryEnabled?: boolean;
  firstEventTimeoutMs?: number;
  idleTimeoutMs?: number;
  totalTimeoutMs?: number;
  maxFrameBytes?: number;
  fetchImpl?: typeof fetch;
  now?: () => number;
  randomBackoffMs?: () => number;
}

const DEFAULT_FIRST_EVENT_TIMEOUT_MS = 10_000;
const DEFAULT_IDLE_TIMEOUT_MS = 30_000;
const DEFAULT_TOTAL_TIMEOUT_MS = 60_000;

function defaultRetryEnabled(): boolean {
  try {
    return import.meta.env.VITE_CONSULT_RETRY_ENABLED === 'true';
  } catch {
    return false;
  }
}

function defaultRandomBackoff(): number {
  return 300 + Math.floor(Math.random() * 301);
}

function sleepWithAbort(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new DOMException('Aborted', 'AbortError'));
      return;
    }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', onAbort);
      reject(new DOMException('Aborted', 'AbortError'));
    };
    signal.addEventListener('abort', onAbort, { once: true });
  });
}

export async function runConsultationStream(
  options: StreamClientOptions,
): Promise<StreamTimingMetrics> {
  const {
    body,
    signal: outerSignal,
    onEvent,
    onAttemptStart,
    onMetrics,
    retryEnabled = defaultRetryEnabled(),
    firstEventTimeoutMs = DEFAULT_FIRST_EVENT_TIMEOUT_MS,
    idleTimeoutMs = DEFAULT_IDLE_TIMEOUT_MS,
    totalTimeoutMs = DEFAULT_TOTAL_TIMEOUT_MS,
    maxFrameBytes = DEFAULT_MAX_FRAME_BYTES,
    fetchImpl = fetch,
    now = () => performance.now(),
    randomBackoffMs = defaultRandomBackoff,
  } = options;

  const startedAt = now();
  const totalDeadline = startedAt + totalTimeoutMs;
  const url = buildApiUrl('/consultations/stream');
  const serializedBody = JSON.stringify(body);

  let headersMs: number | null = null;
  let firstEventMs: number | null = null;
  let firstFactMs: number | null = null;
  let attemptsRun = 0;

  const finalizeMetrics = (): StreamTimingMetrics => {
    const m: StreamTimingMetrics = {
      requestId: body.request_id,
      attempts: attemptsRun,
      headersMs,
      firstEventMs,
      firstFactMs,
      totalMs: Math.max(0, Math.round(now() - startedAt)),
    };
    onMetrics?.(m);
    return m;
  };

  for (let attemptNo = 1; attemptNo <= 2; attemptNo++) {
    if (outerSignal.aborted) {
      throw new ApiError({
        kind: 'cancelled',
        status: 0,
        code: 'CANCELLED',
        message: '已停止本次生成。',
        requestId: body.request_id,
        retryable: false,
      });
    }

    const remainingTotal = totalDeadline - now();
    if (remainingTotal <= 0) {
      throw new ApiError({
        kind: 'timeout',
        status: 0,
        code: 'TOTAL_TIMEOUT',
        message: '咨询总耗时超过上限，请重新发起。',
        requestId: body.request_id,
        retryable: true,
      });
    }

    attemptsRun = attemptNo;
    onAttemptStart?.(attemptNo);

    const attemptController = new AbortController();
    let abortReason: 'outer' | 'first_event_timeout' | 'idle_timeout' | 'total_timeout' | null =
      null;

    const onOuterAbort = () => {
      abortReason = 'outer';
      attemptController.abort();
    };
    outerSignal.addEventListener('abort', onOuterAbort, { once: true });

    const totalTimer = setTimeout(() => {
      abortReason = 'total_timeout';
      attemptController.abort();
    }, remainingTotal);

    let receivedFirstBusinessEvent = false;
    let firstEventTimer: ReturnType<typeof setTimeout> | null = setTimeout(() => {
      if (!receivedFirstBusinessEvent) {
        abortReason = 'first_event_timeout';
        attemptController.abort();
      }
    }, Math.min(firstEventTimeoutMs, remainingTotal));

    let idleTimer: ReturnType<typeof setTimeout> | null = null;
    const resetIdleTimer = () => {
      if (idleTimer !== null) {
        clearTimeout(idleTimer);
      }
      const rem = totalDeadline - now();
      if (rem <= 0) {
        abortReason = 'total_timeout';
        attemptController.abort();
        return;
      }
      idleTimer = setTimeout(() => {
        abortReason = 'idle_timeout';
        attemptController.abort();
      }, Math.min(idleTimeoutMs, rem));
    };

    let reader: ReadableStreamDefaultReader<string> | null = null;

    const cleanupAttempt = async () => {
      outerSignal.removeEventListener('abort', onOuterAbort);
      clearTimeout(totalTimer);
      if (firstEventTimer !== null) {
        clearTimeout(firstEventTimer);
        firstEventTimer = null;
      }
      if (idleTimer !== null) {
        clearTimeout(idleTimer);
        idleTimer = null;
      }
      if (reader) {
        try {
          await reader.cancel();
        } catch {
          // ignore
        }
        try {
          reader.releaseLock();
        } catch {
          // ignore
        }
        reader = null;
      }
    };

    try {
      const response = await fetchImpl(url, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'text/event-stream',
          'X-Request-ID': body.request_id,
          'X-Attempt-No': String(attemptNo),
        },
        body: serializedBody,
        signal: attemptController.signal,
      });

      headersMs = Math.max(0, Math.round(now() - startedAt));

      if (!response.ok) {
        let errJson: unknown = null;
        try {
          errJson = await response.json();
        } catch {
          errJson = null;
        }
        throw parseBackendErrorBody(errJson, response.status, body.request_id);
      }

      const contentType = (response.headers.get('content-type') ?? '').toLowerCase();
      if (!contentType.includes('text/event-stream')) {
        throw new ApiError({
          kind: 'protocol',
          status: response.status,
          code: 'INVALID_CONTENT_TYPE',
          message: `响应类型错误：${contentType || '缺失'}`,
          requestId: body.request_id,
          retryable: false,
        });
      }

      const respReqId = response.headers.get('x-request-id');
      if (respReqId && respReqId !== body.request_id) {
        throw new ApiError({
          kind: 'protocol',
          status: response.status,
          code: 'REQUEST_ID_MISMATCH',
          message: '响应请求标识与当前咨询不匹配。',
          requestId: body.request_id,
          retryable: false,
        });
      }

      if (!response.body) {
        throw new ApiError({
          kind: 'stream_broken',
          status: response.status,
          code: 'EMPTY_BODY',
          message: '响应缺少流式正文。',
          requestId: body.request_id,
          retryable: false,
        });
      }

      const parser = createSseParser(maxFrameBytes);
      const validator = createStreamProtocolValidator();
      const textStream = response.body.pipeThrough(new TextDecoderStream('utf-8'));
      reader = textStream.getReader();

      let terminalReached = false;

      while (true) {
        const { value, done } = await reader.read();
        if (done) {
          parser.finish();
          break;
        }
        const frames = parser.feed(value);
        for (const frame of frames) {
          const check = validator.validate(frame);
          if (check.status === 'duplicate') {
            // Duplicate event IDs do NOT refresh idle timer
            continue;
          }
          const ev = check.event;
          if (!receivedFirstBusinessEvent) {
            receivedFirstBusinessEvent = true;
            firstEventMs = Math.max(0, Math.round(now() - startedAt));
            if (firstEventTimer !== null) {
              clearTimeout(firstEventTimer);
              firstEventTimer = null;
            }
          }
          if (ev.event === 'fact' && firstFactMs === null) {
            firstFactMs = Math.max(0, Math.round(now() - startedAt));
          }

          if (ev.event === 'done' || ev.event === 'error') {
            terminalReached = true;
            if (idleTimer !== null) {
              clearTimeout(idleTimer);
              idleTimer = null;
            }
          } else {
            resetIdleTimer();
          }

          onEvent(ev, attemptNo);
        }
        if (terminalReached) {
          break;
        }
      }

      validator.assertCompletedOnEof();
      await cleanupAttempt();
      return finalizeMetrics();
    } catch (err: unknown) {
      await cleanupAttempt();

      // Check our controlled abort reasons first
      if (abortReason === 'outer' || outerSignal.aborted) {
        throw new ApiError({
          kind: 'cancelled',
          status: 0,
          code: 'CANCELLED',
          message: '已停止本次生成。',
          requestId: body.request_id,
          retryable: false,
        });
      }

      if (abortReason === 'first_event_timeout') {
        const canRetry = retryEnabled && attemptNo === 1 && totalDeadline - now() > 50;
        if (canRetry) {
          const backoff = Math.min(randomBackoffMs(), Math.max(0, totalDeadline - now() - 20));
          try {
            await sleepWithAbort(backoff, outerSignal);
          } catch {
            throw new ApiError({
              kind: 'cancelled',
              status: 0,
              code: 'CANCELLED',
              message: '已停止本次生成。',
              requestId: body.request_id,
              retryable: false,
            });
          }
          continue;
        }
        throw new ApiError({
          kind: 'timeout',
          status: 0,
          code: 'FIRST_EVENT_TIMEOUT',
          message: '等待首条业务事件超时，请手动重新生成。',
          requestId: body.request_id,
          retryable: true,
        });
      }

      if (abortReason === 'idle_timeout') {
        throw new ApiError({
          kind: 'timeout',
          status: 0,
          code: 'IDLE_TIMEOUT',
          message: '流式响应长时间无新进展已中断，请手动重新生成。',
          requestId: body.request_id,
          retryable: true,
        });
      }

      if (abortReason === 'total_timeout') {
        throw new ApiError({
          kind: 'timeout',
          status: 0,
          code: 'TOTAL_TIMEOUT',
          message: '咨询总耗时超过上限，请重新发起。',
          requestId: body.request_id,
          retryable: true,
        });
      }

      if (err instanceof SseFrameLimitError || err instanceof StreamProtocolError) {
        throw new ApiError({
          kind: 'protocol',
          status: 200,
          code: err.code,
          message: err.message,
          requestId: body.request_id,
          retryable: true,
        });
      }

      if (err instanceof ApiError) {
        throw err;
      }

      throw new ApiError({
        kind: receivedFirstBusinessEvent ? 'stream_broken' : 'network',
        status: 0,
        code: receivedFirstBusinessEvent ? 'STREAM_INTERRUPTED' : 'NETWORK_ERROR',
        message: receivedFirstBusinessEvent
          ? '回答传输中断，未完成部分未采纳，请手动重新生成。'
          : '无法连接到咨询服务，请检查网络后重试。',
        requestId: body.request_id,
        retryable: true,
      });
    }
  }

  return finalizeMetrics();
}
