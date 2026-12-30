import { useQuery } from '@tanstack/react-query';
import { BookOpen, Search } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router-dom';
import { fetchMeta, listPublicPolicies } from '../../api/services';
import styles from './Policies.module.css';

const EFFECT_LABELS: Record<string, string> = {
  current: '当前有效',
  future: '尚未生效',
  replaced: '已被替代',
  expired: '已过有效期',
  repealed: '已废止',
  unverified: '效力待核实',
};

export function PoliciesPage() {
  const [q, setQ] = useState('');
  const [region, setRegion] = useState('');
  const [effect, setEffect] = useState('');

  const metaQuery = useQuery({
    queryKey: ['meta'],
    queryFn: ({ signal }) => fetchMeta(signal),
  });

  const policiesQuery = useQuery({
    queryKey: ['policies', { q, region, effect }],
    queryFn: ({ signal }) =>
      listPublicPolicies(
        {
          q: q.trim() || undefined,
          region: region || undefined,
          effect: effect || undefined,
        },
        signal,
      ),
  });

  return (
    <div className={styles.page}>
      <header className={styles.topNav}>
        <div className={styles.navLeft}>
          <BookOpen size={18} />
          <strong>政策通 · 公开政策库</strong>
          {(metaQuery.data?.demo_mode ?? true) && (
            <span className={styles.demoTag}>模拟测试环境</span>
          )}
        </div>
        <div className={styles.navLinks}>
          <Link to="/">返回政策咨询</Link>
          <Link to="/admin/reviews">管理审核台</Link>
        </div>
      </header>

      <main className={styles.container}>
        <div className={styles.filterBar}>
          <div className={styles.searchWrap}>
            <Search size={16} />
            <input
              type="text"
              placeholder="按政策题名或文号搜索…"
              value={q}
              onChange={(e) => setQ(e.target.value)}
              className={styles.searchInput}
              data-testid="policy-search-input"
            />
          </div>

          <select
            value={region}
            onChange={(e) => setRegion(e.target.value)}
            className={styles.select}
            aria-label="按地区筛选"
          >
            <option value="">全部地区</option>
            {(metaQuery.data?.regions ?? []).map((r) => (
              <option key={r.code} value={r.code}>
                {r.label}
              </option>
            ))}
          </select>

          <select
            value={effect}
            onChange={(e) => setEffect(e.target.value)}
            className={styles.select}
            aria-label="按效力状态筛选"
          >
            <option value="">全部状态</option>
            <option value="current">当前有效</option>
            <option value="future">尚未生效</option>
            <option value="replaced">已被替代</option>
            <option value="repealed">已废止</option>
          </select>
        </div>

        {policiesQuery.isPending && <p className={styles.empty}>正在加载已发布政策…</p>}
        {policiesQuery.isError && <p className={styles.error}>加载政策列表失败，请稍后重试。</p>}

        {policiesQuery.data && policiesQuery.data.items.length === 0 && (
          <p className={styles.empty}>暂无匹配的已发布政策。</p>
        )}

        <div className={styles.cardList}>
          {policiesQuery.data?.items.map((item) => (
            <article key={item.revision_id} className={styles.card} data-testid="policy-card">
              <div className={styles.cardTop}>
                <Link to={`/publications/${item.revision_id}`} className={styles.cardTitle}>
                  {item.title}
                </Link>
                <span
                  className={`${styles.badge} ${
                    item.effect === 'current'
                      ? styles.badgeOk
                      : item.effect === 'future'
                        ? styles.badgeFuture
                        : styles.badgeWarn
                  }`}
                >
                  {EFFECT_LABELS[item.effect] ?? item.effect}
                </span>
              </div>
              {item.summary && <p className={styles.cardSummary}>{item.summary}</p>}
              <div className={styles.cardMeta}>
                <span>地区：{item.region_code}</span>
                <span>事项：{item.matter_code}</span>
                {item.issuer && <span>发布机构：{item.issuer}</span>}
                {item.valid_from && (
                  <span>
                    {item.effect === 'future' ? `将于 ${item.valid_from} 生效` : `生效日：${item.valid_from}`}
                  </span>
                )}
              </div>
              <div className={styles.cardActions}>
                <Link to={`/publications/${item.revision_id}`}>查看已审核解读与原文</Link>
                <Link to={`/?region=${encodeURIComponent(item.region_code)}`}>带事项继续咨询</Link>
              </div>
            </article>
          ))}
        </div>
      </main>
    </div>
  );
}
