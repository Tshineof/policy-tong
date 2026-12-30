import { useCallback, useEffect, useReducer, useRef } from 'react';
import { ApiError, createRequestId } from '../../api/common';
import {
  ConsultationRequestBody,
  runConsultationStream,
  StreamTimingMetrics,
} from '../../api/streamClient';
import { useReaderStore } from '../reader/readerStore';
import { consultReducer, createInitialConsultState } from './reducer';

export function useChatStream(initialRegion: string = 'TEST_A') {
  const [state, dispatch] = useReducer(consultReducer, initialRegion, createInitialConsultState);
  const stateRef = useRef(state);
  stateRef.current = state;

  const controllerRef = useRef<AbortController | null>(null);
  const activeReqRef = useRef<string | null>(null);
  const activeAttemptRef = useRef<number>(0);
  const lastMetricsRef = useRef<StreamTimingMetrics | null>(null);

  const clearReader = useReaderStore((s) => s.clearSelection);
  const autoOpenForAnswer = useReaderStore((s) => s.autoOpenForAnswer);
  const invalidateIfRemoved = useReaderStore((s) => s.invalidateIfRemoved);

  const abortActive = useCallback(() => {
    activeReqRef.current = null;
    activeAttemptRef.current = 0;
    if (controllerRef.current) {
      controllerRef.current.abort();
      controllerRef.current = null;
    }
  }, []);

  useEffect(() => {
    return () => {
      abortActive();
    };
  }, [abortActive]);

  const executeTurn = useCallback(
    async (params: {
      originalQuestion: string;
      userText: string;
      turn: number;
      facts: Record<string, unknown>;
      askedSlots: string[];
      reply: { slot: string | null; value?: string | number | boolean; text?: string } | null;
      region: string;
      subject: 'self' | 'other';
    }) => {
      abortActive();

      const requestId = createRequestId();
      const controller = new AbortController();
      controllerRef.current = controller;
      activeReqRef.current = requestId;
      activeAttemptRef.current = 1;

      dispatch({
        type: 'START_REQUEST',
        requestId,
        turn: params.turn,
        originalQuestion: params.originalQuestion,
        userText: params.userText,
        reply: params.reply,
      });

      const body: ConsultationRequestBody = {
        request_id: requestId,
        turn: params.turn,
        region: params.region,
        subject: params.subject,
        question: params.originalQuestion,
        facts: params.facts,
        asked_slots: params.askedSlots,
        reply: params.reply,
      };

      const isNarrow = typeof window !== 'undefined' && window.innerWidth < 1060;

      try {
        const metrics = await runConsultationStream({
          body,
          signal: controller.signal,
          onAttemptStart: (attemptNo) => {
            if (activeReqRef.current !== requestId) return;
            activeAttemptRef.current = attemptNo;
            dispatch({ type: 'ATTEMPT_STARTED', requestId, attemptNo });
          },
          onEvent: (event, attemptNo) => {
            if (activeReqRef.current !== requestId || activeAttemptRef.current !== attemptNo) {
              return;
            }
            dispatch({ type: 'STREAM_EVENT', requestId, attemptNo, event });

            if (event.event === 'evidence') {
              autoOpenForAnswer(
                {
                  answerId: requestId,
                  revisionId: event.data.citation.revision_id,
                  evidenceId: event.data.citation.evidence_id,
                  label: event.data.citation.label,
                },
                isNarrow,
              );
            } else if (event.event === 'error' && event.data.discard_partial) {
              clearReader();
            } else if (event.event === 'done') {
              const latest = stateRef.current;
              const finalCits = latest.draft?.pendingResult?.citations ?? [];
              const validIds = new Set(finalCits.map((c) => c.evidence_id));
              invalidateIfRemoved(requestId, validIds);
              if (finalCits.length > 0 && finalCits[0]) {
                autoOpenForAnswer(
                  {
                    answerId: requestId,
                    revisionId: finalCits[0].revision_id,
                    evidenceId: finalCits[0].evidence_id,
                    label: finalCits[0].label,
                  },
                  isNarrow,
                );
              }
            }
          },
        });
        lastMetricsRef.current = metrics;
      } catch (err: unknown) {
        if (activeReqRef.current !== requestId) {
          return;
        }
        if (err instanceof ApiError && err.kind === 'cancelled') {
          dispatch({ type: 'STREAM_CANCELLED', requestId });
          return;
        }
        const apiErr =
          err instanceof ApiError
            ? err
            : new ApiError({
                kind: 'network',
                status: 0,
                code: 'UNKNOWN_STREAM_ERROR',
                message: '咨询连接中断，请手动重新生成。',
                requestId,
                retryable: true,
              });
        // Keep verified citations on idle timeout; discard partial on protocol/EVIDENCE_CHANGED errors
        const discardPartial = apiErr.code !== 'IDLE_TIMEOUT';
        if (discardPartial) {
          clearReader();
        }
        dispatch({
          type: 'STREAM_FAILED',
          requestId,
          code: apiErr.code,
          message: apiErr.message,
          retryable: apiErr.retryable,
          discardPartial,
        });
      } finally {
        if (controllerRef.current === controller) {
          controllerRef.current = null;
        }
        if (activeReqRef.current === requestId) {
          activeReqRef.current = null;
        }
      }
    },
    [abortActive, autoOpenForAnswer, clearReader, invalidateIfRemoved],
  );

  const send = useCallback(
    (questionText: string) => {
      const trimmed = questionText.trim();
      if (!trimmed) return;
      const s = stateRef.current;
      // If we are in a clarifying/answered turn and user types a free-text follow-up/correction,
      // treat as reply if there's an existing originalQuestion and user explicitly replies,
      // otherwise start a new consultation turn 1 (or turn + 1).
      const isFollowUp =
        s.messages.length > 0 &&
        s.originalQuestion !== '' &&
        (s.status === 'clarifying' ||
          trimmed.includes('说错了') ||
          trimmed.includes('更正') ||
          trimmed.includes('已经结清') ||
          trimmed.includes('三期') ||
          trimmed.includes('两期'));

      if (isFollowUp) {
        void executeTurn({
          originalQuestion: s.originalQuestion,
          userText: trimmed,
          turn: s.turn + 1,
          facts: s.facts,
          askedSlots: s.askedSlots,
          reply: { slot: null, text: trimmed },
          region: s.region,
          subject: s.subject,
        });
      } else {
        clearReader();
        void executeTurn({
          originalQuestion: trimmed,
          userText: trimmed,
          turn: 1,
          facts: {},
          askedSlots: [],
          reply: null,
          region: s.region,
          subject: s.subject,
        });
      }
    },
    [clearReader, executeTurn],
  );

  const replyOption = useCallback(
    (slot: string, value: string | number | boolean, label: string) => {
      const s = stateRef.current;
      if (!s.originalQuestion) return;
      void executeTurn({
        originalQuestion: s.originalQuestion,
        userText: label,
        turn: s.turn + 1,
        facts: s.facts,
        askedSlots: s.askedSlots,
        reply: { slot, value },
        region: s.region,
        subject: s.subject,
      });
    },
    [executeTurn],
  );

  const stop = useCallback(() => {
    const reqId = activeReqRef.current;
    abortActive();
    if (reqId) {
      dispatch({ type: 'STREAM_CANCELLED', requestId: reqId });
    }
  }, [abortActive]);

  const regenerate = useCallback(() => {
    const s = stateRef.current;
    if (!s.lastSubmittedPayload) return;
    void executeTurn({
      originalQuestion: s.lastSubmittedPayload.question,
      userText: s.lastSubmittedPayload.userText,
      turn: s.lastSubmittedPayload.turn,
      facts: s.facts,
      askedSlots: s.askedSlots,
      reply: s.lastSubmittedPayload.reply,
      region: s.region,
      subject: s.subject,
    });
  }, [executeTurn]);

  const newConsultation = useCallback(() => {
    abortActive();
    clearReader();
    dispatch({ type: 'NEW_CONSULTATION' });
  }, [abortActive, clearReader]);

  const switchSubject = useCallback(
    (subject: 'self' | 'other') => {
      abortActive();
      clearReader();
      dispatch({ type: 'SWITCH_SUBJECT', subject });
    },
    [abortActive, clearReader],
  );

  const setRegion = useCallback((region: string) => {
    dispatch({ type: 'SET_REGION', region });
  }, []);

  return {
    state,
    send,
    replyOption,
    stop,
    regenerate,
    newConsultation,
    switchSubject,
    setRegion,
    lastMetricsRef,
  };
}
