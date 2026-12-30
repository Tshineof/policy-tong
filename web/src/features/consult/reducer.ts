import type {
  Citation,
  ConsultStreamEvent,
  FactItem,
  ProgressStage,
  ResultPayload,
} from '../../api/stream/protocol';

export type ConsultStatus =
  | 'idle'
  | 'submitting'
  | 'streaming'
  | 'clarifying'
  | 'answered'
  | 'insufficient'
  | 'failed'
  | 'cancelled';

export interface CommittedTurn {
  id: string;
  requestId: string;
  turn: number;
  userText: string;
  result: ResultPayload;
}

export interface StreamingDraft {
  requestId: string;
  turn: number;
  userText: string;
  stage: ProgressStage | null;
  citations: Citation[];
  excerpts: Record<string, string>;
  facts: FactItem[];
  pendingResult: ResultPayload | null;
}

export interface ConsultState {
  status: ConsultStatus;
  region: string;
  subject: 'self' | 'other';
  originalQuestion: string;
  facts: Record<string, unknown>;
  askedSlots: string[];
  turn: number;
  activeRequestId: string | null;
  activeAttemptNo: number;
  draft: StreamingDraft | null;
  messages: CommittedTurn[];
  error: {
    code: string;
    message: string;
    retryable: boolean;
    requestId: string;
  } | null;
  lastSubmittedPayload: {
    userText: string;
    question: string;
    reply: { slot: string | null; value?: string | number | boolean; text?: string } | null;
    turn: number;
  } | null;
}

export function createInitialConsultState(region: string = 'TEST_A'): ConsultState {
  return {
    status: 'idle',
    region,
    subject: 'self',
    originalQuestion: '',
    facts: {},
    askedSlots: [],
    turn: 0,
    activeRequestId: null,
    activeAttemptNo: 0,
    draft: null,
    messages: [],
    error: null,
    lastSubmittedPayload: null,
  };
}

export type ConsultAction =
  | { type: 'SET_REGION'; region: string }
  | { type: 'SWITCH_SUBJECT'; subject: 'self' | 'other' }
  | { type: 'NEW_CONSULTATION' }
  | {
      type: 'START_REQUEST';
      requestId: string;
      turn: number;
      originalQuestion: string;
      userText: string;
      reply: { slot: string | null; value?: string | number | boolean; text?: string } | null;
    }
  | { type: 'ATTEMPT_STARTED'; requestId: string; attemptNo: number }
  | { type: 'STREAM_EVENT'; requestId: string; attemptNo: number; event: ConsultStreamEvent }
  | {
      type: 'STREAM_FAILED';
      requestId: string;
      code: string;
      message: string;
      retryable: boolean;
      discardPartial?: boolean;
    }
  | { type: 'STREAM_CANCELLED'; requestId: string };

