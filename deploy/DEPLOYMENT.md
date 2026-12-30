# 政策通（Policy Tong）I1 部署、环境隔离、健康检查与回滚手册

本文档面向单机 Docker Compose 部署架构（`db` / `api` / `worker` / `nginx`），严格落实环境隔离、隐私脱敏、数据持久化与可回滚要求。

---

## 1. 环境隔离矩阵

| 配置项 | `dev`（本机开发） | `demo`（受限演示） | `test`（CI / 隔离回归） | `production`（正式环境） |
|---|---|---|---|---|
| `APP_ENV` | `dev` | `demo` | `test` | `production` |
| `DEMO_MODE` | `true` | `true`（页面显式横幅标识） | `true` | **`false`（强制，否则启动拒绝）** |
| `FIXED_CLOCK_ISO` | 可选 | `2030-01-10T02:00:00Z` 或空 | `2030-01-10T02:00:00Z` | **必须为空（强制）** |
| `PROVIDER_MODE` | `stub` | `stub`（无密钥时明确标识模拟） | `stub` | `real`（缺密钥即报错，禁止静默回退） |
| `SESSION_SECRET` | 本地占位 | **>=32 字节随机密钥** | CI 隔离密钥 | **>=32 字节随机密钥（强制）** |
| `COOKIE_SECURE` | `false` | HTTPS 时 `true`，SSH 隧道 `false` | `false` | **`true`** |
| `NGINX_BIND_HOST` | `127.0.0.1` | `127.0.0.1`（SSH 隧道） | `127.0.0.1` | `127.0.0.1`（由 HTTPS 反向代理接入） |
| 模拟种子 `app.seeds` | 允许 | 允许（仅写入独立演示库） | 允许（隔离测试库） | **代码级硬拒绝（`RuntimeError`）** |

> **防污染硬性守卫**：
> 1. `Settings.validate_runtime_config()` 在 `APP_ENV=production` 启动 `api` / `worker` 时自动校验：`DEMO_MODE=false`、`FIXED_CLOCK_ISO` 为空、`SESSION_SECRET` 非默认且不少于 32 字符。
> 2. `PROVIDER_MODE=real` 且缺少 `DEEPSEEK_API_KEY` 或 `DASHSCOPE_API_KEY` 时直接抛出异常，**绝不静默回退至 `stub`**。
> 3. `DEMO_MODE=false` 时 `/api/v1/meta` 仅暴露真实地区（`460000` 海南省），屏蔽 `TEST_A/B/C`，`app.seeds` 拒绝写入模拟数据。
> 4. 数据库（5432）、FastAPI（8000）、Worker 均不映射宿主机端口，仅在 Docker `internal` 网络内互通。

---

## 2. 首次部署与日常启停

```bash
# 1. 进入独立部署目录（示例：/opt/policy-tong）
cd /opt/policy-tong

# 2. 准备 .env（chmod 600，绝不提交至 Git）
cp .env.example .env
chmod 600 .env
# 按需填入强随机 SESSION_SECRET、POSTGRES_PASSWORD、PUBLIC_ORIGIN、APP_ENV、DEMO_MODE 等

# 3. 构建镜像并启动数据库（务必传入 --env-file .env 读取仓库根目录配置）
docker compose --env-file .env -f deploy/docker-compose.yml up -d --build db

# 4. 执行数据库迁移
docker compose --env-file .env -f deploy/docker-compose.yml run --rm api alembic upgrade head

# 5. 启动全部服务（均配置 restart: unless-stopped）
docker compose --env-file .env -f deploy/docker-compose.yml up -d --build

# 6. （仅限 demo 环境）初始化管理员与演示样本（切勿在正式库执行！）
#    注意：务必使用自定义强管理员密码，禁止使用默认密码。
docker compose --env-file .env -f deploy/docker-compose.yml exec -T api \
  python -m app.seeds --mode published_all --admin-login <ADMIN_USER> --admin-password '<STRONG_PASSWORD>'
```

### 日常运维命令
- 查看容器状态：`docker compose --env-file .env -f deploy/docker-compose.yml ps`
- 查看结构化日志（已脱敏，不含用户原文与密钥）：`docker compose --env-file .env -f deploy/docker-compose.yml logs -f --tail=100 api worker nginx`
- 停止服务（保留数据卷）：`docker compose --env-file .env -f deploy/docker-compose.yml stop`
- 重启服务：`docker compose --env-file .env -f deploy/docker-compose.yml restart api worker nginx`

---

## 3. 健康检查与 SSE 验证

1. **存活探针（Liveness）**：
   ```bash
   curl -fsS http://127.0.0.1:${NGINX_PORT:-8080}/api/v1/health/live
   ```
