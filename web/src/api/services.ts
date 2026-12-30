import { setCsrfToken } from './common';
import { httpClient, requestWithEtag, WithEtag } from './http';

export interface MetaInfo {
  demo_mode: boolean;
  demo_banner_text: string;
  provider_mode: string;
  as_of_date: string;
  regions: Array<{ code: string; label: string }>;
  matters: Array<{ code: string; label: string }>;
}

export interface SessionInfo {
  authenticated: boolean;
  user: { id: string; login: string; role: string } | null;
  csrf_token: string | null;
  expires_at?: string;
}

export interface PublicPolicySummary {
  policy_id: string;
  revision_id: string;
  rev_no: number;
  title: string;
  issuer: string | null;
  doc_no: string | null;
  region_code: string;
  matter_code: string;
  summary: string | null;
  issued_on: string | null;
  valid_from: string | null;
  valid_until_exclusive: string | null;
  repealed_on: string | null;
  state: string;
  effect: string;
  published_at: string | null;
}

export interface PublicPolicyDetail extends PublicPolicySummary {
  superseded_by: string | null;
  claims: Array<{
    claim_id: string;
    slot: string;
    subject: string;
    scope: string;
    text: string;
    kind: string;
    group_id: string;
    inference_premise: string | null;
    evidence: Array<{
      evidence_id: string;
      segment_id: string;
      page: number | null;
      section: string | null;
      paragraph: number | null;
      quote: string;
      relation: string;
    }>;
  }>;
  sources: Array<{
    source_id: string;
    title: string | null;
    publisher: string | null;
    origin_url: string;
    purpose: string;
    fetched_at: string;
  }>;
  revisions?: Array<{
    revision_id: string;
    rev_no: number;
    effect: string;
    valid_from: string | null;
    valid_until_exclusive: string | null;
  }>;
}

export interface EvidenceDetail {
  revision_id: string;
  evidence_id: string;
  source_title: string;
  publisher: string | null;
  origin_url: string;
  page: number | null;
  section: string | null;
  paragraph: number | null;
  before: string;
  match: string;
  after: string;
  effect: string;
  valid_from: string | null;
  valid_until_exclusive: string | null;
}

export interface AdminSourceSummary {
  source_id: string;
  title: string | null;
  publisher: string | null;
  origin_url: string;
  media_type: string;
  region_code: string;
  matter_code: string;
  verification: string;
  parser_status: string;
  sha256: string;
  notes: string | null;
  fetched_at: string;
}

export interface AdminSourceDetail extends AdminSourceSummary {
  verified_by: string | null;
  verified_at: string | null;
  segments: Array<{
    segment_id: string;
    ordinal: number;
    page: number | null;
    section: string | null;
    paragraph: number | null;
    text: string;
  }>;
}

export interface AdminJobStatus {
  job_id: string;
  type: string;
  status: string;
  stage: string;
  attempt: number;
  failed_branches: string[];
  reason: string | null;
  retryable: boolean;
  source_id: string | null;
  revision_id: string | null;
  updated_at: string;
}

export interface AdminRevisionListItem {
  revision_id: string;
  policy_id: string;
  rev_no: number;
  title: string;
  region_code: string;
  matter_code: string;
  state: string;
  effect: string;
  lock_version: number;
  valid_from: string | null;
  updated_at: string;
}

export interface AdminClaimDetail {
  claim_id: string;
  slot: string;
  subject: string;
  scope: string;
  text: string;
  kind: string;
  critical: boolean;
  risk: string;
  content_hash: string;
  decision: string;
  group_id: string;
  inference_premise: string | null;
  missing_info: string | null;
  counterexample: string | null;
  can_batch: boolean;
  block_reasons: string[];
  evidence: Array<{
    evidence_id: string;
    segment_id: string;
    source_id: string;
    page: number | null;
    section: string | null;
    paragraph: number | null;
    start_cp: number;
    end_cp: number;
    quote: string;
    relation: string;
  }>;
  model_findings: Array<{
    finding_id: string;
    branch: string;
    stage: string;
    verdict: string;
    reason_summary: string;
    evidence_ids: string[];
    missing_slots: string[];
  }>;
}

