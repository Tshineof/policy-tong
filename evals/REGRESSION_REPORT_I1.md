# 政策通 I1 统一质量验收、工程回归与交付报告

**更新日期**：2026-12-30 · **基线**：TECH_SPEC v1.3 · **分支**：`feture/all_init`（PR #1）
**本地验证环境**：Windows 11 + Python 3.13.14 (`uv`) + Node 22.22.1 (`pnpm`) + WSL2 Ubuntu PostgreSQL 16 + `pgvector`
**CI 隔离环境**：GitHub Actions `ubuntu-latest` + Python 3.12 (`uv`) + Node 22 (`pnpm`) + `pgvector/pgvector:pg17` + 四容器 Docker Compose + Playwright Chromium
**受限演示服务器环境**：独立单机 Ubuntu 24.04 LTS + Docker Engine 29.1.3 + Docker Compose 2.40.3（四容器 `db / api / worker / nginx`，Nginx 仅监听本机回环并通过 SSH 隧道受限访问，明确标识为模拟演示环境）
**测试模式**：`PROVIDER_MODE=stub`、`DEMO_MODE=true`（专项生产隔离测试验证 `APP_ENV=production` + `DEMO_MODE=false`）、固定时钟 `2030-01-10 10:00 Asia/Shanghai`（Q13/VER02 切换至 `2030-01-11`）。

> 本报告严格区分**离线模拟回归 / 受限演示环境实测（已执行）**与**真实付费大模型 / 海南公开原件真实评测 / 公网正式环境发布（未执行，单独列报）**。

---

## 1. 独立 Code Review 发现的缺陷与 TDD 修复汇总

所有缺陷均按“先写复现失败测试（RED）→ 修复实现 → 全量回归（GREEN）”闭环处理，未削弱任何断言，且完整保留前端 SSE 核心模块（`parseSse.ts` / `protocol.ts` / `streamClient.ts`）供后续自主深入学习。

| # | 问题类别 | 涉及模块 | 实质缺陷 | 修复内容 | 验证测试 |
|---|---|---|---|---|---|
| 1 | 真实模型适配器空实现 / 缺结构修复重试 | `server/app/providers/real.py` | `RealConsultModelProvider` 未发起真实 `/chat/completions` 调用；`OpenAICompatReviewProvider` 缺少 1 次 JSON/Schema 修复重试。 | 完整实现异步 HTTP 调用、JSON 围栏清理、非编造约束与 1 次结构修复重试，并验证 401 不重试与连续 5 次 503 触发熔断。 | `test_defect1_*` (**PASS**) |
| 2 | `DEMO_MODE=false` 测试地区泄露 | `server/app/consult/templates.py`、`router.py`、`ConsultPage.tsx` | 关闭演示模式时仍暴露 `TEST_A/B/C` 地区及模拟横幅。 | 拆分 `PRODUCTION_REGIONS`（`460000`）与 `DEMO_REGIONS`（`TEST_A/B/C`），前端严格依据 `/api/v1/meta` 同步。 | `test_defect2_*` (**PASS**) |
| 3 | 硬编码业务阈值越界 | `server/app/consult/service.py` | 未检查 `RuleGroup.rule_key/rule_version` 即套用 S1 三期贷款阈值。 | 受控条件模板严格绑定已审核 `rule_key` + `rule_version == "v1"`，未映射版本回退纯条款与待核实清单。 | `test_defect3_*` (**PASS**) |
| 4 | 合成后证据引用与防编造守卫不足 | `server/app/consult/service.py` | 缺少统一后置校验拦截编造电话、获批承诺及无依据输出项。 | 新增 `verify_result_payload`，剔除无依据项并拦截原文未出现热线及审批承诺。 | `test_defect4_*` (**PASS**) |
| 5 | 追问上限与独立 `check_evidence` 缺失 | `server/app/consult/service.py`、`retrieval/service.py` | 未封顶 3 次追问；缺少独立 `check_evidence`；`expand_groups` 未复核来源核验态。 | 增加 `MAX_CLARIFY_SLOTS = 3` 与动态冲突槽位；暴露 `check_evidence` 并校验 `RevisionSource` + `Source.verification == "verified"`。 | `test_defect5_*` (**PASS**) |
| 6 | Worker 租约失活覆写风险 | `ingest/service.py`、`retrieval/service.py`、`worker.py` | 租约过期重领后旧 Worker 晚到可能覆写任务终态。 | 增加 `expected_lease_token` 的 `FOR UPDATE` 前置与提交前复验守卫。 | `test_defect6_*` (**PASS**) |
| 7 | 日期核验误退役索引 & 即时替换旧集未退役 | `review/service.py`、`publication/service.py` | 仅改 `validity_verified` 误清空 `ready` 索引；即时替换旧版未同事务退役旧活跃集。 | 仅在影响清单字段变更时退役 `ready` 索引；即时替换时同事务退役失效旧活跃集（未来替换继续保留至生效前一日）。 | `test_defect7_*` (**PASS**) |
| 8 | `PROVIDER_MODE=real` 缺密钥静默回退 `stub` | `server/app/providers/registry.py` | 配置 `PROVIDER_MODE=real` 但未填 API Key 时静默降级为桩模型，存在生产误跑假模型风险。 | 强制校验 `DEEPSEEK_API_KEY` 与 `DASHSCOPE_API_KEY`（及双路不同 `model_id`），缺失立即抛出 `RuntimeError`，禁止静默回退。 | `test_defect8_*` (**PASS**) |
| 9 | 生产环境防污染与弱密钥守卫不完整 | `server/app/core/config.py`、`seeds.py`、`clock.py`、`main.py`、`worker.py` | `seeds.py` 原用 `and` 守卫存在绕过漏洞；生产模式缺少 `DEMO_MODE`/`FIXED_CLOCK_ISO`/弱 `SESSION_SECRET` 启动校验。 | `seeds.py` 改为 `not demo_mode or app_env == "production"` 硬拒绝；新增 `Settings.validate_runtime_config()` 与 `effective_demo_mode`，并在 `production` 下忽略 `FIXED_CLOCK_ISO`。 | `test_defect9_*`、`test_production_mode_*` (**PASS**) |
| 10 | 否定阈值解析误判冲突 & 既有测试弱断言 | `server/app/consult/templates.py`、`three_consultations.spec.ts`、`test_q01_q20_regression.py`、`test_e01_e22_faults.py` | “不够三期只剩两期”被误判为 `[2, 3]` 冲突；E08 Playwright 测试仅打开 `/policies` 未实际点击抽屉与按 Escape；两处后端测试使用宽泛 `pytest.raises(Exception)`。 | 区分否定比较阈值与断言期数并识别“没还完/背着房贷”；补齐 E08 窄屏抽屉真实点击与 Escape 断言；收紧后端异常断言为 `AppError` 及明确错误码。 | `NEG03`、Playwright E2E、`test_q18`、`test_e05` (**PASS**) |