2. **就绪探针（Readiness，校验 PostgreSQL + `pgvector` 余弦算子 + `alembic_version`）**：
   ```bash
   curl -fsS http://127.0.0.1:${NGINX_PORT:-8080}/api/v1/health/ready
   ```
3. **环境元数据核对（确认 `demo_mode`、`provider_mode`、`regions` 符合预期）**：
   ```bash
   curl -fsS http://127.0.0.1:${NGINX_PORT:-8080}/api/v1/meta
   ```
4. **Nginx SSE 禁用缓冲与首帧时序校验**：
   - `deploy/nginx.conf` 已为 `/api/v1/consultations/stream` 配置 `proxy_buffering off`、`proxy_cache off`、`gzip off`、`X-Accel-Buffering: no` 与 `proxy_read_timeout 90s`。
   - 可运行 `NGINX_BASE_URL=http://127.0.0.1:8080 python3 evals/verify_nginx_sse.py` 确认首帧在 EOF 前流式到达且返回 `X-Request-ID`。

---

## 4. 数据库备份与恢复

脚本位置：[backup_db.sh](scripts/backup_db.sh) 与 [restore_db.sh](scripts/restore_db.sh)。

### 4.1 备份（建议每次升级前及每日定时执行）
```bash
# 在仓库根目录执行，生成 .dump 与 .sha256（权限 0600），默认保留 14 天
BACKUP_DIR=/opt/policy-tong-backups ./deploy/scripts/backup_db.sh
```
同时备份原文快照卷 `blobs`（如需）：
```bash
docker run --rm -v policy-tong_blobs:/data:ro -v /opt/policy-tong-backups:/out alpine \
  tar czf /out/blobs_$(date -u +%Y%m%dT%H%M%SZ).tar.gz -C /data .
```

### 4.2 非破坏性恢复演练（推荐上线前先验证）
```bash
./deploy/scripts/restore_db.sh /opt/policy-tong-backups/policy_tong_*.dump \
  --target-db policy_tong_restore_check
```

### 4.3 正式库回滚恢复（需先停 `api` 与 `worker`）
```bash
docker compose -f deploy/docker-compose.yml stop api worker
./deploy/scripts/restore_db.sh /opt/policy-tong-backups/policy_tong_<TIMESTAMP>.dump --confirm-overwrite
docker compose -f deploy/docker-compose.yml start api worker
curl -fsS http://127.0.0.1:${NGINX_PORT:-8080}/api/v1/health/ready
```

---

## 5. 更新与回滚流程（Runbook）

### 5.1 标准更新流程
1. 记录当前已运行 Commit：`git rev-parse HEAD > /opt/policy-tong-backups/last_good_commit.txt`
2. 执行数据库备份：`BACKUP_DIR=/opt/policy-tong-backups ./deploy/scripts/backup_db.sh`
3. 拉取已验证的明确 Commit：`git fetch origin && git checkout <VERIFIED_COMMIT_SHA>`
4. 重新构建并执行迁移：
   ```bash
   docker compose -f deploy/docker-compose.yml build api worker nginx
   docker compose -f deploy/docker-compose.yml run --rm api alembic upgrade head
   docker compose -f deploy/docker-compose.yml up -d
   ```
5. 执行第 3 节健康检查与 SSE 验证。

### 5.2 快速回滚流程
- **场景 A（仅应用层异常，未发生破坏性 Schema 变更）**：
  ```bash
  PREV_SHA="$(cat /opt/policy-tong-backups/last_good_commit.txt)"
  git checkout "$PREV_SHA"
  docker compose -f deploy/docker-compose.yml up -d --build api worker nginx
  curl -fsS http://127.0.0.1:${NGINX_PORT:-8080}/api/v1/health/ready
  ```
- **场景 B（包含数据库迁移或数据异常）**：
  1. 停止写流量：`docker compose -f deploy/docker-compose.yml stop api worker`
  2. 按 4.3 节恢复升级前备份快照（`restore_db.sh ... --confirm-overwrite`）
  3. 检出 `last_good_commit.txt` 并重启：`docker compose -f deploy/docker-compose.yml up -d --build api worker nginx`
  4. 校验 `/api/v1/health/ready` 与 `/api/v1/meta`。

---

## 6. 受限访问方式（无 HTTPS 域名时）

默认配置将 Nginx 绑定到服务器本机回环 `127.0.0.1:8080`，不向公网开放任何业务或管理端口。本地通过 SSH 端口转发安全访问：

```bash
ssh -N -L 8080:127.0.0.1:8080 <ssh-host-alias>
```
随后在本地浏览器访问 `http://127.0.0.1:8080`。
