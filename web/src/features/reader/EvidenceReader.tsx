import * as Dialog from '@radix-ui/react-dialog';
import { useQuery } from '@tanstack/react-query';
import { Bookmark, ExternalLink, FileWarning, X } from 'lucide-react';
import { useEffect, useRef } from 'react';
import { ApiError } from '../../api/common';
import { fetchPublicEvidence } from '../../api/services';
import styles from './EvidenceReader.module.css';
import { useReaderStore } from './readerStore';

const EFFECT_LABELS: Record<string, string> = {
  current: '当前有效',
  future: '尚未生效',
  replaced: '已被替代',
  expired: '已过有效期',
  repealed: '已废止',
  withdrawn: '已撤回',
  unverified: '效力待核实',
};

function EvidencePaperBody({
  revisionId,
  evidenceId,
  label,
}: {
  revisionId: string;
  evidenceId: string;
  label: string;
}) {
  const markRef = useRef<HTMLElement | null>(null);

  const query = useQuery({
    queryKey: ['evidence', revisionId, evidenceId],
    queryFn: ({ signal }) => fetchPublicEvidence(revisionId, evidenceId, signal),
    retry: (failureCount, error) => {
      if (error instanceof ApiError && [401, 403, 404, 410, 412].includes(error.status)) {
        return false;
      }
      return failureCount < 1;
    },
  });

  useEffect(() => {
    if (query.data && markRef.current && typeof markRef.current.scrollIntoView === 'function') {
      markRef.current.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  }, [query.data, revisionId, evidenceId]);

  if (query.isPending) {
    return (
      <div className={styles.paperCard} data-testid="evidence-loading">
        <div className={styles.loadingText}>正在核验原文出处…</div>
      </div>
    );
  }

  if (query.isError) {
    const err = query.error instanceof ApiError ? query.error : null;
    const isWithdrawn = err?.status === 410 || err?.code === 'PUBLICATION_WITHDRAWN';
    return (
      <div
        className={`${styles.paperCard} ${isWithdrawn ? styles.withdrawnCard : styles.errorCard}`}
        data-testid={isWithdrawn ? 'evidence-withdrawn' : 'evidence-error'}
      >
        <div className={styles.statusBanner}>
          <FileWarning size={18} />
          <strong>{isWithdrawn ? '该政策版本已撤回' : '无法定位该原文出处'}</strong>
        </div>
        <p className={styles.errorDesc}>
          {err?.message ?? '原文位置暂不可用，请重新提问以核对最新现行版本。'}
        </p>
      </div>
    );
  }

  const data = query.data;
  const effectText = EFFECT_LABELS[data.effect] ?? data.effect;
  const isHistoric = data.effect !== 'current';

  return (
    <article className={styles.paperCard} data-testid="evidence-paper">
      <header className={styles.paperHeader}>
        <div className={styles.tagRow}>
          <span className={styles.labelChip}>{label}</span>
          <span
            className={`${styles.effectBadge} ${
              data.effect === 'current'
                ? styles.effectCurrent
                : data.effect === 'future'
                  ? styles.effectFuture
                  : styles.effectWarn
            }`}
            data-testid="evidence-effect-badge"
          >
            {effectText}
          </span>
        </div>
        <h3 className={styles.sourceTitle}>{data.source_title}</h3>
        <div className={styles.metaLine}>
          {data.publisher && <span>{data.publisher}</span>}
          {data.page !== null && <span>第 {data.page} 页</span>}
          {data.section && <span>{data.section}</span>}
          {data.paragraph !== null && <span>第 {data.paragraph} 段</span>}
        </div>
        {isHistoric && (
          <div className={styles.warnNotice}>
            {data.effect === 'future'
              ? `尚未生效（生效日期：${data.valid_from ?? '待定'}），不可作为今日依据。`
              : '该条文非当前现行有效版本，仅供参考对照。'}
          </div>
        )}
      </header>

      <div className={styles.quoteBlock}>
        <Bookmark size={16} className={styles.bookmarkIcon} aria-hidden="true" />
        <p className={styles.quoteParagraph} data-testid="evidence-quote-paragraph">
          <span>{data.before}</span>
          <mark ref={markRef} className={styles.highlightMark} data-testid="evidence-highlight">
            {data.match}
          </mark>
          <span>{data.after}</span>
        </p>
      </div>

      <footer className={styles.paperFooter}>
        <span className={styles.originLabel}>公开出处：</span>
        <a
          href={data.origin_url}
          target="_blank"
          rel="noopener noreferrer"
          className={styles.originLink}
        >
          {data.origin_url}
          <ExternalLink size={12} />
        </a>
      </footer>
    </article>
  );
}

export function EvidenceReader({ isNarrow }: { isNarrow: boolean }) {
  const selected = useReaderStore((s) => s.selected);
  const desktopOpen = useReaderStore((s) => s.desktopOpen);
  const drawerOpen = useReaderStore((s) => s.drawerOpen);
  const closeDesktop = useReaderStore((s) => s.closeDesktop);
  const setDrawerOpen = useReaderStore((s) => s.setDrawerOpen);

  if (isNarrow) {
    return (
      <Dialog.Root open={drawerOpen && selected !== null} onOpenChange={setDrawerOpen}>
        <Dialog.Portal>
          <Dialog.Overlay className={styles.drawerOverlay} />
          <Dialog.Content
            className={styles.drawerContent}
            aria-label="政策原文核验"
            data-testid="evidence-drawer"
          >
            <div className={styles.readerHeader}>
              <Dialog.Title className={styles.readerTitle}>政策原文核验</Dialog.Title>
              <Dialog.Close asChild>
                <button
                  type="button"
                  className={styles.closeBtn}
                  aria-label="关闭原文抽屉"
                  data-testid="close-evidence-drawer"
                >
                  <X size={18} />
                </button>
              </Dialog.Close>
            </div>
            <div className={styles.readerScroll}>
              {selected && (
                <EvidencePaperBody
                  revisionId={selected.revisionId}
                  evidenceId={selected.evidenceId}
                  label={selected.label}
                />
              )}
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    );
  }

  if (!desktopOpen || !selected) {
    return null;
  }

  return (
    <aside className={styles.readerPane} aria-label="政策原文核验" data-testid="evidence-reader">
      <div className={styles.readerHeader}>
        <h2 className={styles.readerTitle}>政策原文核验</h2>
        <button
          type="button"
          className={styles.closeBtn}
          onClick={closeDesktop}
          aria-label="关闭原文面板"
          data-testid="close-evidence-reader"
        >
          <X size={18} />
        </button>
      </div>
      <div className={styles.readerScroll}>
        <EvidencePaperBody
          revisionId={selected.revisionId}
          evidenceId={selected.evidenceId}
          label={selected.label}
        />
      </div>
    </aside>
  );
}