---

## 2. 工程可观测性与日志脱敏

新增轻量级模块 `server/app/core/observability.py`（无外部重型依赖），打通全链路：
- **`request_id` 全链路传播**：HTTP 中间件写入 `X-Request-ID` 响应头并绑定 `ContextVar`；SSE 咨询流绑定 `body.request_id`；外部模型 HTTP 请求自动透传 `X-Request-ID`；后台 Worker 绑定 `job:<job_id>`。
- **结构化指标记录**：
  - 检索五阶段耗时：`bm25_ms`、`dense_ms`、`rrf_ms`、`rerank_ms`、`expand_ms` 与 `degraded_reasons`。
  - 模型调用：`provider`、`operation`、`model_id`、`latency_ms`、`prompt_tokens`、`completion_tokens`、`total_tokens`、`estimated_cost_cny`、`retries`、`breaker_state`（`closed/open/half_open`）、`degraded_reason`。
  - Worker 任务：`worker_job_started` / `worker_job_finished` / `worker_job_failed`（含 `attempt`、`latency_ms`、`status`）。
- **强制隐私与密钥脱敏**：日志统一经过 `sanitize_log_payload` / `redact_text`，自动屏蔽 `question` / `query` / `reply` / `password` / `api_key` / `authorization` / `cookie` / `csrf_token` 字段并正则脱敏身份证号、银行卡号、手机号、邮箱、Bearer 与 `sk-` 密钥；Nginx 采用 `policy_tong_redacted` 仅记录 `$uri`。

---

## 3. 五阶段对照 RAG Benchmark 评测结果（严格区分模拟集与真实集）

独立评测入口：[`evals/benchmark.py`](../evals/benchmark.py)（或 `.\tasks.ps1 benchmark`）

### 3.1 模拟样本五阶段对照（`i1-synthetic-ablation-v2`，`dataset_type=synthetic`，`PROVIDER_MODE=stub`）

样本规模：**28 条**（覆盖同义改写、无关键词命中、相似政策干扰、数值边界、否定条件、例外条款、跨地区/跨版本冲突、证据缺失、提示词注入），活跃候选单元数：**30 条**（S1–S4 + 18 条配套办事指引干扰条款，确保排序充分竞争）。完整明细见 [`evals/benchmark_synthetic_latest.md`](./benchmark_synthetic_latest.md)。

