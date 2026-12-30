# 政策通（Policy Agent）— I1 基线实现

面向个人信息查询者与政策管理员的核验式民生政策助手。I1 以海南住房公积金（支付物业费提取、租房提取）为验证边界，完成“公开原文录入 → 原文核验 → 双模型独立提取与交叉复核 → 人工分级裁决 → 索引构建与发布/撤回 → 混合检索问答、动态追问与原文高亮核验”的完整闭环。

> **重要声明**：默认本地环境运行在 `DEMO_MODE=true` + `PROVIDER_MODE=stub` 隔离模拟配置下，仅使用 `tests/fixtures` 虚构条款（S1–S4，模拟甲/乙/丙区，基准时钟 `2030-01-10`），不代表真实政策口径，亦不代替主管部门作最终资格认定。

## 当前进度

- [x] 需求分析与 PRD V1.0（`docs/PRD.md`）
- [x] V2 高保真交互原型（`docs/prototype-design-v2.md`）
- [x] I1 技术方案落地与核心业务闭环开发（严格遵循 `TECH_SPEC v1.3`）
- [x] I1 本地离线回归（Q01–Q20、E01–E24、三次咨询 Playwright E2E、Nginx SSE 联调）
- [ ] 真实外部模型 API（DeepSeek / DashScope）与 R 组人工核验原件冒烟验证
- [ ] 腾讯云目标主机实机部署与容量/费用压测

## 核心模块路径

| 模块 | 路径 | 职责边界 |
|---|---|---|
| 前端咨询与流客户端 | `web/src/api/{common.ts,http.ts,streamClient.ts,services.ts}`、`web/src/api/stream/{parseSse.ts,protocol.ts}` | 普通 REST（Axios + TanStack Query + OpenAPI TS 类型）与手写增量 SSE 解析/Zod 协议校验/超时重试客户端分离 |
| 前端工作区与状态 | `web/src/features/consult/{ConsultPage.tsx,useChatStream.ts,reducer.ts}`、`web/src/features/reader/{EvidenceReader.tsx,readerStore.ts}` | 本次会话状态与本人/代问隔离（纯 Reducer）、阅读器共享选择与竞态取消（Zustand 无持久化）、桌面右栏与窄屏 Radix Drawer |
| 前端政策库与管理台 | `web/src/features/policies/`、`web/src/features/review/` | 公开政策搜索/详情/效力标注；管理员登录、原文录入、段落核验、风险分级审核队列、A/B 并排裁决、发布与撤回 |
| 后端录入与快照 | `server/app/ingest/service.py` | 静态 HTML（HTTPX + BeautifulSoup/lxml + SSRF/白名单校验/禁重定向）与文本型 PDF（pdfplumber + 扫描件/乱码检测）、不可变快照与码点定位 |
| 后端审查图与审核 | `server/app/review/{graph.py,service.py}` | LangGraph `StateGraph` 双模型独立提取（`extract_a`/`extract_b` 并行汇合 `align`）→ 条件交叉复核 → 限定词覆盖反查 → 人工逐条/批量决定 |
| 后端版本与发布 | `server/app/publication/service.py` | 审核状态与业务效力分离推导、行锁发布事务、未来替换边界控制、同事务撤回与集合退役、公开证据校验 |
| 后端混合检索 | `server/app/retrieval/service.py` | jieba 领域词典 + `BM25Okapi` 与 `pgvector` 1024 维余弦精确搜索并行召回、纯函数 `fuse_rrf`、精排下标校验与降级、`rule_groups` 清单补全 |
| 后端咨询与流推送 | `server/app/consult/{service.py,templates.py}` | 事项/地区识别、PII 拦截、受控条件依赖模板与多轮更正级联、`consultation_attempts` 原子去重、FastAPI `EventSourceResponse`、发布态二次复验 |
| 后台任务与供应商 | `server/app/jobs/worker.py`、`server/app/providers/`、`server/app/auth/` | `FOR UPDATE SKIP LOCKED` 租约与 30s 续租、Argon2id 会话/CSRF/Origin/幂等键、DeepSeek/DashScope 真实适配器与离线确定性桩 |
| 样例、契约与部署 | `tests/fixtures/mock_corpus.py`、`schemas/`、`evals/`、`deploy/` | S1–S4 隔离种子、OpenAPI 与 SSE JSON Schema、Nginx 禁缓冲配置、Docker Compose |

## 快速开始（Windows PowerShell）

### 前置依赖

