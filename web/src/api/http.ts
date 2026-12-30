import axios, { AxiosError, AxiosRequestConfig, AxiosResponse } from 'axios';
import {
  API_PREFIX,
  ApiError,
  createRequestId,
  getCsrfToken,
  notifyUnauthorized,
  parseBackendErrorBody,
} from './common';

export interface WithEtag<T> {
  data: T;
  etag: string | null;
  requestId: string;
}

export const httpClient = axios.create({
  baseURL: API_PREFIX,
  withCredentials: true,
  timeout: 30_000,
  headers: {
    Accept: 'application/json',
  },
});

httpClient.interceptors.request.use((config) => {
  const reqId =
    (config.headers?.['X-Request-ID'] as string | undefined) || createRequestId();
  config.headers.set('X-Request-ID', reqId);

  const method = (config.method ?? 'get').toUpperCase();
  if (['POST', 'PATCH', 'PUT', 'DELETE'].includes(method)) {
    const csrf = getCsrfToken();
    if (csrf && !config.headers.get('X-CSRF-Token')) {
      config.headers.set('X-CSRF-Token', csrf);
    }
    const url = config.url ?? '';
    if (url.startsWith('/admin/') && !config.headers.get('Idempotency-Key')) {
      config.headers.set('Idempotency-Key', createRequestId());
    }
  }
  return config;
});

httpClient.interceptors.response.use(
  (response) => response,
  (error: unknown) => {
    if (axios.isCancel(error)) {
      return Promise.reject(
        new ApiError({
          kind: 'cancelled',
          status: 0,
          code: 'REQUEST_CANCELLED',
          message: '请求已取消。',
          requestId: 'cancelled',
          retryable: false,
        }),
      );
    }
    if (error instanceof AxiosError) {
      const reqId =
        (error.response?.headers?.['x-request-id'] as string | undefined) ||
        (error.config?.headers?.['X-Request-ID'] as string | undefined) ||
        'unknown';
      if (error.response) {
        if (error.response.status === 401) {
          notifyUnauthorized();
        }
        return Promise.reject(
          parseBackendErrorBody(error.response.data, error.response.status, reqId),
        );
      }
      const isTimeout = error.code === 'ECONNABORTED';
      return Promise.reject(
        new ApiError({
          kind: isTimeout ? 'timeout' : 'network',
          status: 0,
          code: isTimeout ? 'REQUEST_TIMEOUT' : 'NETWORK_ERROR',
          message: isTimeout ? '请求超时，请稍后重试。' : '网络连接失败，请检查服务是否可用。',
          requestId: reqId,
          retryable: true,
        }),
      );
    }
    return Promise.reject(
      new ApiError({
        kind: 'network',
        status: 0,
        code: 'UNKNOWN_ERROR',
        message: '发生未知请求错误。',
        requestId: 'unknown',
        retryable: false,
      }),
    );
  },
);

export async function requestWithEtag<T>(config: AxiosRequestConfig): Promise<WithEtag<T>> {
  const res: AxiosResponse<T> = await httpClient.request<T>(config);
  const etag = (res.headers['etag'] as string | undefined) ?? null;
  const requestId = (res.headers['x-request-id'] as string | undefined) ?? '';
  return { data: res.data, etag, requestId };
}
