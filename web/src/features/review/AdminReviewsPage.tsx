import { useQuery, useQueryClient } from '@tanstack/react-query';
import { CheckCircle2, FileUp, LogOut, Play, RefreshCw, ShieldCheck } from 'lucide-react';
import { FormEvent, useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { ApiError } from '../../api/common';
import {
  analyzeAdminRevision,
  createAdminRevision,
  createAdminSource,
  fetchAdminJob,
  fetchAdminSource,
  fetchSession,
  listAdminRevisions,
  listAdminSources,
  logoutAdmin,
  retryAdminJob,
  verifyAdminSource,
} from '../../api/services';
import styles from './Admin.module.css';

export function AdminReviewsPage() {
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

  const sourcesQuery = useQuery({
    queryKey: ['admin-sources'],
    queryFn: ({ signal }) => listAdminSources(signal),
    enabled: isAuth,
  });

  const revisionsQuery = useQuery({
    queryKey: ['admin-revisions'],
    queryFn: ({ signal }) => listAdminRevisions(signal),
    enabled: isAuth,
  });

  // Source upload / URL intake state
  const [intakeMode, setIntakeMode] = useState<'file' | 'url'>('file');
  const [file, setFile] = useState<File | null>(null);
  const [remoteUrl, setRemoteUrl] = useState('');
  const [originUrl, setOriginUrl] = useState('https://gjj.hainan.gov.cn/mock/s1-property-fee.txt');
  const [title, setTitle] = useState('【模拟测试】甲区物业费提取规定');
  const [publisher, setPublisher] = useState('模拟甲区住房公积金管理中心');
  const [regionCode, setRegionCode] = useState('TEST_A');
  const [matterCode, setMatterCode] = useState('property_fee');
  const [uploadPercent, setUploadPercent] = useState<number | null>(null);
  const [intakeMsg, setIntakeMsg] = useState<string | null>(null);
  const [intakeErr, setIntakeErr] = useState<string | null>(null);

  // Active job polling (every 2s until terminal)
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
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
      void queryClient.invalidateQueries({ queryKey: ['admin-sources'] });
      void queryClient.invalidateQueries({ queryKey: ['admin-revisions'] });
    }
  }, [jobQuery.data?.status, queryClient]);

  // Selected source for inspection & verification
  const [inspectSourceId, setInspectSourceId] = useState<string | null>(null);
  const sourceDetailQuery = useQuery({
    queryKey: ['admin-source-detail', inspectSourceId],
    queryFn: ({ signal }) => fetchAdminSource(inspectSourceId!, signal),
    enabled: Boolean(inspectSourceId) && isAuth,
  });

  const handleIntakeSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setIntakeMsg(null);
    setIntakeErr(null);
    setUploadPercent(null);

    const fd = new FormData();
    fd.append('region_code', regionCode);
    fd.append('matter_code', matterCode);
    if (publisher.trim()) fd.append('publisher', publisher.trim());
    if (title.trim()) fd.append('title', title.trim());

    if (intakeMode === 'file') {
      if (!file) {
        setIntakeErr('请选择文本型 PDF、HTML 或 UTF-8 纯文本文件。');
        return;
      }
      fd.append('file', file);
      fd.append('origin_url', originUrl.trim() || `upload://${file.name}`);
    } else {
      if (!remoteUrl.trim()) {
        setIntakeErr('请输入公开 HTTPS 原文链接。');
        return;
      }
      fd.append('url', remoteUrl.trim());
      fd.append('origin_url', remoteUrl.trim());
    }

    try {
      const res = await createAdminSource(fd, (pct) => setUploadPercent(pct));
      if (res.duplicate) {
        setIntakeMsg(`检测到重复快照（source_id=${res.source_id}），已返回已有记录供核对。`);
      } else {
        setIntakeMsg(`文件上传完成（100%），后台解析任务已创建（job_id=${res.job_id}）。`);
        if (res.job_id) setActiveJobId(res.job_id);
      }
      setInspectSourceId(res.source_id);
      await queryClient.invalidateQueries({ queryKey: ['admin-sources'] });
    } catch (err: unknown) {
      setIntakeErr(err instanceof ApiError ? err.message : '提交资料失败。');
    }
  };

  const handleVerifySource = async (sourceId: string) => {
    setIntakeErr(null);
    try {
      await verifyAdminSource(sourceId, { verified: true });
      await queryClient.invalidateQueries({ queryKey: ['admin-sources'] });
      await queryClient.invalidateQueries({ queryKey: ['admin-source-detail', sourceId] });
      setIntakeMsg('原文快照已核验通过，可以创建修订并启动双模型审查。');
    } catch (err: unknown) {
      setIntakeErr(err instanceof ApiError ? err.message : '核验失败。');
    }
  };

  const handleCreateAndAnalyze = async (sourceId: string) => {
    setIntakeErr(null);
    try {
      const created = await createAdminRevision({
        source_ids: [sourceId],
        valid_from: '2030-01-01',
      });
      const revId = created.data.revision_id;
      const analyzed = await analyzeAdminRevision(revId);
      setActiveJobId(analyzed.job_id);
      setIntakeMsg(`已创建修订并启动双模型独立审查（job_id=${analyzed.job_id}）。`);
      await queryClient.invalidateQueries({ queryKey: ['admin-revisions'] });
      navigate(`/admin/reviews/${revId}`);
    } catch (err: unknown) {
      setIntakeErr(err instanceof ApiError ? err.message : '创建修订或发起分析失败。');
    }
  };

  const handleRetryJob = async (jobId: string) => {
    try {
      await retryAdminJob(jobId);
      setActiveJobId(jobId);
      await queryClient.invalidateQueries({ queryKey: ['admin-job', jobId] });
    } catch (err: unknown) {
      setIntakeErr(err instanceof ApiError ? err.message : '重试任务失败。');
    }
  };

  const handleLogout = async () => {
    await logoutAdmin();
    queryClient.clear();
    navigate('/admin/login', { replace: true });
  };

  if (sessionQuery.isPending || !isAuth) {
    return <div className={styles.centerMsg}>正在校验管理员会话…</div>;
  }

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <div className={styles.headerLeft}>
          <ShieldCheck size={18} />
          <strong>政策通 · 管理审核台</strong>
          <span className={styles.userTag}>{sessionQuery.data?.user?.login}</span>
        </div>
        <div className={styles.headerRight}>
          <Link to="/">居民咨询</Link>
          <Link to="/policies">政策库</Link>
          <button type="button" className={styles.ghostBtn} onClick={handleLogout}>
            <LogOut size={14} />
            <span>退出</span>
          </button>
        </div>
      </header>

      <main className={styles.mainGrid}>
        {/* Left: Source Intake & Verification */}
        <section className={styles.panel}>
          <h2 className={styles.panelTitle}>1. 录入公开原文</h2>

          <div className={styles.modeTabs}>
            <button
              type="button"
              className={intakeMode === 'file' ? styles.tabActive : styles.tab}
              onClick={() => setIntakeMode('file')}
            >
              上传文件（PDF / HTML / TXT）
            </button>
            <button
              type="button"
              className={intakeMode === 'url' ? styles.tabActive : styles.tab}
              onClick={() => setIntakeMode('url')}
            >
              提交公开链接
            </button>
          </div>

          <form onSubmit={handleIntakeSubmit} className={styles.formStack}>
            <div className={styles.row2}>
              <label className={styles.field}>
                <span>地区编码</span>
                <select
                  value={regionCode}
                  onChange={(e) => setRegionCode(e.target.value)}
                  data-testid="intake-region"
                >
                  <option value="TEST_A">模拟甲区 (TEST_A)</option>
                  <option value="TEST_B">模拟乙区 (TEST_B)</option>
                  <option value="460000">海南省 (460000)</option>
                </select>
              </label>
              <label className={styles.field}>
                <span>事项编码</span>
                <select
                  value={matterCode}
                  onChange={(e) => setMatterCode(e.target.value)}
                  data-testid="intake-matter"
                >
                  <option value="property_fee">支付物业费 (property_fee)</option>
                  <option value="rent_extract">租房提取 (rent_extract)</option>
                </select>
              </label>
            </div>

            <label className={styles.field}>
              <span>文件标题</span>
              <input
                type="text"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                data-testid="intake-title"
              />
            </label>

            <label className={styles.field}>
              <span>发布机构</span>
              <input
                type="text"
                value={publisher}
                onChange={(e) => setPublisher(e.target.value)}
                data-testid="intake-publisher"
              />
            </label>

            {intakeMode === 'file' ? (
              <>
                <label className={styles.field}>
                  <span>公开出处 URL</span>
                  <input
                    type="url"
                    value={originUrl}
                    onChange={(e) => setOriginUrl(e.target.value)}
                    data-testid="intake-origin-url"
                  />
                </label>
                <label className={styles.field}>
                  <span>选择原文文件</span>
                  <input
                    type="file"
                    accept=".pdf,.html,.htm,.txt"
                    onChange={(e) => setFile(e.target.files?.[0] ?? null)}
                    data-testid="intake-file-input"
                  />
                </label>
              </>
            ) : (
              <label className={styles.field}>
                <span>公开原文 HTTPS 链接</span>
                <input
                  type="url"
                  value={remoteUrl}
                  onChange={(e) => setRemoteUrl(e.target.value)}
                  placeholder="https://gjj.hainan.gov.cn/..."
                  data-testid="intake-remote-url"
                />
              </label>
            )}

            {uploadPercent !== null && (
              <div className={styles.progressInfo} data-testid="upload-progress">
                传输进度：{uploadPercent}%（解析任务状态见下方独立显示）
              </div>
            )}

            {intakeMsg && (
              <div className={styles.okBox} data-testid="intake-message">
                {intakeMsg}
              </div>
            )}
            {intakeErr && (
              <div className={styles.errorBox} data-testid="intake-error">
                {intakeErr}
              </div>
            )}

            <button type="submit" className={styles.primaryBtn} data-testid="intake-submit">
              <FileUp size={15} />
              <span>录入并保存不可变快照</span>
            </button>
          </form>

          {jobQuery.data && (
            <div className={styles.jobBox} data-testid="active-job-box">
              <div>
                <strong>后台任务状态：</strong>
                <span>
                  {jobQuery.data.type} / {jobQuery.data.status}（阶段：{jobQuery.data.stage}）
                </span>
              </div>
              {jobQuery.data.failed_branches.length > 0 && (
                <div>失败分支：{jobQuery.data.failed_branches.join(', ')}</div>
              )}
              {jobQuery.data.reason && <div className={styles.errorText}>{jobQuery.data.reason}</div>}
              {jobQuery.data.retryable && (
                <button
                  type="button"
                  className={styles.secondaryBtn}
                  onClick={() => handleRetryJob(jobQuery.data!.job_id)}
                >
                  <RefreshCw size={14} />
                  <span>仅重试失败分支</span>
                </button>
              )}
            </div>
          )}

          <h3 className={styles.subTitle}>已录入原文快照</h3>
          <div className={styles.listStack}>
            {sourcesQuery.data?.items.map((src) => (
              <div key={src.source_id} className={styles.listCard} data-testid="source-item">
                <div className={styles.cardRow}>
                  <strong>{src.title || src.origin_url}</strong>
                  <span className={styles.statusChip}>
                    解析:{src.parser_status} · 核验:{src.verification}
                  </span>
                </div>
                <div className={styles.metaText}>
                  {src.region_code} / {src.matter_code} · SHA256: {src.sha256.slice(0, 10)}…
                </div>
                {src.notes && <div className={styles.warnText}>{src.notes}</div>}
                <div className={styles.actionRow}>
                  <button
                    type="button"
                    className={styles.secondaryBtn}
                    onClick={() => setInspectSourceId(src.source_id)}
                    data-testid={`inspect-source-${src.source_id}`}
                  >
                    查看段落
                  </button>
                  {src.parser_status === 'parsed' && src.verification !== 'verified' && (
                    <button
                      type="button"
                      className={styles.primaryBtnSm}
                      onClick={() => handleVerifySource(src.source_id)}
                      data-testid="btn-verify-source"
                    >
                      <CheckCircle2 size={14} />
                      <span>核验通过</span>
                    </button>
                  )}
                  {src.verification === 'verified' && (
                    <button
                      type="button"
                      className={styles.primaryBtnSm}
                      onClick={() => handleCreateAndAnalyze(src.source_id)}
                      data-testid="btn-create-analyze-revision"
                    >
                      <Play size={14} />
                      <span>创建修订并审查</span>
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>

          {sourceDetailQuery.data && (
            <div className={styles.segmentsBox} data-testid="source-segments-preview">
              <h4>原文段落核对（共 {sourceDetailQuery.data.segments.length} 段）</h4>
              <ol>
                {sourceDetailQuery.data.segments.map((seg) => (
                  <li key={seg.segment_id}>
                    <span className={styles.segMeta}>
                      [第{seg.page ?? 1}页·第{seg.paragraph ?? seg.ordinal}段]
                    </span>{' '}
                    {seg.text}
                  </li>
                ))}
              </ol>
            </div>
          )}
        </section>

        {/* Right: Revision Review Queue */}
        <section className={styles.panel}>
          <div className={styles.cardRow}>
            <h2 className={styles.panelTitle}>2. 修订审核与发布队列</h2>
            <button
              type="button"
              className={styles.ghostBtn}
              onClick={() => void revisionsQuery.refetch()}
            >
              <RefreshCw size={14} />
              <span>刷新</span>
            </button>
          </div>

          <div className={styles.listStack}>
            {revisionsQuery.data?.items.length === 0 && (
              <p className={styles.metaText}>暂无修订记录，请先在左侧核验原文并创建修订。</p>
            )}
            {revisionsQuery.data?.items.map((rev) => (
              <div key={rev.revision_id} className={styles.listCard} data-testid="revision-item">
                <div className={styles.cardRow}>
                  <Link to={`/admin/reviews/${rev.revision_id}`} className={styles.revLink}>
                    {rev.title}（v{rev.rev_no}）
                  </Link>
                  <span className={styles.statusChip}>
                    {rev.state} / {rev.effect}
                  </span>
                </div>
                <div className={styles.metaText}>
                  {rev.region_code} · {rev.matter_code} · 生效日：{rev.valid_from || '待核实'} ·
                  锁版本：{rev.lock_version}
                </div>
                <div className={styles.actionRow}>
                  <Link
                    to={`/admin/reviews/${rev.revision_id}`}
                    className={styles.primaryBtnSm}
                    data-testid="open-revision-review"
                  >
                    进入审核台
                  </Link>
                </div>
              </div>
            ))}
          </div>
        </section>
      </main>
    </div>
  );
}