| 对照阶段 | Recall@5 | Recall@20 | MRR | 关键证据完整率 | 阶段耗时 P50 / P95 (ms) |
|---|---|---|---|---|---|
| **A. BM25 词面召回** | 82.6% (19/23) | 91.3% (21/23) | 0.6476 | 78.3% (18/23) | 1.0 / 1.65 |
| **B. 向量语义召回 (Dense)** | 91.3% (21/23) | 100.0% (23/23) | 0.9324 | 87.0% (20/23) | 1.0 / 2.0 |
| **C. 混合召回 + RRF** | 91.3% (21/23) | 100.0% (23/23) | 0.8482 | 87.0% (20/23) | 2.0 / 3.0 |
| **D. 混合 + RRF + 精排 (Rerank)** | **95.7% (22/23)** | Top-5 Groups | **0.9435** | 87.0% (20/23) | 13.0 / 14.65 |
| **E. 完整流水线 (+ 条款组补全)** | **95.7% (22/23)** | Top-5 Groups | **0.9435** | **95.7% (22/23)** | 42.0 / 45.65 |

- **端到端综合指标**：通过率 **96.4% (27/28)**；引用支持率 **100.0% (54/54, ungrounded=0)**；跨版本/跨地区/跨事项禁止泄露数 **0**；预期行为符合率 **100.0% (28/28)**；进程内首事件耗时 P50=`0.02ms` / P95=`0.04ms`，总耗时 P50=`52.17ms` / P95=`53.60ms`。
- **失败与阶段救回归因**：
  - `SYN01`、`SYN02`、`Q10`（`lexical_vocabulary_mismatch`）：BM25 未在 Top-5 命中，由向量召回与精排成功救回。
  - `DIST01`（`semantic_recall_miss`）：纯向量未在 Top-5 命中，由 BM25 + 混合 RRF 补齐。
  - `Q04`、`EXP01`（`distractor_crowding_recovered_by_expansion`）：精排阶段因单组代表/干扰项挤出例外条款导致证据不全，由阶段 E 条款组补全完整恢复。
  - `Q01`（`evidence_completeness_gap`，**真实失败案例，如实保留**）：无槽位关键词的泛概览提问“甲区物业费提取主要讲什么？”在 18 条同事项配套指引干扰下，离线桩向量未能将 `ownership`/`loan`/`frequency` 全部挤进 Top-5；接入真实语义重排模型或概览核心条款加权后可进一步提升。

### 3.2 真实样本评测（`real` — R 组海南公积金公开原件模板）

执行 `evals/benchmark.py --dataset evals/datasets/real_r_template.json`：状态 **`NO_SAMPLES`**，样本数 `0`，全部指标诚实输出 **`N/A (0/0)`**，禁止伪造或复用旧成绩。

---

## 4. 自动化测试与 GitHub Actions CI 实际结果

### 4.1 测试覆盖与质量审计结果
- **后端集成、回归、并发、恢复与可观测性测试**：**45/45 PASS**
  - `test_q01_q20_regression.py`（20/20）：Q01–Q20 业务回归
  - `test_e01_e22_faults.py`（10/10）：E01–E22 / T11 异常与状态机测试
  - `test_code_review_defects.py`（9/9）：Code Review Defect #1–#9 专项复现测试
  - `test_concurrency_recovery_observability.py`（6/6）：10 并发 Worker `SKIP LOCKED` 认领、过期租约恢复与旧 Worker 围栏、失败建库零残余、并发即时替换事务一致性、`request_id` 传播/重试/Token/费用/脱敏验证、生产隔离验证
- **前端静态检查、单测与生产构建**：`tsc --noEmit`、`eslint`、**16/16 Vitest**（E06/E07/E08/E12/E14/E15/E17/E23/E24）、`vite build` 全部通过。
- **测试审查结论**：后端测试全部运行在真实 PostgreSQL + `pgvector` 与真实 FastAPI/LangGraph/Retrieval 管道上（仅 HTTP 外部模型调用在单测中以 `respx` 模拟响应协议，避免触发付费 API）；已修复 E08 Playwright 弱断言与两处宽泛异常捕获。

### 4.2 GitHub Actions CI 运行记录（[`.github/workflows/ci.yml`](../.github/workflows/ci.yml)）

| Commit | 触发方式 | CI 运行链接 | 结果 |
|---|---|---|---|
| `579ac81` | Push (`feture/all_init`) | <https://github.com/Tshineof/policy-tong/actions/runs/52784594047> | **3/3 Jobs PASS** |
| `579ac81` | Pull Request #1 | <https://github.com/Tshineof/policy-tong/actions/runs/52784602094> | **3/3 Jobs PASS** |

