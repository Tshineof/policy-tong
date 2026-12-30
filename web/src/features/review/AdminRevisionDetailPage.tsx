import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AlertTriangle,
  ArrowLeft,
  CheckCheck,
  CheckCircle2,
  RefreshCw,
  Send,
  Trash2,
  Undo2,
} from 'lucide-react';
import { useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { ApiError } from '../../api/common';
import {
  AdminClaimDetail,
  analyzeAdminRevision,
  fetchAdminJob,
  fetchAdminRevision,
  fetchSession,
  patchAdminRevision,
  publishAdminRevision,
  retryAdminJob,
  submitAdminDecisions,
  withdrawAdminRevision,
} from '../../api/services';
import styles from './Admin.module.css';

const RISK_LABELS: Record<string, string> = {
  p1_block: 'P1 阻断（缺证/冲突）',
  p2_conflict: 'P2 双路分歧',
  p3_inferred: 'P3 需确认推断',
  p4_direct: 'P4 直接支持',
};

export function AdminRevisionDetailPage() {
  const { id } = useParams<{ id: string }>();
  const revisionId = id!;
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const sessionQuery = useQuery({
    queryKey: ['session'],
    queryFn: ({ signal }) => fetchSession(signal),
  });

  useEffect(() => {
    if (sessionQuery.data && !sessionQuery.data.authenticated) {
      navigate('/admin/login', { replace: true });
    }
  }, [sessionQuery.data, navigate]);

  const isAuth = Boolean(sessionQuery.data?.authenticated);

  const revQuery = useQuery({
    queryKey: ['admin-revision', revisionId],
    queryFn: ({ signal }) => fetchAdminRevision(revisionId, signal),
    enabled: isAuth,
    refetchInterval: (q) => {
      const data = q.state.data?.data;
      if (!data) return false;
      if (data.state === 'analyzing' || data.index_status === 'building') {
        return 2000;
      }
      return false;
    },
  });

  const detail = revQuery.data?.data;
  const etag = revQuery.data?.etag ?? (detail ? `"${detail.lock_version}"` : '"1"');

  const activeJobId =
    detail?.state === 'analyzing'
      ? detail.analyze_job_id
      : detail?.build_job_id ?? detail?.analyze_job_id ?? null;

  const jobQuery = useQuery({
    queryKey: ['admin-job', activeJobId],
    queryFn: ({ signal }) => fetchAdminJob(activeJobId!, signal),
    enabled: Boolean(activeJobId) && isAuth,
    refetchInterval: (q) => {
      const st = q.state.data?.status;
      if (!st || st === 'queued' || st === 'running') {
        return 2000;
      }
      return false;
    },
  });

  useEffect(() => {
    const st = jobQuery.data?.status;
    if (st && !['queued', 'running'].includes(st)) {
      void queryClient.invalidateQueries({ queryKey: ['admin-revision', revisionId] });
    }
  }, [jobQuery.data?.status, queryClient, revisionId]);

  const [validFrom, setValidFrom] = useState('');
  const [validUntil, setValidUntil] = useState('');
  const [validityVerified, setValidityVerified] = useState(false);
  const [withdrawReason, setWithdrawReason] = useState('');
  const [resolveReasons, setResolveReasons] = useState<Record<string, string>>({});
  const [selectedQuote, setSelectedQuote] = useState<{
    quote: string;
    section: string | null;
    paragraph: number | null;
  } | null>(null);

  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [actionErr, setActionErr] = useState<string | null>(null);
  const [conflictNotice, setConflictNotice] = useState<string | null>(null);
  const [checkedChecklist, setCheckedChecklist] = useState<string[]>([
    'scope_verified',
    'requirements_verified',
    'exceptions_verified',
    'validity_dates_verified',
  ]);

  useEffect(() => {
    if (detail) {
      setValidFrom(detail.valid_from ?? '');
      setValidUntil(detail.valid_until_exclusive ?? '');
      setValidityVerified(detail.validity_verified);
    }
  }, [detail]);

  const handleApiError = (err: unknown, fallback: string) => {
    if (err instanceof ApiError) {
      if (err.status === 412 || err.code === 'REVISION_CHANGED') {
        setConflictNotice('修订已被其他操作更新（412 锁版本冲突），请点击刷新核对后再提交，本地未提交内容已保留。');
        return;
      }
      if (err.status === 409 && err.code === 'REVIEW_INCOMPLETE' && Array.isArray(err.fields)) {
        const firstBlock = err.fields.find(
          (f: unknown) => f && typeof f === 'object' && (f as Record<string, unknown>).claim_id,
        ) as { claim_id?: string } | undefined;
        if (firstBlock?.claim_id) {
          document.getElementById(`claim-${firstBlock.claim_id}`)?.scrollIntoView({ behavior: 'smooth' });
        }
      }
      setActionErr(`${err.message} (${err.code})`);
    } else {
      setActionErr(fallback);
    }
  };

  const handleSaveDates = async () => {
    setActionErr(null);
    setActionMsg(null);
    setConflictNotice(null);
    try {
      await patchAdminRevision(revisionId, etag, {
        valid_from: validFrom || null,
        valid_until_exclusive: validUntil || null,
        validity_verified: validityVerified,
      });
      setActionMsg('效力日期与核验状态已保存。');
      await queryClient.invalidateQueries({ queryKey: ['admin-revision', revisionId] });
    } catch (err) {
      handleApiError(err, '保存效力信息失败。');
    }
  };

  const handleSingleDecision = async (
    claim: AdminClaimDetail,
    action: 'approve' | 'resolve' | 'remove',
  ) => {
    setActionErr(null);
    setActionMsg(null);
    setConflictNotice(null);
    try {
      const res = await submitAdminDecisions(revisionId, etag, {
        items: [
          {
            claim_id: claim.claim_id,
            action,
            content_hash: claim.content_hash,
            reason: resolveReasons[claim.claim_id] || undefined,
            checked_items: checkedChecklist,
          },
        ],
        is_batch: false,
      });
      setActionMsg(
        res.data.build_job_id
          ? `决定已保存，索引构建任务已启动（job_id=${res.data.build_job_id}）。`
          : '审核决定已保存。',
      );
      await queryClient.invalidateQueries({ queryKey: ['admin-revision', revisionId] });
    } catch (err) {
      handleApiError(err, '提交审核决定失败。');
    }
  };

  const handleBatchApprove = async () => {
    if (!detail) return;
    const batchable = detail.claims.filter((c) => c.can_batch && c.decision === 'pending');
    if (batchable.length === 0) {
      setActionErr('当前没有可批量批准的无争议待审条目。');
      return;
    }
    setActionErr(null);
    setActionMsg(null);
    setConflictNotice(null);
    try {
      const rgHashes: Record<string, string> = {};
      for (const rg of detail.rule_groups) {
        rgHashes[rg.group_id] = rg.reviewed_hash;
      }
      const res = await submitAdminDecisions(revisionId, etag, {
        items: batchable.map((c) => ({
          claim_id: c.claim_id,
          action: 'approve',
          content_hash: c.content_hash,
          checked_items: checkedChecklist,
        })),
        is_batch: true,
        rule_group_hashes: rgHashes,
      });
      setActionMsg(
        res.data.build_job_id
          ? `已批量批准 ${batchable.length} 条无争议结论，索引构建已触发。`
          : `已批量批准 ${batchable.length} 条无争议结论。`,
      );
      await queryClient.invalidateQueries({ queryKey: ['admin-revision', revisionId] });
    } catch (err) {
      handleApiError(err, '批量批准失败。');
    }
  };

  const handlePublish = async () => {
    setActionErr(null);
    setActionMsg(null);
    setConflictNotice(null);
    try {
      const res = await publishAdminRevision(revisionId, etag, {
        confirm: true,
        replace_previous_id: detail?.previous_id ?? null,
      });
      setActionMsg(`修订已正式发布（状态：${res.data.state} / 效力：${res.data.effect}）。`);
      await queryClient.invalidateQueries({ queryKey: ['admin-revision', revisionId] });
      await queryClient.invalidateQueries({ queryKey: ['policies'] });
    } catch (err) {
      handleApiError(err, '发布失败。');
    }
  };

  const handleWithdraw = async () => {
    if (!withdrawReason.trim()) {
      setActionErr('撤回必须填写明确原因。');
      return;
    }
    setActionErr(null);
    setActionMsg(null);
    setConflictNotice(null);
    try {
      await withdrawAdminRevision(revisionId, etag, withdrawReason.trim());
      setActionMsg('该修订已撤回，对应检索集合已停用，新咨询将不再引用此版本。');
      setWithdrawReason('');
      await queryClient.invalidateQueries({ queryKey: ['admin-revision', revisionId] });
      await queryClient.invalidateQueries({ queryKey: ['policies'] });
    } catch (err) {
      handleApiError(err, '撤回失败。');
    }
  };

  const handleReanalyze = async () => {
    setActionErr(null);
    try {
      await analyzeAdminRevision(revisionId);
      setActionMsg('已重新发起双模型审查。');
      await queryClient.invalidateQueries({ queryKey: ['admin-revision', revisionId] });
    } catch (err) {
      handleApiError(err, '发起分析失败。');
    }
  };

  if (revQuery.isPending || !detail) {
    return <div className={styles.centerMsg}>正在加载修订审核详情…</div>;
  }

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <div className={styles.headerLeft}>
          <Link to="/admin/reviews" className={styles.backLink}>
            <ArrowLeft size={16} />
            <span>返回审核队列</span>
          </Link>
          <strong>
            {detail.title}（v{detail.rev_no}）
          </strong>
          <span className={styles.statusChip} data-testid="rev-state-badge">
            {detail.state} · {detail.effect} · 索引:{detail.index_status}
          </span>
        </div>
        <div className={styles.headerRight}>
          <Link to="/">居民咨询</Link>
          <button
            type="button"
            className={styles.ghostBtn}
            onClick={() => void revQuery.refetch()}
            data-testid="btn-refresh-revision"
          >
            <RefreshCw size={14} />
            <span>刷新（锁 v{detail.lock_version}）</span>
          </button>
        </div>
      </header>

      <main className={styles.reviewLayout}>
        <div className={styles.reviewMain}>
          {conflictNotice && (
            <div className={styles.warnBox} data-testid="conflict-412-banner">
              <AlertTriangle size={16} />
              <span>{conflictNotice}</span>
            </div>
          )}
          {actionMsg && (
            <div className={styles.okBox} data-testid="review-action-msg">
              {actionMsg}
            </div>
          )}
          {actionErr && (
            <div className={styles.errorBox} data-testid="review-action-err">
              {actionErr}
            </div>
          )}

          {/* Job status bar */}
          {jobQuery.data && (
            <div className={styles.jobBox} data-testid="revision-job-status">
              <span>
                最近任务：{jobQuery.data.type} → <strong>{jobQuery.data.status}</strong>（阶段：
                {jobQuery.data.stage}）
              </span>
              {jobQuery.data.failed_branches.length > 0 && (
                <span> · 失败分支：{jobQuery.data.failed_branches.join(', ')}</span>
              )}
              {jobQuery.data.retryable && (
                <button
                  type="button"
                  className={styles.secondaryBtn}
                  onClick={() => void retryAdminJob(jobQuery.data!.job_id).then(() => revQuery.refetch())}
                >
                  重试失败分支
                </button>
              )}
            </div>
          )}

          {/* Date & validity panel */}
          <section className={styles.panel}>
            <div className={styles.cardRow}>
              <h2 className={styles.panelTitle}>效力与生效区间核验</h2>
              {detail.state === 'draft' && (
                <button type="button" className={styles.primaryBtnSm} onClick={handleReanalyze}>
                  发起双模型审查
                </button>
              )}
            </div>
            <div className={styles.dateRow}>
              <label className={styles.field}>
                <span>生效日（valid_from）</span>
                <input
                  type="date"
                  value={validFrom}
                  onChange={(e) => setValidFrom(e.target.value)}
                  disabled={detail.state === 'published' || detail.state === 'withdrawn'}
                  data-testid="input-valid-from"
                />
              </label>
              <label className={styles.field}>
                <span>截止日不含（valid_until_exclusive）</span>
                <input
                  type="date"
                  value={validUntil}
                  onChange={(e) => setValidUntil(e.target.value)}
                  disabled={detail.state === 'published' || detail.state === 'withdrawn'}
                  data-testid="input-valid-until"
                />
              </label>
              <label className={styles.checkField}>
                <input
                  type="checkbox"
                  checked={validityVerified}
                  onChange={(e) => setValidityVerified(e.target.checked)}
                  disabled={detail.state === 'published' || detail.state === 'withdrawn'}
                  data-testid="checkbox-validity-verified"
                />
                <span>已人工核实日期与效力</span>
              </label>
              {detail.state !== 'published' && detail.state !== 'withdrawn' && (
                <button
                  type="button"
                  className={styles.secondaryBtn}
                  onClick={handleSaveDates}
                  data-testid="btn-save-dates"
                >
                  保存效力设置
                </button>
              )}
            </div>
          </section>

          {/* Coverage gaps if any */}
          {detail.coverage_gaps.length > 0 && (
            <section className={styles.panel}>
              <h2 className={styles.panelTitle}>关键限定段落未覆盖警告</h2>
              <ul>
                {detail.coverage_gaps.map((g, i) => (
                  <li key={i} className={styles.warnText}>
                    第 {g.ordinal} 段（{g.reason}）：{g.excerpt}
                  </li>
                ))}
              </ul>
            </section>
          )}

          {/* Risk-prioritized claims list */}
          <section className={styles.panel}>
            <div className={styles.cardRow}>
              <h2 className={styles.panelTitle}>
                逐条审核结论（按风险排序，共 {detail.claims.length} 条）
              </h2>
              {detail.state === 'in_review' && (
                <button
                  type="button"
                  className={styles.primaryBtnSm}
                  onClick={handleBatchApprove}
                  data-testid="btn-batch-approve"
                >
                  <CheckCheck size={15} />
                  <span>批量确认无争议项</span>
                </button>
              )}
            </div>

            <div className={styles.checklistBar}>
              {detail.checklist_items.map((item) => (
                <label key={item} className={styles.checkSmall}>
                  <input
                    type="checkbox"
                    checked={checkedChecklist.includes(item)}
                    onChange={(e) =>
                      setCheckedChecklist((prev) =>
                        e.target.checked ? [...prev, item] : prev.filter((x) => x !== item),
                      )
                    }
                  />
                  <span>{item}</span>
                </label>
              ))}
            </div>

            <div className={styles.listStack}>
              {detail.claims.map((claim) => {
                const branchA = claim.model_findings.filter((f) => f.branch === 'a');
                const branchB = claim.model_findings.filter((f) => f.branch === 'b');
                return (
                  <article
                    key={claim.claim_id}
                    id={`claim-${claim.claim_id}`}
                    className={`${styles.claimCard} ${
                      claim.risk === 'p1_block'
                        ? styles.claimP1
                        : claim.risk === 'p2_conflict'
                          ? styles.claimP2
                          : ''
                    }`}
                    data-testid="admin-claim-card"
                  >
                    <div className={styles.cardRow}>
                      <div className={styles.claimTags}>
                        <span className={styles.riskChip}>{RISK_LABELS[claim.risk] ?? claim.risk}</span>
                        <span className={styles.statusChip}>{claim.slot}</span>
                        <span className={styles.statusChip}>组:{claim.group_id}</span>
                        <span className={styles.statusChip}>决定:{claim.decision}</span>
                      </div>
                      {claim.can_batch && <span className={styles.batchTag}>可批量确认</span>}
                    </div>

                    <p className={styles.claimText}>{claim.text}</p>

                    {claim.block_reasons.length > 0 && (
                      <div className={styles.errorText}>
                        阻断原因：{claim.block_reasons.join(', ')}
                      </div>
                    )}

                    {/* Evidence buttons */}
                    <div className={styles.actionRow}>
                      {claim.evidence.map((ev) => (
                        <button
                          key={ev.evidence_id}
                          type="button"
                          className={styles.quoteBtn}
                          onClick={() =>
                            setSelectedQuote({
                              quote: ev.quote,
                              section: ev.section,
                              paragraph: ev.paragraph,
                            })
                          }
                        >
                          查看原文（第{ev.paragraph ?? 1}段）
                        </button>
                      ))}
                    </div>

                    {/* Side-by-side Model A vs Model B */}
                    <div className={styles.abGrid}>
                      <div className={styles.abCol}>
                        <strong>模型 A（独立提取/复核）</strong>
                        {branchA.map((f) => (
                          <div key={f.finding_id} className={styles.findingLine}>
                            [{f.stage}:{f.verdict}] {f.reason_summary}
                          </div>
                        ))}
                      </div>
                      <div className={styles.abCol}>
                        <strong>模型 B（独立提取/复核）</strong>
                        {branchB.map((f) => (
                          <div key={f.finding_id} className={styles.findingLine}>
                            [{f.stage}:{f.verdict}] {f.reason_summary}
                          </div>
                        ))}
                      </div>
                    </div>

                    {detail.state !== 'published' && detail.state !== 'withdrawn' && (
                      <div className={styles.decisionBar}>
                        <input
                          type="text"
                          placeholder="裁决依据（解决分歧时必填）"
                          value={resolveReasons[claim.claim_id] ?? ''}
                          onChange={(e) =>
                            setResolveReasons((prev) => ({
                              ...prev,
                              [claim.claim_id]: e.target.value,
                            }))
                          }
                          className={styles.reasonInput}
                        />
                        {claim.risk !== 'p1_block' && (
                          <button
                            type="button"
                            className={styles.primaryBtnSm}
                            onClick={() => handleSingleDecision(claim, 'approve')}
                          >
                            <CheckCircle2 size={14} />
                            <span>批准</span>
                          </button>
                        )}
                        <button
                          type="button"
                          className={styles.secondaryBtn}
                          onClick={() => handleSingleDecision(claim, 'resolve')}
                        >
                          裁决通过
                        </button>
                        <button
                          type="button"
                          className={styles.dangerBtnSm}
                          onClick={() => handleSingleDecision(claim, 'remove')}
                        >
                          <Trash2 size={14} />
                          <span>移除</span>
                        </button>
                      </div>
                    )}
                  </article>
                );
              })}
            </div>
          </section>

          {/* Publish / Withdraw action bar */}
          <section className={styles.panel}>
            <h2 className={styles.panelTitle}>发布与撤回控制</h2>
            <div className={styles.metaText}>
              检索集合状态：<strong>{detail.index_status}</strong>（缺失向量数：{detail.missing_vectors}）
            </div>

            {detail.state !== 'published' && detail.state !== 'withdrawn' && (
              <div className={styles.actionRow}>
                <button
                  type="button"
                  className={styles.primaryBtn}
                  onClick={handlePublish}
                  data-testid="btn-publish-revision"
                >
                  <Send size={15} />
                  <span>明确确认并发布</span>
                </button>
              </div>
            )}

            {detail.state === 'published' && (
              <div className={styles.withdrawBar}>
                <input
                  type="text"
                  placeholder="填写撤回原因（必填）"
                  value={withdrawReason}
                  onChange={(e) => setWithdrawReason(e.target.value)}
                  className={styles.reasonInput}
                  data-testid="input-withdraw-reason"
                />
                <button
                  type="button"
                  className={styles.dangerBtn}
                  onClick={handleWithdraw}
                  data-testid="btn-withdraw-revision"
                >
                  <Undo2 size={15} />
                  <span>撤回此版本</span>
                </button>
              </div>
            )}
          </section>
        </div>

        {/* Side quote inspector */}
        <aside className={styles.quoteAside}>
          <h3>原文定位预览</h3>
          {selectedQuote ? (
            <div className={styles.quoteCard} data-testid="admin-quote-preview">
              <div className={styles.metaText}>
                {selectedQuote.section || '正文'} · 第 {selectedQuote.paragraph ?? 1} 段
              </div>
              <p className={styles.quoteText}>
                <mark className={styles.highlightMark}>{selectedQuote.quote}</mark>
              </p>
            </div>
          ) : (
            <p className={styles.metaText}>点击左侧任意结论的“查看原文”核对逐字出处。</p>
          )}
        </aside>
      </main>
    </div>
  );
}