- Node.js 22+（本机验证版本 `v22.22.1`；生产镜像 `node:22-alpine`）+ `pnpm 10+`
- Python 3.12+（本机验证版本 `3.13.14`；生产镜像 `python:3.12-slim`）+ `uv`
- PostgreSQL 16/17 + `pgvector` 扩展（本机开发通过 WSL2 Ubuntu PostgreSQL 16 + pgvector 验证；容器部署见 `deploy/docker-compose.yml` 的 `pgvector/pgvector:pg17`）

### 1. 环境配置与安装

```powershell
Copy-Item .env.example .env
# 按本机数据库地址修改 .env 中的 DATABASE_URL 与 TEST_DATABASE_URL
.\tasks.ps1 setup
.\tasks.ps1 migrate
.\tasks.ps1 seed-demo
```

### 2. 启动本地服务（三个终端）

```powershell
# 终端 1：API 服务（Windows 自动启用 SelectorEventLoop 以兼容 psycopg3 异步）
cd server; uv run python -m app.run_api

# 终端 2：后台 Worker 进程
cd server; uv run python -m app.jobs.worker

# 终端 3：前端开发服务器
cd web; pnpm run dev
```

访问 `http://127.0.0.1:5173`（管理后台默认模拟账号 `admin` / `Admin123456!`，生产部署请用 `uv run python -m app.auth.cli --login <user> --password <pass>` 创建）。

### 3. 检查与测试命令

```powershell
# 静态检查（ruff / mypy / tsc / eslint）+ 前端单元测试（Vitest）+ 生产构建
.\tasks.ps1 check

# 后端 Q01–Q20、E01–E22 与 Code Review 缺陷测试（隔离测试库，不清空开发库）
.\tasks.ps1 eval-fixture

# 独立可复现 RAG Benchmark（区分 synthetic 模拟集与 real 真实集）
.\tasks.ps1 benchmark
# 真实样本模板（无样本时如实输出 N/A，不伪造分数）
cd server; uv run python ..\evals\benchmark.py --dataset ..\evals\datasets\real_r_template.json

# 三次咨询主线 Playwright 端到端测试（需先执行 .\tasks.ps1 seed-unpublished 并启动 API/Worker/Web）
.\tasks.ps1 seed-unpublished
.\tasks.ps1 test-e2e

# Nginx SSE 流式首帧时序验证（需启动 Nginx 与 API，并先执行 .\tasks.ps1 seed-demo）
cd server; uv run python ..\evals\verify_nginx_sse.py

# 重新导出 OpenAPI 并同步生成前端 TS 类型
.\tasks.ps1 export-openapi
```

### 4. 容器部署、备份与恢复

```powershell
# 启动单机四容器（db + api + worker + nginx）
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml exec api alembic upgrade head
docker compose -f deploy/docker-compose.yml exec api python -m app.auth.cli --login admin --password "<strong-password>"

# 同步备份数据库与不可变原文卷（建议每日保留 7 份）
docker compose -f deploy/docker-compose.yml exec -T db pg_dump -U policy_tong -Fc policy_tong > backup_$(Get-Date -Format yyyyMMdd).dump
# 恢复演练
Get-Content -Raw -Encoding Byte backup_YYYYMMDD.dump | docker compose -f deploy/docker-compose.yml exec -T db pg_restore -U policy_tong -d policy_tong --clean --if-exists
```

## 设计取舍、已知限制与外部未验证项

1. **工具链差异记录**：本机已安装 Node `v22.22.1`、Python `3.13.14`、WSL2 Ubuntu PostgreSQL `16` + `pgvector` 与 Nginx `1.24`，而 `deploy/` 容器镜像面向 `python:3.12-slim` 与 `pgvector/pgvector:pg17`；本机 Docker Desktop 服务未启动，因此本地集成测试在 WSL2 PostgreSQL + Nginx 上完成，`docker compose up` 尚未在实机运行。
2. **外部真实服务未验证**：本轮开发未提供 DeepSeek / 百炼真实 API 密钥、R 组公开原件及腾讯云目标主机。真实适配器已按第 9.1 节实现连接超时、退避重试与熔断逻辑，但真实模型输出质量、双模型互补性、检索真实召回率与费用账单均标为**未验证**，不以离线桩结果替代。
3. **迭代边界（仅 I1）**：按文档冻结范围，未实现 I2（完整新旧对比、订阅与通知）和 I3（长期画像记忆、银行客户经理工作视角）。详细测试矩阵与回归结果见 [`evals/REGRESSION_REPORT_I1.md`](evals/REGRESSION_REPORT_I1.md)。
