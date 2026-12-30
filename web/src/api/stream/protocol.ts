import { z } from 'zod';
import type { RawSseFrame } from './parseSse';

export const ProgressStageSchema = z.enum([
  'understanding',
  'retrieving',
  'fusing',
  'reranking',
  'checking_evidence',
  'composing',
]);

export const CitationSchema = z
  .object({
    id: z.string().min(1),
    revision_id: z.string().min(1),
    evidence_id: z.string().min(1),
    label: z.string().min(1),
  })
  .strict();

export const FactItemSchema = z
  .object({
    id: z.string().min(1),
    kind: z.enum(['reviewed_fact', 'inferred_analysis', 'condition_status', 'gap']),
    text: z.string().min(1),
    claim_ids: z.array(z.string()),
    citation_ids: z.array(z.string()),
    premise: z.string().nullable().optional(),
  })
  .strict();

export const ClarifyOptionSchema = z
  .object({
    label: z.string().min(1),
    value: z.union([z.string(), z.number(), z.boolean()]),
  })
  .strict();

export const ClarifyQuestionSchema = z
  .object({
    slot: z.string().min(1),
    prompt: z.string().min(1),
    options: z.array(ClarifyOptionSchema).min(1),
  })
  .strict();

export const NextContextSchema = z
  .object({
    facts: z.record(z.string(), z.unknown()),
    asked_slots: z.array(z.string()),
  })
  .strict();

export const ResultPayloadSchema = z
  .object({
    kind: z.enum(['answer', 'clarify', 'insufficient']),
    summary: z.string(),
    items: z.array(FactItemSchema),
    missing: z.array(z.string()),
    next_step: z.string(),
    citations: z.array(CitationSchema),
    degraded: z.array(z.string()),
    next_context: NextContextSchema,
    question: ClarifyQuestionSchema.nullable().optional(),
  })
  .strict();

export const ProgressDataSchema = z.object({ stage: ProgressStageSchema }).strict();
export const EvidenceDataSchema = z
  .object({ citation: CitationSchema, excerpt: z.string() })
  .strict();
export const FactDataSchema = z.object({ item: FactItemSchema }).strict();
export const DoneDataSchema = z.object({ status: z.literal('completed') }).strict();
export const ErrorDataSchema = z
  .object({
    code: z.string().min(1),
    message: z.string(),
    retryable: z.boolean(),
    discard_partial: z.boolean(),
  })
  .strict();

export type Citation = z.infer<typeof CitationSchema>;
export type FactItem = z.infer<typeof FactItemSchema>;
export type ClarifyQuestion = z.infer<typeof ClarifyQuestionSchema>;
export type NextContext = z.infer<typeof NextContextSchema>;
export type ResultPayload = z.infer<typeof ResultPayloadSchema>;
export type StreamErrorData = z.infer<typeof ErrorDataSchema>;
export type ProgressStage = z.infer<typeof ProgressStageSchema>;

export type ConsultStreamEvent =
  | { id: number; event: 'progress'; data: z.infer<typeof ProgressDataSchema> }
  | { id: number; event: 'evidence'; data: z.infer<typeof EvidenceDataSchema> }
  | { id: number; event: 'fact'; data: z.infer<typeof FactDataSchema> }
  | { id: number; event: 'result'; data: ResultPayload }
  | { id: number; event: 'done'; data: z.infer<typeof DoneDataSchema> }
  | { id: number; event: 'error'; data: StreamErrorData };

export class StreamProtocolError extends Error {
  readonly code: string;
  constructor(code: string, message: string) {
    super(message);
    this.name = 'StreamProtocolError';
    this.code = code;
  }
}

export type ValidationStepResult =
  | { status: 'accepted'; event: ConsultStreamEvent }
  | { status: 'duplicate' };

export interface StreamProtocolValidator {
  validate(frame: RawSseFrame): ValidationStepResult;
  assertCompletedOnEof(): void;
}

