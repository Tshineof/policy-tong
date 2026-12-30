import { createParser } from 'eventsource-parser';
import { describe, expect, it } from 'vitest';
import {
  createSseParser,
  DEFAULT_MAX_FRAME_BYTES,
  RawSseFrame,
  SseFrameLimitError,
} from '../../src/api/stream/parseSse';

function parseReference(fullText: string): RawSseFrame[] {
  const results: RawSseFrame[] = [];
  const ref = createParser({
    onEvent(ev) {
      results.push({
        id: ev.id ?? null,
        event: ev.event ?? null,
        data: ev.data,
      });
    },
  });
  ref.feed(fullText);
  return results;
}

describe('E14: Hand-written incremental SSE parser', () => {
  const sampleStream =
    ': heartbeat comment\r\n' +
    'id: 1\r\n' +
    'event: progress\r\n' +
    'data: {"stage":"retrieving"}\r\n' +
    '\r\n' +
    ': second ping\r' +
    'id: 2\r' +
    'event: evidence\r' +
    'data: {"citation":{"id":"c1","revision_id":"r1","evidence_id":"e1","label":"物业费·第1段"},\r' +
    'data: "excerpt":"甲区物业费事项仅受理家庭名下的甲区自住住房😀"}\r' +
    '\r' +
    'id: 3\n' +
    'event: done\n' +
    'data: {"status":"completed"}\n\n';

  it('matches eventsource-parser across every single byte split position with UTF-8 multi-byte chars', async () => {
    const expected = parseReference(sampleStream);
    expect(expected.length).toBe(3);

    const encoded = new TextEncoder().encode(sampleStream);

    // Test splitting at every single byte boundary (including inside 3-byte Chinese & 4-byte emoji)
    for (let splitAt = 1; splitAt < encoded.length; splitAt++) {
      const parser = createSseParser();
      const decoder = new TextDecoder('utf-8');
      const frames: RawSseFrame[] = [];

      const part1 = decoder.decode(encoded.slice(0, splitAt), { stream: true });
      const part2 = decoder.decode(encoded.slice(splitAt), { stream: false });
      frames.push(...parser.feed(part1));
      frames.push(...parser.feed(part2));
      parser.finish();

      expect(frames).toEqual(expected);
    }

    // Also test 1-byte-at-a-time streaming
    const byteParser = createSseParser();
    const decoder = new TextDecoder('utf-8');
    const singleByteFrames: RawSseFrame[] = [];
    for (let i = 0; i < encoded.length; i++) {
      const chunk = decoder.decode(encoded.slice(i, i + 1), { stream: i < encoded.length - 1 });
      if (chunk) {
        singleByteFrames.push(...byteParser.feed(chunk));
      }
    }
    byteParser.finish();
    expect(singleByteFrames).toEqual(expected);
  });

  it('discards unterminated trailing done frame without ending empty line', () => {
    const truncated =
      'id: 1\nevent: progress\ndata: {"stage":"retrieving"}\n\n' +
      'id: 2\nevent: done\ndata: {"status":"completed"}\n'; // missing final empty line

    const parser = createSseParser();
    const frames = parser.feed(truncated);
    parser.finish();

    expect(frames).toHaveLength(1);
    expect(frames[0]?.event).toBe('progress');
  });

  it('handles split CRLF across chunk boundaries as a single newline', () => {
    const parser = createSseParser();
    const f1 = parser.feed('id: 1\r');
    const f2 = parser.feed('\nevent: progress\r');
    const f3 = parser.feed('\ndata: {"stage":"retrieving"}\r');
    const f4 = parser.feed('\n\r');
    const f5 = parser.feed('\n');
    expect([...f1, ...f2, ...f3, ...f4, ...f5]).toEqual([
      { id: '1', event: 'progress', data: '{"stage":"retrieving"}' },
    ]);
  });

  it('rejects frames exceeding 256 KiB including buffered line without blank line', () => {
    const parser = createSseParser(DEFAULT_MAX_FRAME_BYTES);
    const huge = 'data: ' + 'a'.repeat(DEFAULT_MAX_FRAME_BYTES + 100);
    expect(() => parser.feed(huge)).toThrow(SseFrameLimitError);
  });
});