export interface AdminRevisionDetail {
  revision_id: string;
  policy_id: string;
  rev_no: number;
  previous_id: string | null;
  title: string;
  issuer: string | null;
  doc_no: string | null;
  region_code: string;
  matter_code: string;
  state: string;
  effect: string;
  summary: string | null;
  issued_on: string | null;
  valid_from: string | null;
  valid_until_exclusive: string | null;
  repealed_on: string | null;
  validity_verified: boolean;
  date_notes: string | null;
  lock_version: number;
  published_at: string | null;
  withdrawn_at: string | null;
  withdrawn_reason: string | null;
  coverage_gaps: Array<{
    segment_id: string;
    ordinal: number;
    reason: string;
    excerpt: string;
    resolved: boolean;
  }>;
  sources: Array<{
    source_id: string;
    title: string | null;
    publisher: string | null;
    origin_url: string;
    verification: string;
    purpose: string;
  }>;
  claims: AdminClaimDetail[];
  rule_groups: Array<{
    group_id: string;
    required_claim_ids: string[];
    required_evidence_ids: string[];
    rule_key: string | null;
    rule_version: string | null;
    reviewed_hash: string;
  }>;
  index_status: string;
  missing_vectors: number;
  build_job_id: string | null;
  analyze_job_id: string | null;
  checklist_items: string[];
}

export async function fetchMeta(signal?: AbortSignal): Promise<MetaInfo> {
  const res = await httpClient.get<MetaInfo>('/meta', { signal });
  return res.data;
}

export async function fetchSession(signal?: AbortSignal): Promise<SessionInfo> {
  const res = await httpClient.get<SessionInfo>('/session', { signal });
  setCsrfToken(res.data.csrf_token);
  return res.data;
}

export async function loginAdmin(login: string, password: string): Promise<SessionInfo> {
  const res = await httpClient.post<SessionInfo>('/session', { login, password });
  setCsrfToken(res.data.csrf_token);
  return res.data;
}

export async function logoutAdmin(): Promise<void> {
  await httpClient.delete('/session');
  setCsrfToken(null);
}

export async function listPublicPolicies(
  params: { q?: string; region?: string; matter?: string; effect?: string },
  signal?: AbortSignal,
): Promise<{ items: PublicPolicySummary[]; next_cursor: string | null }> {
  const res = await httpClient.get<{ items: PublicPolicySummary[]; next_cursor: string | null }>(
    '/policies',
    { params, signal },
  );
  return res.data;
}

export async function fetchPublicPolicy(
  policyId: string,
  signal?: AbortSignal,
): Promise<PublicPolicyDetail> {
  const res = await httpClient.get<PublicPolicyDetail>(`/policies/${policyId}`, { signal });
  return res.data;
}

export async function fetchPublicRevision(
  revisionId: string,
  signal?: AbortSignal,
): Promise<PublicPolicyDetail> {
  const res = await httpClient.get<PublicPolicyDetail>(`/publications/${revisionId}`, { signal });
  return res.data;
}

export async function fetchPublicEvidence(
  revisionId: string,
  evidenceId: string,
  signal?: AbortSignal,
): Promise<EvidenceDetail> {
  const res = await httpClient.get<EvidenceDetail>(
    `/publications/${revisionId}/evidence/${evidenceId}`,
    { signal },
  );
  return res.data;
}

export async function listAdminSources(
  signal?: AbortSignal,
): Promise<{ items: AdminSourceSummary[]; next_cursor: string | null }> {
  const res = await httpClient.get<{ items: AdminSourceSummary[]; next_cursor: string | null }>(
    '/admin/sources',
    { signal },
  );
  return res.data;
}

export async function createAdminSource(
  formData: FormData,
  onUploadProgress?: (percent: number) => void,
): Promise<{
  source_id: string;
  job_id: string | null;
  duplicate: boolean;
  verification: string;
  parser_status: string;
}> {
  const res = await httpClient.post('/admin/sources', formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
    onUploadProgress: (evt) => {
      if (evt.total && onUploadProgress) {
        onUploadProgress(Math.round((evt.loaded * 100) / evt.total));
      }
    },
  });
  return res.data;
}

export async function fetchAdminSource(
  sourceId: string,
  signal?: AbortSignal,
): Promise<AdminSourceDetail> {
  const res = await httpClient.get<AdminSourceDetail>(`/admin/sources/${sourceId}`, { signal });
  return res.data;
}

