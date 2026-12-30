export type ApiErrorKind =
  | 'http'
  | 'network'
  | 'timeout'
  | 'cancelled'
  | 'stream_broken'
  | 'protocol';

export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number;
  readonly code: string;
  readonly requestId: string;
  readonly retryable: boolean;
  readonly fields?: unknown;

  constructor(params: {
    kind: ApiErrorKind;
    status: number;
    code: string;
    message: string;
    requestId: string;
    retryable: boolean;
    fields?: unknown;
  }) {
    super(params.message);
    this.name = 'ApiError';
    this.kind = params.kind;
    this.status = params.status;
    this.code = params.code;
    this.requestId = params.requestId;
    this.retryable = params.retryable;
    this.fields = params.fields;
  }
}

export const API_PREFIX = '/api/v1';

export function buildApiUrl(path: string): string {
  if (path.startsWith('http://') || path.startsWith('https://')) {
    throw new Error('Only same-origin API paths are allowed.');
  }
  const normalized = path.startsWith('/') ? path : `/${path}`;
  return normalized.startsWith(API_PREFIX) ? normalized : `${API_PREFIX}${normalized}`;
}

export function createRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  // Fallback RFC4122 v4 UUID
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

let currentCsrfToken: string | null = null;
let onUnauthorizedHandler: (() => void) | null = null;

export function setCsrfToken(token: string | null): void {
  currentCsrfToken = token;
}

export function getCsrfToken(): string | null {
  return currentCsrfToken;
}

export function setOnUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorizedHandler = handler;
}

export function notifyUnauthorized(): void {
  currentCsrfToken = null;
  onUnauthorizedHandler?.();
}

export function redactSensitiveForLog(value: string): string {
  return value
    .replace(/\b[1-9]\d{5}(?:19|20)\d{2}\d{4}\d{3}[\dXx]\b/g, '[ID_REDACTED]')
    .replace(/\b\d{16,19}\b/g, '[CARD_REDACTED]')
    .replace(/\b1[3-9]\d{9}\b/g, '[PHONE_REDACTED]');
}

export function parseBackendErrorBody(
  body: unknown,
  status: number,
  fallbackRequestId: string,
): ApiError {
  if (body && typeof body === 'object') {
    const rec = body as Record<string, unknown>;
    return new ApiError({
      kind: 'http',
      status,
      code: typeof rec.code === 'string' ? rec.code : `HTTP_${status}`,
      message: typeof rec.message === 'string' ? rec.message : `请求失败（HTTP ${status}）`,
      requestId: typeof rec.request_id === 'string' ? rec.request_id : fallbackRequestId,
      retryable: typeof rec.retryable === 'boolean' ? rec.retryable : status >= 500,
      fields: rec.fields,
    });
  }
  return new ApiError({
    kind: 'http',
    status,
    code: `HTTP_${status}`,
    message: `请求失败（HTTP ${status}）`,
    requestId: fallbackRequestId,
    retryable: status >= 500,
  });
}