涵盖 3 个并行 Job：
1. `Backend Lint, Typecheck & PGVector Integration Tests`：`ruff`、`mypy`、`alembic`、45 项 pytest、五阶段 Benchmark（`synthetic` + `real`）、OpenAPI 漂移校验。
2. `Frontend Typecheck, Lint, Unit Tests & Production Build`：`tsc`、`eslint`、16 项 Vitest、`vite build`。
3. `Docker Compose, Backup/Restore, Prod Guard & Playwright E2E`：四容器构建启动、健康检查、Nginx SSE + `X-Request-ID`、数据库备份与隔离恢复演练、生产隔离守卫校验、以及 **Playwright Chromium 核心业务 E2E（发布前/发布后/撤回后三次咨询 + E08 窄屏抽屉点击与 Escape + `/policies` 硬刷新）**。

---

## 5. 受限演示服务器部署与部署后实际验收结果

部署架构：独立目录、独立容器与独立数据卷（`db` / `api` / `worker` / `nginx`，全部配置 `restart: unless-stopped`），Nginx 仅监听本机回环 `127.0.0.1:8080`（通过 SSH 隧道受限访问），不暴露数据库、API 与 Worker 端口，使用强随机 `SESSION_SECRET`、`POSTGRES_PASSWORD` 及非默认管理员凭据。运维、备份、恢复与回滚手册见 [`deploy/DEPLOYMENT.md`](../deploy/DEPLOYMENT.md)。

| 验收项 | 实际结果 | 验证摘要 |
|---|---|---|
| 首页与前端深层路由刷新 | **PASS** | `/`、`/policies`、`/admin/login`、`/admin/reviews` 均返回 HTTP 200 与 React 挂载点 |
| 服务健康检查与环境元数据 | **PASS** | `/health/live` ok；`/health/ready` `pgvector=true`、`cosine_probe=0.0`、`migration=20261229_0001`；`/meta` 明确标识 `demo_mode=true`、`provider_mode=stub` |
| 管理员安全登录 | **PASS** | 默认 `admin`/`Admin123456!` 返回 401 拒绝；强随机管理员账号登录成功并签发 HttpOnly Cookie + CSRF Token |
| 政策录入、Worker 异步解析与人工核验 | **PASS** | 上传验收测试稿 -> Worker 解析出段落 -> 管理员核验通过（`verified`） |
| 双模型审核工作流（离线桩模型） | **PASS** | 异步 LangGraph 执行双路提取并进入 `in_review` |
| 审批、pgvector 建库与发布 | **PASS** | 勾选效力日期、批量审批 -> Worker 构建 `ready` 向量索引 -> 发布为 `published` |
| Nginx SSE 流式传输与原文高亮定位 | **PASS** | `Content-Type: text/event-stream`、`X-Request-ID` 透传、`first_ms=12.3ms < eof_ms=1126.68ms`、命中句精准高亮 |
| 动态多轮追问 | **PASS** | 专项贷款追问第 1 轮返回 `clarify`（`balance_periods`），第 2 轮回复 `3` 后准确返回 `answer` |
| 撤回与旧引用 410 拦截 | **PASS** | 撤回临时验收稿后旧引用返回 HTTP 410 `PUBLICATION_WITHDRAWN`，新咨询返回 `insufficient` |
| 日志脱敏抽查 | **PASS** | `api` / `nginx` 容器日志中未出现任何用户查询明文标记 |
| 数据库备份与隔离恢复实测 | **PASS** | `backup_db.sh` 生成带 SHA-256 的 `.dump`；`restore_db.sh` 恢复至独立校验库通过 `pgvector`/`alembic`/表计数核验后清理临时库 |
| 容器重启后数据与原文持久化 | **PASS** | 四容器全量重启后 `blobs` 卷文件数（5→5）与公开政策（4 条）完整保留，容器恢复 `healthy` |
| 宿主机端口安全复查 | **PASS** | 仅 `127.0.0.1:8080` 监听，无任何数据库/API/Worker 公网暴露 |

---

## 6. 尚未完成事项与真实阻塞原因（不计入通过）

| 项目 | 状态 | 真实阻塞原因与后续动作 |
|---|---|---|
| DeepSeek / 百炼真实模型 API 联调与真实费用核算 | **未执行** | 尚未提供并授权配置 `DEEPSEEK_API_KEY` 与 `DASHSCOPE_API_KEY`；按要求禁止调用未经授权的付费 API。配置密钥并将 `PROVIDER_MODE=real` 后即可启用真实模型（缺密钥会直接报错，不会静默回退）。 |
| R 组海南住房公积金真实公开原件入库与评测 | **未执行** | 尚未导入并人工核验真实官方政策原件，`real` 数据集为 `NO_SAMPLES`。 |
| HTTPS 正式域名接入与公网生产模式上线 | **未执行** | 当前无已备案域名与 TLS 证书，按要求首次部署采用本机回环 + SSH 隧道受限演示环境，未开放公网访问。 |
