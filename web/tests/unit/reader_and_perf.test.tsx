import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Profiler } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import * as services from '../../src/api/services';
import type { ConsultStreamEvent, ResultPayload } from '../../src/api/stream/protocol';
import { consultReducer, createInitialConsultState } from '../../src/features/consult/reducer';
import { EvidenceReader } from '../../src/features/reader/EvidenceReader';
import { useReaderStore } from '../../src/features/reader/readerStore';

describe('E06, E08, E12, E24: Reader race cancellation, narrow drawer, subject isolation, and 200-event replay', () => {
  beforeEach(() => {
    useReaderStore.getState().clearSelection();
    vi.restoreAllMocks();
  });

  it('E06: rapid click A -> B cancels A fetch and displays B even if A resolves last', async () => {
    let resolveA!: (val: services.EvidenceDetail) => void;
    let abortedA = false;

    vi.spyOn(services, 'fetchPublicEvidence').mockImplementation(
      (revId, evId, signal) =>
        new Promise((resolve, reject) => {
          if (evId === 'ev-A') {
            signal?.addEventListener('abort', () => {
              abortedA = true;
              reject(new DOMException('Aborted', 'AbortError'));
            });
            resolveA = resolve;
          } else {
            resolve({
              revision_id: revId,
              evidence_id: evId,
              source_title: '测试政策 B',
              publisher: '模拟中心',
              origin_url: 'https://gjj.hainan.gov.cn/b',
              page: 1,
              section: '正文',
              paragraph: 2,
              before: '前文：',
              match: '命中句 B（含😀表情）',
              after: '后文。',
              effect: 'current',
              valid_from: '2030-01-01',
              valid_until_exclusive: null,
            });
          }
        }),
    );

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <EvidenceReader isNarrow={false} />
      </QueryClientProvider>,
    );

    act(() => {
      useReaderStore.getState().selectEvidence({
        answerId: 'ans1',
        revisionId: 'rev1',
        evidenceId: 'ev-A',
        label: '依据 A',
      });
    });

    // Immediately switch to B before A resolves
    act(() => {
      useReaderStore.getState().selectEvidence({
        answerId: 'ans1',
        revisionId: 'rev1',
        evidenceId: 'ev-B',
        label: '依据 B',
      });
    });

    await waitFor(() => {
      expect(screen.getByTestId('evidence-highlight')).toHaveTextContent('命中句 B（含😀表情）');
    });

    // Even if A tries to resolve late, A was aborted and B remains shown
    expect(abortedA).toBe(true);
    if (resolveA) {
      resolveA({
        revision_id: 'rev1',
        evidence_id: 'ev-A',
        source_title: '测试政策 A',
        publisher: null,
        origin_url: 'https://gjj.hainan.gov.cn/a',
        page: 1,
        section: '正文',
        paragraph: 1,
        before: '',
        match: '旧命中 A',
        after: '',
        effect: 'current',
        valid_from: null,
        valid_until_exclusive: null,
      });
    }
    expect(screen.getByTestId('evidence-highlight')).toHaveTextContent('命中句 B（含😀表情）');
  });

  it('E08: narrow screen (<1060px) opens drawer on click and closes on Esc', async () => {
    vi.spyOn(services, 'fetchPublicEvidence').mockResolvedValue({
      revision_id: 'rev1',
      evidence_id: 'ev-1',
      source_title: '窄屏测试政策',
      publisher: '模拟中心',
      origin_url: 'https://gjj.hainan.gov.cn/narrow',
      page: 1,
      section: '正文',
      paragraph: 1,
      before: '',
      match: '窄屏高亮文本',
      after: '',
      effect: 'current',
      valid_from: '2030-01-01',
      valid_until_exclusive: null,
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <EvidenceReader isNarrow={true} />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // Auto-open on narrow screen should NOT pop drawer automatically
    act(() => {
      useReaderStore.getState().autoOpenForAnswer(
        { answerId: 'a1', revisionId: 'rev1', evidenceId: 'ev-1', label: '第1段' },
        true,
      );
    });
    expect(screen.queryByTestId('evidence-drawer')).not.toBeInTheDocument();

    // Explicit click opens drawer
    act(() => {
      useReaderStore.getState().selectEvidence(
        { answerId: 'a1', revisionId: 'rev1', evidenceId: 'ev-1', label: '第1段' },
        { openDrawer: true },
      );
    });
    await waitFor(() => {
      expect(screen.getByTestId('evidence-drawer')).toBeInTheDocument();
      expect(screen.getByTestId('evidence-highlight')).toHaveTextContent('窄屏高亮文本');
    });

    // Esc closes drawer
    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByTestId('evidence-drawer')).not.toBeInTheDocument();
    });
  });

  it('E12: mid-stream EVIDENCE_CHANGED or subject switch clears temporary facts and pending snapshot', () => {
    let st = createInitialConsultState('TEST_A');
    st = consultReducer(st, {
      type: 'START_REQUEST',
      requestId: 'req-1',
      turn: 1,
      originalQuestion: '甲区物管费在哪办？',
      userText: '甲区物管费在哪办？',
      reply: null,
    });
    st = consultReducer(st, {
      type: 'STREAM_EVENT',
      requestId: 'req-1',
      attemptNo: 1,
      event: {
        id: 1,
        event: 'evidence',
        data: {
          citation: { id: 'c1', revision_id: 'r1', evidence_id: 'e1', label: '第4段' },
          excerpt: '演示入口 A',
        },
      },
    });
    st = consultReducer(st, {
      type: 'STREAM_EVENT',
      requestId: 'req-1',
      attemptNo: 1,
      event: {
        id: 2,
        event: 'fact',
        data: {
          item: {
            id: 'f1',
            kind: 'reviewed_fact',
            text: '甲区物业费事项通过演示入口 A 办理。',
            claim_ids: ['cl1'],
            citation_ids: ['c1'],
          },
        },
      },
    });
    expect(st.draft?.facts).toHaveLength(1);

    // Mid-stream withdrawal -> EVIDENCE_CHANGED with discard_partial=true
    const afterErr = consultReducer(st, {
      type: 'STREAM_EVENT',
      requestId: 'req-1',
      attemptNo: 1,
      event: {
        id: 3,
        event: 'error',
        data: {
          code: 'EVIDENCE_CHANGED',
          message: '政策版本已撤回',
          retryable: true,
          discard_partial: true,
        },
      },
    });
    expect(afterErr.status).toBe('failed');
    expect(afterErr.draft).toBeNull();
    expect(afterErr.messages).toHaveLength(0);

    // Subject switch mid-stream -> clears facts & blocks late events from old turn
    let afterSwitch = consultReducer(st, { type: 'SWITCH_SUBJECT', subject: 'other' });
    expect(afterSwitch.status).toBe('idle');
    expect(afterSwitch.draft).toBeNull();
    expect(afterSwitch.facts).toEqual({});
    // Late event from old req-1 must be ignored
    afterSwitch = consultReducer(afterSwitch, {
      type: 'STREAM_EVENT',
      requestId: 'req-1',
      attemptNo: 1,
      event: { id: 3, event: 'done', data: { status: 'completed' } },
    });
    expect(afterSwitch.messages).toHaveLength(0);
  });

  it('E24: replays 200 valid SSE events without duplicates, stale overwrites, or lost final snapshot', () => {
    let st = createInitialConsultState('TEST_A');
    st = consultReducer(st, {
      type: 'START_REQUEST',
      requestId: 'req-200',
      turn: 1,
      originalQuestion: '高频事件回放测试',
      userText: '高频事件回放测试',
      reply: null,
    });

    const events: ConsultStreamEvent[] = [];
    events.push({
      id: 1,
      event: 'evidence',
      data: {
        citation: { id: 'c1', revision_id: 'r1', evidence_id: 'e1', label: '第1段' },
        excerpt: '原文摘要',
      },
    });
    // 197 rapid progress + fact updates
    for (let i = 2; i <= 198; i++) {
      if (i % 2 === 0) {
        events.push({ id: i, event: 'progress', data: { stage: 'checking_evidence' } });
      } else {
        events.push({
          id: i,
          event: 'fact',
          data: {
            item: {
              id: `f_${i % 10}`,
              kind: 'reviewed_fact',
              text: `已核验条款更新 #${i}`,
              claim_ids: [`cl_${i % 10}`],
              citation_ids: ['c1'],
            },
          },
        });
      }
    }
    const finalSnapshot: ResultPayload = {
      kind: 'answer',
      summary: '200 帧回放最终一致快照',
      items: [
        {
          id: 'f_final',
          kind: 'reviewed_fact',
          text: '最终核验事实',
          claim_ids: ['cl_final'],
          citation_ids: ['c1'],
        },
      ],
      missing: [],
      next_step: '核对原文',
      citations: [{ id: 'c1', revision_id: 'r1', evidence_id: 'e1', label: '第1段' }],
      degraded: [],
      next_context: { facts: { matter: 'property_fee' }, asked_slots: [] },
    };
    events.push({ id: 199, event: 'result', data: finalSnapshot });
    events.push({ id: 200, event: 'done', data: { status: 'completed' } });

    expect(events).toHaveLength(200);

    let commitCount = 0;
    let maxDurationMs = 0;
    const onRender = (_id: string, _phase: string, actualDuration: number) => {
      commitCount += 1;
      if (actualDuration > maxDurationMs) maxDurationMs = actualDuration;
    };

    const t0 = performance.now();
    for (const ev of events) {
      st = consultReducer(st, {
        type: 'STREAM_EVENT',
        requestId: 'req-200',
        attemptNo: 1,
        event: ev,
      });
    }
    const reducerMs = performance.now() - t0;

    // Render final state under React Profiler to verify commit instrumentation
    render(
      <Profiler id="e24-replay" onRender={onRender}>
        <div data-testid="e24-summary">{st.messages[0]?.result.summary}</div>
      </Profiler>,
    );

    expect(st.status).toBe('answered');
    expect(st.messages).toHaveLength(1);
    expect(st.messages[0]?.result).toEqual(finalSnapshot);
    expect(st.facts).toEqual({ matter: 'property_fee' });
    expect(screen.getByTestId('e24-summary')).toHaveTextContent('200 帧回放最终一致快照');
    expect(commitCount).toBeGreaterThanOrEqual(1);
    expect(reducerMs).toBeLessThan(500);
  });
});