export function createStreamProtocolValidator(): StreamProtocolValidator {
  let expectedId = 1;
  const seenFrames = new Map<number, string>();
  const knownCitations = new Set<string>();
  let sawResult = false;
  let sawDone = false;
  let sawError = false;

  function validate(frame: RawSseFrame): ValidationStepResult {
    if (sawDone || sawError) {
      throw new StreamProtocolError('EVENT_AFTER_TERMINAL', '终帧之后收到额外事件。');
    }

    if (!frame.id || !/^[1-9]\d*$/.test(frame.id)) {
      throw new StreamProtocolError('INVALID_EVENT_ID', `无效的事件序号：${String(frame.id)}`);
    }
    const seqId = Number(frame.id);

    if (!frame.event) {
      throw new StreamProtocolError('MISSING_EVENT_NAME', '缺少具名事件类型。');
    }

    const fingerprint = `${frame.event}\n${frame.data}`;
    const existing = seenFrames.get(seqId);
    if (existing !== undefined) {
      if (existing === fingerprint) {
        return { status: 'duplicate' };
      }
      throw new StreamProtocolError('CONFLICTING_DUPLICATE_ID', `重复序号 ${seqId} 内容冲突。`);
    }

    if (seqId !== expectedId) {
      throw new StreamProtocolError(
        'SEQUENCE_GAP',
        `事件序号跳跃：期望 ${expectedId}，实际 ${seqId}。`,
      );
    }

    let parsedJson: unknown;
    try {
      parsedJson = JSON.parse(frame.data);
    } catch {
      throw new StreamProtocolError('INVALID_JSON', `事件 ${seqId} 的 JSON 解析失败。`);
    }

    let typedEvent: ConsultStreamEvent;

    switch (frame.event) {
      case 'progress': {
        if (sawResult) {
          throw new StreamProtocolError('INVALID_TRANSITION', 'result 之后不允许出现 progress。');
        }
        const r = ProgressDataSchema.safeParse(parsedJson);
        if (!r.success) {
          throw new StreamProtocolError('SCHEMA_INVALID', 'progress 载荷校验失败。');
        }
        typedEvent = { id: seqId, event: 'progress', data: r.data };
        break;
      }
      case 'evidence': {
        if (sawResult) {
          throw new StreamProtocolError('INVALID_TRANSITION', 'result 之后不允许出现 evidence。');
        }
        const r = EvidenceDataSchema.safeParse(parsedJson);
        if (!r.success) {
          throw new StreamProtocolError('SCHEMA_INVALID', 'evidence 载荷校验失败。');
        }
        knownCitations.add(r.data.citation.id);
        typedEvent = { id: seqId, event: 'evidence', data: r.data };
        break;
      }
      case 'fact': {
        if (sawResult) {
          throw new StreamProtocolError('INVALID_TRANSITION', 'result 之后不允许出现 fact。');
        }
        const r = FactDataSchema.safeParse(parsedJson);
        if (!r.success) {
          throw new StreamProtocolError('SCHEMA_INVALID', 'fact 载荷校验失败。');
        }
        for (const cid of r.data.item.citation_ids) {
          if (!knownCitations.has(cid)) {
            throw new StreamProtocolError(
              'DANGLING_CITATION',
              `fact 引用了尚未下发的出处 ${cid}。`,
            );
          }
        }
        typedEvent = { id: seqId, event: 'fact', data: r.data };
        break;
      }
      case 'result': {
        if (sawResult) {
          throw new StreamProtocolError('DUPLICATE_RESULT', '同一流中只允许出现一次 result。');
        }
        const r = ResultPayloadSchema.safeParse(parsedJson);
        if (!r.success) {
          throw new StreamProtocolError('SCHEMA_INVALID', 'result 载荷校验失败。');
        }
        // Validate every citation reference inside result items exists in result.citations
        const resCitIds = new Set(r.data.citations.map((c) => c.id));
        for (const it of r.data.items) {
          for (const cid of it.citation_ids) {
            if (!resCitIds.has(cid)) {
              throw new StreamProtocolError(
                'DANGLING_RESULT_CITATION',
                `result 条目引用了缺失的出处 ${cid}。`,
              );
            }
          }
        }
        sawResult = true;
        typedEvent = { id: seqId, event: 'result', data: r.data };
        break;
      }
      case 'done': {
        if (!sawResult) {
          throw new StreamProtocolError('DONE_WITHOUT_RESULT', '收到 done 但之前缺少 result。');
        }
        const r = DoneDataSchema.safeParse(parsedJson);
        if (!r.success) {
          throw new StreamProtocolError('SCHEMA_INVALID', 'done 载荷校验失败。');
        }
        sawDone = true;
        typedEvent = { id: seqId, event: 'done', data: r.data };
        break;
      }
      case 'error': {
        const r = ErrorDataSchema.safeParse(parsedJson);
        if (!r.success) {
          throw new StreamProtocolError('SCHEMA_INVALID', 'error 载荷校验失败。');
        }
        sawError = true;
        typedEvent = { id: seqId, event: 'error', data: r.data };
        break;
      }
      default:
        throw new StreamProtocolError('UNKNOWN_EVENT', `未知流事件类型：${frame.event}`);
    }

    seenFrames.set(seqId, fingerprint);
    expectedId = seqId + 1;
    return { status: 'accepted', event: typedEvent };
  }

  function assertCompletedOnEof(): void {
    if (!sawDone && !sawError) {
      throw new StreamProtocolError('PREMATURE_EOF', '流在未收到 done 终帧前意外断开。');
    }
  }

  return { validate, assertCompletedOnEof };
}
