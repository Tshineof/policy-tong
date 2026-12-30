import { useQuery } from '@tanstack/react-query';
import { ArrowLeft, ExternalLink } from 'lucide-react';
import { useEffect, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ApiError } from '../../api/common';
import { fetchPublicPolicy, fetchPublicRevision } from '../../api/services';
import { EvidenceReader } from '../reader/EvidenceReader';
import { useReaderStore } from '../reader/readerStore';
import styles from './Policies.module.css';

const EFFECT_LABELS: Record<string, string> = {
  current: '当前有效',
  future: '尚未生效',
  replaced: '已被替代',
  expired: '已过有效期',
  repealed: '已废止',
  withdrawn: '已撤回',
  unverified: '效力待核实',
};

export function PolicyDetailPage({ mode }: { mode: 'policy' | 'revision' }) {
  const { id, revisionId } = useParams();
  const targetId = mode === 'policy' ? id! : revisionId!;
  const selectEvidence = useReaderStore((s) => s.selectEvidence);
  const [isNarrow, setIsNarrow] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth < 1060 : false,
  );

  useEffect(() => {
    const onResize = () => setIsNarrow(window.innerWidth < 1060);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  const detailQuery = useQuery({
    queryKey: ['public-detail', mode, targetId],
    queryFn: ({ signal }) =>
      mode === 'policy'
        ? fetchPublicPolicy(targetId, signal)
        : fetchPublicRevision(targetId, signal),
    retry: (count, err) => {
      if (err instanceof ApiError && [404, 410].includes(err.status)) return false;
      return count < 1;
    },
  });

  if (detailQuery.isPending) {
    return <div className={styles.centerMsg}>正在加载政策详情…</div>;
  }

  if (detailQuery.isError) {
    const err = detailQuery.error instanceof ApiError ? detailQuery.error : null;
    const isWithdrawn = err?.status === 410;
    return (
      <div className={styles.centerMsg} data-testid={isWithdrawn ? 'policy-withdrawn' : 'policy-error'}>
        <h2>{isWithdrawn ? '该政策版本已撤回' : '无法查看该政策版本'}</h2>
        <p>{err?.message ?? '政策不存在或尚未公开发布。'}</p>
        <Link to="/policies">返回政策库</Link>
      </div>
    );
  }

  const data = detailQuery.data;

  return (
    <div className={styles.detailShell}>
      <div className={styles.detailMain}>
        <header className={styles.topNav}>
          <Link to="/policies" className={styles.backLink}>
            <ArrowLeft size={16} />
            <span>返回政策库</span>
          </Link>
          <Link to={`/?region=${encodeURIComponent(data.region_code)}`}>带此事项继续咨询</Link>
        </header>

        <main className={styles.detailBody}>
          <div className={styles.titleRow}>
            <h1>{data.title}</h1>
            <span
              className={`${styles.badge} ${
                data.effect === 'current'
                  ? styles.badgeOk
                  : data.effect === 'future'
                    ? styles.badgeFuture
                    : styles.badgeWarn
              }`}
            >
              {EFFECT_LABELS[data.effect] ?? data.effect}
            </span>
          </div>

          {data.effect === 'future' && (
            <div className={styles.futureBanner}>
              注意：该版本尚未生效（生效日期：{data.valid_from ?? '待定'}），当前问答不会将其作为今日依据。
            </div>
          )}
          {['replaced', 'expired', 'repealed'].includes(data.effect) && (
            <div className={styles.warnBanner}>
              历史版本提示：该版本当前状态为“{EFFECT_LABELS[data.effect]}”，不可直接作为今日申请依据。
              {data.superseded_by && (
                <>
                  {' '}
                  <Link to={`/publications/${data.superseded_by}`}>查看替代版本</Link>
                </>
              )}
            </div>
          )}

          <div className={styles.metaGrid}>
            <span>发布机构：{data.issuer || '原文未说明'}</span>
            <span>文号：{data.doc_no || '原文未说明'}</span>
            <span>地区：{data.region_code}</span>
            <span>事项：{data.matter_code}</span>
            <span>生效日：{data.valid_from || '原文未说明'}</span>
            {data.valid_until_exclusive && <span>截止日（不含）：{data.valid_until_exclusive}</span>}
          </div>

          {data.summary && (
            <section className={styles.sectionBox}>
              <h2>一句话摘要</h2>
              <p>{data.summary}</p>
            </section>
          )}

          <section className={styles.sectionBox}>
            <h2>已审核政策条款</h2>
            <ul className={styles.claimList}>
              {data.claims.map((c) => (
                <li key={c.claim_id} className={styles.claimItem}>
                  <div className={styles.claimText}>
                    <span className={styles.slotTag}>{c.slot}</span>
                    <span>{c.text}</span>
                  </div>
                  <div className={styles.claimEvRow}>
                    {c.evidence.map((ev, idx) => (
                      <button
                        key={ev.evidence_id}
                        type="button"
                        className={styles.evBtn}
                        onClick={() =>
                          selectEvidence(
                            {
                              answerId: data.revision_id,
                              revisionId: data.revision_id,
                              evidenceId: ev.evidence_id,
                              label: `第${ev.paragraph ?? idx + 1}段`,
                            },
                            { openDrawer: isNarrow },
                          )
                        }
                      >
                        核对原文（第{ev.paragraph ?? idx + 1}段）
                      </button>
                    ))}
                  </div>
                </li>
              ))}
            </ul>
          </section>

          <section className={styles.sectionBox}>
            <h2>公开原文来源</h2>
            <ul>
              {data.sources.map((s) => (
                <li key={s.source_id}>
                  <a href={s.origin_url} target="_blank" rel="noopener noreferrer">
                    {s.title || s.origin_url} <ExternalLink size={12} />
                  </a>
                </li>
              ))}
            </ul>
          </section>
        </main>
      </div>
      <EvidenceReader isNarrow={isNarrow} />
    </div>
  );
}
