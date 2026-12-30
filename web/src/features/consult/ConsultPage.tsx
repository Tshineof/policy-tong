import { useQuery } from '@tanstack/react-query';
import {
  AlertCircle,
  BookOpen,
  FileSearch,
  MessageSquarePlus,
  RefreshCw,
  Send,
  ShieldCheck,
  Square,
  Users,
} from 'lucide-react';
import { FormEvent, useEffect, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { fetchMeta } from '../../api/services';
import type { Citation, FactItem, ResultPayload } from '../../api/stream/protocol';
import { EvidenceReader } from '../reader/EvidenceReader';
import { useReaderStore } from '../reader/readerStore';
import styles from './ConsultPage.module.css';
import { useChatStream } from './useChatStream';

const STAGE_LABELS: Record<string, string> = {
  understanding: '正在理解问题与条件边界…',
  retrieving: '正在并行检索已发布现行条款…',
  fusing: '正在融合词面与语义候选证据…',
  reranking: '正在精排并补全主规则与例外…',
  checking_evidence: '正在核验原文坐标与政策效力…',
  composing: '正在整理有依据的结论…',
};

const SAMPLE_PROMPTS = [
  '甲区物业费提取主要讲什么？',
  '我在甲区租房，房东和我没有家庭关系，物业费我自己交，能按物业费提吗？',
  '甲区这套房还有专项贷款，肯定不能申请吗？',
  '甲区物管费今天在哪办？',
];

function useIsNarrow(): boolean {
  const [narrow, setNarrow] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth < 1060 : false,
  );
  useEffect(() => {
    const onResize = () => setNarrow(window.innerWidth < 1060);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);
  return narrow;
}

export function ConsultPage() {
  const [searchParams] = useSearchParams();
  const initialRegion = searchParams.get('region') || 'TEST_A';
  const initialQuestion = searchParams.get('q') || '';

  const isNarrow = useIsNarrow();
  const { state, send, replyOption, stop, regenerate, newConsultation, switchSubject, setRegion } =
    useChatStream(initialRegion);

  const [inputText, setInputText] = useState(initialQuestion);

  const selectedEvidence = useReaderStore((s) => s.selected);
  const desktopOpen = useReaderStore((s) => s.desktopOpen);
  const selectEvidence = useReaderStore((s) => s.selectEvidence);

  const metaQuery = useQuery({
    queryKey: ['meta'],
    queryFn: ({ signal }) => fetchMeta(signal),
    staleTime: 60_000,
  });

  // Sync selected region with /api/v1/meta so non-demo environments never stay stuck on TEST_A
  useEffect(() => {
    const regions = metaQuery.data?.regions;
    if (!regions || regions.length === 0) return;
    if (!regions.some((r) => r.code === state.region) && regions[0]) {
      setRegion(regions[0].code);
    }
  }, [metaQuery.data, state.region, setRegion]);

  const isStreaming = state.status === 'submitting' || state.status === 'streaming';

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!inputText.trim() || isStreaming) return;
    const text = inputText;
    setInputText('');
    send(text);
  };

  const handleCitationClick = (answerId: string, cit: Citation) => {
    selectEvidence(
      {
        answerId,
        revisionId: cit.revision_id,
        evidenceId: cit.evidence_id,
        label: cit.label,
      },
      { openDrawer: isNarrow },
    );
  };

  const renderFactGroups = (answerId: string, items: FactItem[], citations: Citation[]) => {
    const citById = new Map(citations.map((c, idx) => [c.id, { cit: c, num: idx + 1 }]));
    const reviewed = items.filter((i) => i.kind === 'reviewed_fact');
    const analysis = items.filter((i) => i.kind !== 'reviewed_fact');

    return (
      <div className={styles.factsContainer}>
        {reviewed.length > 0 && (
          <section className={styles.factSection}>
            <div className={styles.sectionBadge}>已审核解读</div>
            <ul className={styles.factList}>
              {reviewed.map((item) => (
                <li key={item.id} className={styles.factRow}>
                  <span>{item.text}</span>
                  <span className={styles.inlineCitations}>
                    {item.citation_ids.map((cid) => {
                      const entry = citById.get(cid);
                      if (!entry) return null;
                      const active =
                        selectedEvidence?.answerId === answerId &&
                        selectedEvidence?.evidenceId === entry.cit.evidence_id;
                      return (
                        <button
                          key={cid}
                          type="button"
                          className={`${styles.citBtn} ${active ? styles.citBtnActive : ''}`}
                          onClick={() => handleCitationClick(answerId, entry.cit)}
                          data-testid={`citation-btn-${entry.num}`}
                          aria-label={`查看依据 ${entry.num}：${entry.cit.label}`}
                        >
                          [{entry.num}]
                        </button>
                      );
                    })}
                  </span>
                </li>
              ))}
            </ul>
          </section>
        )}

        {analysis.length > 0 && (
          <section className={styles.factSection}>
            <div className={`${styles.sectionBadge} ${styles.analysisBadge}`}>本次核对分析</div>
            <ul className={styles.factList}>
              {analysis.map((item) => (
                <li key={item.id} className={styles.factRow}>
                  <span>{item.text}</span>
                  {item.premise && (
                    <span className={styles.premiseText}>（推断前提：{item.premise}）</span>
                  )}
                  <span className={styles.inlineCitations}>
                    {item.citation_ids.map((cid) => {
                      const entry = citById.get(cid);
                      if (!entry) return null;
                      const active =
                        selectedEvidence?.answerId === answerId &&
                        selectedEvidence?.evidenceId === entry.cit.evidence_id;
                      return (
                        <button
                          key={cid}
                          type="button"
                          className={`${styles.citBtn} ${active ? styles.citBtnActive : ''}`}
                          onClick={() => handleCitationClick(answerId, entry.cit)}
                        >
                          [{entry.num}]
                        </button>
                      );
                    })}
                  </span>
                </li>
              ))}
            </ul>
          </section>
        )}
      </div>
    );
  };

  const renderCommittedResult = (turnId: string, result: ResultPayload, isLatest: boolean) => (
    <div
      className={styles.answerCard}
      data-testid={`answer-card-${result.kind}`}
      data-result-kind={result.kind}
    >
      <h2 className={styles.summaryHeading} data-testid="answer-summary">
        {result.summary}
      </h2>

      {result.degraded.length > 0 && (
        <div className={styles.degradedNotice}>
          注：本次检索触发部分降级（{result.degraded.join(', ')}），仅展示已核验条款。
        </div>
      )}

      {renderFactGroups(turnId, result.items, result.citations)}

      {result.citations.length > 0 && (
        <div className={styles.citationStrip}>
          <span className={styles.stripLabel}>核验出处：</span>
          {result.citations.map((cit, idx) => {
            const active =
              selectedEvidence?.answerId === turnId &&
              selectedEvidence?.evidenceId === cit.evidence_id;
            return (
              <button
                key={cit.id}
                type="button"
                className={`${styles.citChip} ${active ? styles.citChipActive : ''}`}
                onClick={() => handleCitationClick(turnId, cit)}
                data-testid={`citation-chip-${idx + 1}`}
              >
                [{idx + 1}] {cit.label}
              </button>
            );
          })}
        </div>
      )}

      {result.missing.length > 0 && (
        <div className={styles.missingBox}>
          <div className={styles.missingTitle}>尚缺信息 / 待核实项</div>
          <ul>
            {result.missing.map((m, idx) => (
              <li key={idx}>{m}</li>
            ))}
          </ul>
        </div>
      )}

      {result.kind === 'clarify' && result.question && isLatest && (
        <div className={styles.clarifyCard} data-testid="clarify-card">
          <div className={styles.clarifyPrompt}>{result.question.prompt}</div>
          <div className={styles.clarifyOptions}>
            {result.question.options.map((opt) => (
              <button
                key={String(opt.value)}
                type="button"
                className={styles.optionBtn}
                disabled={isStreaming}
                onClick={() => replyOption(result.question!.slot, opt.value, opt.label)}
                data-testid={`clarify-opt-${String(opt.value)}`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>
      )}

      <div className={styles.nextStepRow}>
        <strong>下一步：</strong>
        <span>{result.next_step}</span>
      </div>
      <div className={styles.disclaimer}>
        系统仅提供已核验政策依据与核实路径，最终资格以主管部门审批认定为准。
      </div>
    </div>
  );

  return (
    <div className={styles.shell}>
      {/* Left Sidebar (V2: 216px, #EEF3FA) */}
      <aside className={styles.sidebar}>
        <div className={styles.brandRow}>
          <ShieldCheck size={20} className={styles.brandIcon} />
          <span className={styles.brandName}>政策通</span>
        </div>

        <button
          type="button"
          className={styles.newChatBtn}
          onClick={newConsultation}
          data-testid="btn-new-consult"
        >
          <MessageSquarePlus size={16} />
          <span>新咨询</span>
        </button>

        <nav className={styles.navList} aria-label="主导航">
          <Link to="/" className={`${styles.navItem} ${styles.navItemActive}`}>
            <FileSearch size={16} />
            <span>政策咨询</span>
          </Link>
          <Link to="/policies" className={styles.navItem}>
            <BookOpen size={16} />
            <span>政策库</span>
          </Link>
          <Link to="/admin/reviews" className={styles.navItem}>
            <ShieldCheck size={16} />
            <span>管理审核台</span>
          </Link>
        </nav>

        <div className={styles.sidebarSpacer} />

        <div className={styles.subjectBox}>
          <div className={styles.subjectLabel}>
            <Users size={14} />
            <span>咨询对象（仅限本次会话）</span>
          </div>
          <div className={styles.subjectToggle} role="group" aria-label="咨询对象切换">
            <button
              type="button"
              className={`${styles.subjectBtn} ${state.subject === 'self' ? styles.subjectBtnActive : ''}`}
              onClick={() => switchSubject('self')}
              data-testid="subject-self"
            >
              本人
            </button>
            <button
              type="button"
              className={`${styles.subjectBtn} ${state.subject === 'other' ? styles.subjectBtnActive : ''}`}
              onClick={() => switchSubject('other')}
              data-testid="subject-other"
            >
              代他人问
            </button>
          </div>
        </div>
      </aside>

      {/* Center Workspace (V2: adaptive white canvas) */}
      <main className={styles.center}>
        <header className={styles.topBar}>
          <div className={styles.topLeft}>
            <label htmlFor="region-select" className={styles.regionLabel}>
              地区
            </label>
            <select
              id="region-select"
              className={styles.regionSelect}
              value={state.region}
              onChange={(e) => setRegion(e.target.value)}
              data-testid="region-select"
            >
              {(
                metaQuery.data?.regions ?? [
                  { code: 'TEST_A', label: '模拟甲区' },
                  { code: 'TEST_B', label: '模拟乙区' },
                  { code: 'TEST_C', label: '模拟丙区' },
                  { code: '460000', label: '海南省' },
                ]
              ).map((r) => (
                <option key={r.code} value={r.code}>
                  {r.label}
                </option>
              ))}
            </select>

            {metaQuery.data?.demo_mode === true && (
              <span className={styles.demoBadge} data-testid="demo-banner">
                模拟测试 · 基准日 {metaQuery.data.as_of_date}
              </span>
            )}
          </div>

          <div className={styles.topRight}>
            {selectedEvidence && !desktopOpen && !isNarrow && (
              <button
                type="button"
                className={styles.reopenBtn}
                onClick={() => selectEvidence(selectedEvidence)}
                data-testid="reopen-evidence-reader"
              >
                打开政策原文
              </button>
            )}
          </div>
        </header>

        {state.subject === 'other' && (
          <div className={styles.otherSubjectNotice} data-testid="other-subject-banner">
            当前为【代他人咨询】独立会话：本次条件仅用于当前问答，切回“本人”时将立即清空，不会保存。
          </div>
        )}

        <div className={styles.conversationScroll}>
          {state.messages.length === 0 && !state.draft && !state.error ? (
            <section className={styles.welcomeBox}>
              <h1 className={styles.welcomeTitle}>政策通 · 核验式政策咨询</h1>
              <p className={styles.welcomeSubtitle}>
                基于人工审核通过的现行政策原文回答，支持逐条核对出处与按需追问。无需填写个人资料即可直接提问。
              </p>
              <div className={styles.sampleGrid}>
                {SAMPLE_PROMPTS.map((q) => (
                  <button
                    key={q}
                    type="button"
                    className={styles.sampleCard}
                    onClick={() => send(q)}
                  >
                    {q}
                  </button>
                ))}
              </div>
            </section>
          ) : (
            <div className={styles.thread}>
              {state.messages.map((msg, idx) => (
                <div key={msg.id} className={styles.turnGroup}>
                  <div className={styles.userBubble}>{msg.userText}</div>
                  {renderCommittedResult(msg.id, msg.result, idx === state.messages.length - 1)}
                </div>
              ))}

              {state.draft && (
                <div className={styles.turnGroup} data-testid="streaming-turn">
                  <div className={styles.userBubble}>{state.draft.userText}</div>
                  <div className={styles.answerCard}>
                    <div className={styles.progressRow} data-testid="stream-progress">
                      <span className={styles.pulseDot} />
                      <span>
                        {state.draft.stage
                          ? STAGE_LABELS[state.draft.stage] ?? '正在核验政策条款…'
                          : '正在建立安全连接…'}
                      </span>
                    </div>

                    {state.draft.facts.length > 0 &&
                      renderFactGroups(
                        state.draft.requestId,
                        state.draft.facts,
                        state.draft.citations,
                      )}

                    <div className={styles.verifyingNotice}>个人适用结论核验中…</div>
                  </div>
                </div>
              )}

              {state.error && (
                <div className={styles.errorBanner} data-testid="consult-error">
                  <div className={styles.errorHeader}>
                    <AlertCircle size={16} />
                    <span>{state.error.message}</span>
                  </div>
                  <div className={styles.errorMeta}>
                    <span>错误码：{state.error.code}</span>
                    <span>请求号：{state.error.requestId}</span>
                  </div>
                  {state.error.retryable && state.lastSubmittedPayload && (
                    <button
                      type="button"
                      className={styles.retryBtn}
                      onClick={regenerate}
                      data-testid="btn-regenerate"
                    >
                      <RefreshCw size={14} />
                      <span>重新生成</span>
                    </button>
                  )}
                </div>
              )}

              {state.status === 'cancelled' && (
                <div className={styles.cancelledBanner} data-testid="consult-cancelled">
                  <span>已停止本次生成。</span>
                  {state.lastSubmittedPayload && (
                    <button type="button" className={styles.retryBtn} onClick={regenerate}>
                      <RefreshCw size={14} />
                      <span>重新生成</span>
                    </button>
                  )}
                </div>
              )}
            </div>
          )}
        </div>

        {/* Fixed bottom capsule composer */}
        <form className={styles.composerBar} onSubmit={handleSubmit}>
          <div className={styles.composerInner}>
            <input
              type="text"
              className={styles.composerInput}
              placeholder="输入您想核验的政策问题（请勿包含身份证号、银行卡号或完整手机号）"
              value={inputText}
              onChange={(e) => setInputText(e.target.value)}
              data-testid="consult-input"
              aria-label="政策咨询输入框"
            />
            {isStreaming ? (
              <button
                type="button"
                className={styles.stopBtn}
                onClick={stop}
                data-testid="consult-stop-btn"
              >
                <Square size={14} />
                <span>停止</span>
              </button>
            ) : (
              <button
                type="submit"
                className={styles.sendBtn}
                disabled={!inputText.trim()}
                data-testid="consult-send-btn"
              >
                <Send size={15} />
                <span>发送</span>
              </button>
            )}
          </div>
        </form>
      </main>

      {/* Right Evidence Reader (410px desktop / Radix Drawer < 1060px) */}
      <EvidenceReader isNarrow={isNarrow} />
    </div>
  );
}
