import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { lazy, Suspense, useEffect } from 'react';
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import { ApiError, setOnUnauthorizedHandler } from './api/common';
import { ConsultPage } from './features/consult/ConsultPage';

// Lazy-loaded feature routes for code-splitting (Section 8)
const PoliciesPage = lazy(() =>
  import('./features/policies/PoliciesPage').then((m) => ({ default: m.PoliciesPage })),
);
const PolicyDetailPage = lazy(() =>
  import('./features/policies/PolicyDetailPage').then((m) => ({ default: m.PolicyDetailPage })),
);
const AdminLoginPage = lazy(() =>
  import('./features/review/AdminLoginPage').then((m) => ({ default: m.AdminLoginPage })),
);
const AdminReviewsPage = lazy(() =>
  import('./features/review/AdminReviewsPage').then((m) => ({ default: m.AdminReviewsPage })),
);
const AdminRevisionDetailPage = lazy(() =>
  import('./features/review/AdminRevisionDetailPage').then((m) => ({
    default: m.AdminRevisionDetailPage,
  })),
);

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: true,
      retry: (failureCount, error) => {
        if (error instanceof ApiError) {
          if (
            error.kind === 'cancelled' ||
            [400, 401, 403, 404, 409, 410, 412, 413, 415, 422].includes(error.status)
          ) {
            return false;
          }
        }
        return failureCount < 1;
      },
    },
    mutations: {
      retry: false,
    },
  },
});

export function App() {
  useEffect(() => {
    setOnUnauthorizedHandler(() => {
      queryClient.removeQueries({ queryKey: ['admin-sources'] });
      queryClient.removeQueries({ queryKey: ['admin-revisions'] });
      queryClient.removeQueries({ queryKey: ['admin-revision'] });
      queryClient.setQueryData(['session'], {
        authenticated: false,
        user: null,
        csrf_token: null,
      });
    });
    return () => setOnUnauthorizedHandler(null);
  }, []);

  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <Suspense fallback={<div style={{ padding: 32, textAlign: 'center' }}>加载中…</div>}>
          <Routes>
            <Route path="/" element={<ConsultPage />} />
            <Route path="/policies" element={<PoliciesPage />} />
            <Route path="/policies/:id" element={<PolicyDetailPage mode="policy" />} />
            <Route
              path="/publications/:revisionId"
              element={<PolicyDetailPage mode="revision" />}
            />
            <Route path="/admin/login" element={<AdminLoginPage />} />
            <Route path="/admin/reviews" element={<AdminReviewsPage />} />
            <Route path="/admin/reviews/:id" element={<AdminRevisionDetailPage />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </Suspense>
      </BrowserRouter>
    </QueryClientProvider>
  );
}
