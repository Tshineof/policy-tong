/**
 * Hand-written incremental SSE parser per TECH_SPEC 7.2.1.
 * - Zero runtime dependency on third-party SSE parsers.
 * - Handles CR, LF, CRLF including split CR+LF across chunk boundaries.
 * - Concatenates multi-line `data:` with `\n`, ignores comment lines (`:`).
 * - Dispatches ONLY on empty line; discards unterminated trailing frames on EOF.
 * - Enforces per-frame byte budget (default 256 KiB).
 * - Does NOT auto-reconnect on `retry:` field.
 */

export interface RawSseFrame {
  id: string | null;
  event: string | null;
  data: string;
}

export class SseFrameLimitError extends Error {
  readonly code = 'FRAME_TOO_LARGE';
  constructor(limitBytes: number) {
    super(`SSE 单帧大小超过上限（${limitBytes} 字节）`);
    this.name = 'SseFrameLimitError';
  }
}

export const DEFAULT_MAX_FRAME_BYTES = 256 * 1024;

export interface SseParser {
  feed(chunk: string): RawSseFrame[];
  finish(): void;
}

export function createSseParser(maxFrameBytes: number = DEFAULT_MAX_FRAME_BYTES): SseParser {
  let lineBuffer = '';
  let pendingCR = false;

  let currentId: string | null = null;
  let currentEvent: string | null = null;
  let dataLines: string[] = [];
  let hasField = false;
  let frameBytes = 0;

  const encoder = new TextEncoder();

  function resetFrame(): void {
    currentId = null;
    currentEvent = null;
    dataLines = [];
    hasField = false;
    frameBytes = 0;
  }

  function processLine(line: string, out: RawSseFrame[]): void {
    if (line === '') {
      if (hasField && dataLines.length > 0) {
        out.push({
          id: currentId,
          event: currentEvent,
          data: dataLines.join('\n'),
        });
      }
      resetFrame();
      return;
    }

    // Comment line (heartbeat) - ignored, does not start a business frame
    if (line.startsWith(':')) {
      return;
    }

    const colonIdx = line.indexOf(':');
    let field: string;
    let value: string;
    if (colonIdx === -1) {
      field = line;
      value = '';
    } else {
      field = line.slice(0, colonIdx);
      value = line.slice(colonIdx + 1);
      if (value.startsWith(' ')) {
        value = value.slice(1);
      }
    }

    hasField = true;
    if (field === 'id') {
      if (!value.includes('\0')) {
        currentId = value;
      }
    } else if (field === 'event') {
      currentEvent = value;
    } else if (field === 'data') {
      dataLines.push(value);
    }
    // `retry` and unknown fields are intentionally ignored (no auto-reconnect)
  }

  function feed(chunk: string): RawSseFrame[] {
    if (!chunk) return [];
    const out: RawSseFrame[] = [];

    let i = 0;
    const len = chunk.length;

    // Handle BOM at very start if present
    if (pendingCR) {
      pendingCR = false;
      if (chunk.charCodeAt(0) === 10) {
        // Complete split CRLF without emitting an extra blank line
        i = 1;
      }
    }

    let lineStart = i;
    while (i < len) {
      const code = chunk.charCodeAt(i);
      if (code === 13 || code === 10) {
        const segment = chunk.slice(lineStart, i);
        const fullLine = lineBuffer + segment;
        lineBuffer = '';

        // Track accumulated frame size including line content
        if (fullLine !== '' && !fullLine.startsWith(':')) {
          frameBytes += encoder.encode(fullLine).byteLength + 1;
          if (frameBytes > maxFrameBytes) {
            resetFrame();
            throw new SseFrameLimitError(maxFrameBytes);
          }
        }

        processLine(fullLine, out);

        if (code === 13) {
          if (i + 1 < len && chunk.charCodeAt(i + 1) === 10) {
            i += 2;
          } else if (i + 1 === len) {
            pendingCR = true;
            i += 1;
          } else {
            i += 1;
          }
        } else {
          i += 1;
        }
        lineStart = i;
      } else {
        i += 1;
      }
    }

    if (lineStart < len) {
      const tail = chunk.slice(lineStart);
      lineBuffer += tail;
      const pendingBytes = frameBytes + encoder.encode(lineBuffer).byteLength;
      if (pendingBytes > maxFrameBytes) {
        lineBuffer = '';
        resetFrame();
        throw new SseFrameLimitError(maxFrameBytes);
      }
    }

    return out;
  }

  function finish(): void {
    // Unterminated trailing frame (without ending blank line) MUST be discarded per spec
    lineBuffer = '';
    pendingCR = false;
    resetFrame();
  }

  return { feed, finish };
}
