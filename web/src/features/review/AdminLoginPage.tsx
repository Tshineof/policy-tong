import { useQueryClient } from '@tanstack/react-query';
import { ShieldCheck } from 'lucide-react';
import { FormEvent, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { ApiError } from '../../api/common';
import { loginAdmin } from '../../api/services';
import styles from './Admin.module.css';

export function AdminLoginPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [login, setLogin] = useState('admin');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      await loginAdmin(login.trim(), password);
      await queryClient.invalidateQueries({ queryKey: ['session'] });
      navigate('/admin/reviews', { replace: true });
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        setError(err.message);
      } else {
        setError('登录失败，请稍后重试。');
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className={styles.loginPage}>
      <div className={styles.loginCard}>
        <div className={styles.loginBrand}>
          <ShieldCheck size={24} />
          <h1>政策通 · 管理员登录</h1>
        </div>
        <p className={styles.loginSubtitle}>仅限政策管理员录入、双模型审查、人工裁决及发布操作。</p>

        <form onSubmit={handleSubmit} className={styles.loginForm}>
          <label className={styles.field}>
            <span>管理员账号</span>
            <input
              type="text"
              value={login}
              onChange={(e) => setLogin(e.target.value)}
              required
              data-testid="admin-login-input"
            />
          </label>
          <label className={styles.field}>
            <span>密码</span>
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              data-testid="admin-password-input"
            />
          </label>
          {error && (
            <div className={styles.errorBox} data-testid="admin-login-error">
              {error}
            </div>
          )}
          <button
            type="submit"
            className={styles.primaryBtn}
            disabled={submitting}
            data-testid="admin-login-submit"
          >
            {submitting ? '登录中…' : '登录管理台'}
          </button>
        </form>

        <div className={styles.loginFooter}>
          <Link to="/">返回居民咨询</Link>
        </div>
      </div>
    </div>
  );
}