export function consultReducer(state: ConsultState, action: ConsultAction): ConsultState {
  switch (action.type) {
    case 'SET_REGION':
      return { ...state, region: action.region };

    case 'SWITCH_SUBJECT':
      // Section 6.3 & 6.4: switching subject clears temporary facts, asked_slots, messages, active request
      return {
        ...createInitialConsultState(state.region),
        subject: action.subject,
      };

    case 'NEW_CONSULTATION':
      return {
        ...createInitialConsultState(state.region),
        subject: state.subject,
      };

    case 'START_REQUEST':
      return {
        ...state,
        status: 'submitting',
        originalQuestion: action.originalQuestion,
        turn: action.turn,
        activeRequestId: action.requestId,
        activeAttemptNo: 1,
        error: null,
        draft: {
          requestId: action.requestId,
          turn: action.turn,
          userText: action.userText,
          stage: null,
          citations: [],
          excerpts: {},
          facts: [],
          pendingResult: null,
        },
        lastSubmittedPayload: {
          userText: action.userText,
          question: action.originalQuestion,
          reply: action.reply,
          turn: action.turn,
        },
      };

    case 'ATTEMPT_STARTED': {
      if (state.activeRequestId !== action.requestId) {
        return state;
      }
      return {
        ...state,
        activeAttemptNo: action.attemptNo,
        draft: state.draft
          ? {
              ...state.draft,
              stage: null,
              citations: [],
              excerpts: {},
              facts: [],
              pendingResult: null,
            }
          : null,
      };
    }

    case 'STREAM_EVENT': {
      // Strictly reject events from stale turns or stale attempts
      if (
        state.activeRequestId !== action.requestId ||
        state.activeAttemptNo !== action.attemptNo ||
        !state.draft
      ) {
        return state;
      }

      const ev = action.event;
      switch (ev.event) {
        case 'progress':
          return {
            ...state,
            status: 'streaming',
            draft: { ...state.draft, stage: ev.data.stage },
          };

        case 'evidence': {
          const exists = state.draft.citations.some((c) => c.id === ev.data.citation.id);
          const nextCitations = exists
            ? state.draft.citations
            : [...state.draft.citations, ev.data.citation];
          return {
            ...state,
            status: 'streaming',
            draft: {
              ...state.draft,
              citations: nextCitations,
              excerpts: {
                ...state.draft.excerpts,
                [ev.data.citation.id]: ev.data.excerpt,
              },
            },
          };
        }

        case 'fact': {
          const exists = state.draft.facts.some((f) => f.id === ev.data.item.id);
          const nextFacts = exists
            ? state.draft.facts.map((f) => (f.id === ev.data.item.id ? ev.data.item : f))
            : [...state.draft.facts, ev.data.item];
          return {
            ...state,
            status: 'streaming',
            draft: {
              ...state.draft,
              facts: nextFacts,
            },
          };
        }

        case 'result':
          // Stage final snapshot only; DO NOT commit next_context until valid `done` arrives (Section 7.2.1)
          return {
            ...state,
            status: 'streaming',
            draft: {
              ...state.draft,
              pendingResult: ev.data,
            },
          };

        case 'done': {
          if (!state.draft.pendingResult) {
            return {
              ...state,
              status: 'failed',
              activeRequestId: null,
              draft: null,
              error: {
                code: 'DONE_WITHOUT_RESULT',
                message: '流结束但未收到完整结论，请重新生成。',
                retryable: true,
                requestId: action.requestId,
              },
            };
          }
          const finalRes = state.draft.pendingResult;
          const nextStatus: ConsultStatus =
            finalRes.kind === 'clarify'
              ? 'clarifying'
              : finalRes.kind === 'insufficient'
                ? 'insufficient'
                : 'answered';

          const committed: CommittedTurn = {
            id: state.draft.requestId,
            requestId: state.draft.requestId,
            turn: state.draft.turn,
            userText: state.draft.userText,
            result: finalRes,
          };

          // Replace temporary content once, commit next_context cleanly
          return {
            ...state,
            status: nextStatus,
            facts: finalRes.next_context.facts,
            askedSlots: finalRes.next_context.asked_slots,
            activeRequestId: null,
            draft: null,
            error: null,
            messages: [...state.messages, committed],
          };
        }

        case 'error': {
          const discard = ev.data.discard_partial;
          return {
            ...state,
            status: 'failed',
            activeRequestId: null,
            draft: discard
              ? null
              : {
                  ...state.draft,
                  pendingResult: null,
                },
            error: {
              code: ev.data.code,
              message: ev.data.message,
              retryable: ev.data.retryable,
              requestId: action.requestId,
            },
          };
        }
      }
      return state;
    }

    case 'STREAM_FAILED': {
      if (state.activeRequestId !== action.requestId) {
        return state;
      }
      const discard = action.discardPartial ?? true;
      return {
        ...state,
        status: 'failed',
        activeRequestId: null,
        draft: discard
          ? null
          : state.draft
            ? { ...state.draft, pendingResult: null }
            : null,
        error: {
          code: action.code,
          message: action.message,
          retryable: action.retryable,
          requestId: action.requestId,
        },
      };
    }

    case 'STREAM_CANCELLED': {
      if (state.activeRequestId !== action.requestId) {
        return state;
      }
      return {
        ...state,
        status: 'cancelled',
        activeRequestId: null,
        draft: null,
        error: null,
      };
    }
  }
}