export async function verifyAdminSource(
  sourceId: string,
  payload: { publisher?: string; title?: string; origin_url?: string; verified: boolean; notes?: string },
): Promise<{ source_id: string; verification: string; segment_count: number }> {
  const res = await httpClient.post(`/admin/sources/${sourceId}/verify`, payload);
  return res.data;
}

export async function fetchAdminJob(
  jobId: string,
  signal?: AbortSignal,
): Promise<AdminJobStatus> {
  const res = await httpClient.get<AdminJobStatus>(`/admin/jobs/${jobId}`, { signal });
  return res.data;
}

export async function retryAdminJob(jobId: string): Promise<AdminJobStatus> {
  const res = await httpClient.post<AdminJobStatus>(`/admin/jobs/${jobId}/retry`, {});
  return res.data;
}

export async function listAdminRevisions(
  signal?: AbortSignal,
): Promise<{ items: AdminRevisionListItem[]; next_cursor: string | null }> {
  const res = await httpClient.get<{ items: AdminRevisionListItem[]; next_cursor: string | null }>(
    '/admin/revisions',
    { signal },
  );
  return res.data;
}

export async function createAdminRevision(payload: {
  source_ids: string[];
  policy_id?: string;
  title?: string;
  issuer?: string;
  doc_no?: string;
  region_code?: string;
  matter_code?: string;
  valid_from?: string | null;
  valid_until_exclusive?: string | null;
}): Promise<WithEtag<{ revision_id: string; policy_id: string; rev_no: number; state: string; lock_version: number }>> {
  return requestWithEtag({
    method: 'POST',
    url: '/admin/revisions',
    data: payload,
  });
}

export async function fetchAdminRevision(
  revisionId: string,
  signal?: AbortSignal,
): Promise<WithEtag<AdminRevisionDetail>> {
  return requestWithEtag<AdminRevisionDetail>({
    method: 'GET',
    url: `/admin/revisions/${revisionId}`,
    signal,
  });
}

export async function patchAdminRevision(
  revisionId: string,
  etag: string,
  payload: Record<string, unknown>,
): Promise<WithEtag<{ revision_id: string; state: string; lock_version: number }>> {
  return requestWithEtag({
    method: 'PATCH',
    url: `/admin/revisions/${revisionId}`,
    headers: { 'If-Match': etag },
    data: payload,
  });
}

export async function analyzeAdminRevision(
  revisionId: string,
): Promise<{ revision_id: string; job_id: string; state: string; job_status: string }> {
  const res = await httpClient.post(`/admin/revisions/${revisionId}/analyze`, {});
  return res.data;
}

export async function submitAdminDecisions(
  revisionId: string,
  etag: string,
  payload: {
    items: Array<{
      claim_id: string;
      action: 'approve' | 'reject' | 'resolve' | 'remove';
      content_hash: string;
      reason?: string;
      checked_items?: string[];
    }>;
    is_batch?: boolean;
    rule_group_hashes?: Record<string, string>;
  },
): Promise<
  WithEtag<{ revision_id: string; state: string; lock_version: number; build_job_id: string | null }>
> {
  return requestWithEtag({
    method: 'POST',
    url: `/admin/revisions/${revisionId}/decisions`,
    headers: { 'If-Match': etag },
    data: payload,
  });
}

export async function publishAdminRevision(
  revisionId: string,
  etag: string,
  payload: { confirm: boolean; replace_previous_id?: string | null; reason?: string },
): Promise<WithEtag<{ revision_id: string; state: string; effect: string; lock_version: number; audit_id: string }>> {
  return requestWithEtag({
    method: 'POST',
    url: `/admin/revisions/${revisionId}/publish`,
    headers: { 'If-Match': etag },
    data: payload,
  });
}

export async function withdrawAdminRevision(
  revisionId: string,
  etag: string,
  reason: string,
): Promise<WithEtag<{ revision_id: string; state: string; effect: string; lock_version: number; audit_id: string }>> {
  return requestWithEtag({
    method: 'POST',
    url: `/admin/revisions/${revisionId}/withdraw`,
    headers: { 'If-Match': etag },
    data: { reason },
  });
}
