# 政策通 I1 质量验收、缺陷修复与工程回归报告

**更新日期**：2026-12-30 · **基线**：TECH_SPEC v1.3 · **分支**：`feture/all_init`（PR #1）
**本地测试环境**：Windows 11 + Python 3.13.14 (`uv`) + Node 22.22.1 (`pnpm`) + WSL2 Ubuntu PostgreSQL 16 + `pgvector` + Nginx 1.24
**CI 隔离环境**：GitHub Actions `ubuntu-latest` + Python 3.12 (`uv`) + Node 22 (`pnpm`) + `pgvector/pgvector:pg17` + Docker Compose（四容器 `db / api / worker / nginx`）
**测试模式**：`PROVIDER_MODE=stub`、`DEMO_MODE=true`（Defect #2 专项测试验证 `DEMO_MODE=false`）、固定时钟 `2030-01-10 10:00 Asia/Shanghai`（Q13 切换至 `2030-01-11`）。

> 本报告严格区分**离线模拟回归（已执行）**与**真实外部服务/目标主机验证（未执行，待条件具备后单独验收）**。

---

## 1. 独立 Code Review 发现的问题与测试先行修复记录

所有缺陷均先编写失败复现测试（`server/tests/test_code_review_defects.py`），再修复实现并跑通全量回归，未削弱任何断言，且保留 SSE 前端核心模块（`parseSse.ts` / `protocol.ts` / `streamClient.ts`）结构不变。

| # | 问题类别 | 涉及模块 | 发现的实质缺陷 | 修复内容 | 复现与验证测试 |
|---|---|---|---|---|---|
| 1 | 真实模型适配器空实现 / 缺少结构修正重试 | `server/app/providers/real.py` | `RealConsultModelProvider.parse_intent_and_facts` 与 `compose_summary` 为空实现，未调用真实 `/chat/completions`；`OpenAICompatReviewProvider` 缺少第 9.1 节要求的“结构校验失败最多修正一次”逻辑。 | 完整实现 `RealConsultModelProvider` 异步 HTTP 调用、JSON 围栏清理、非编造系统约束及异常兜底；在 `OpenAICompatReviewProvider` 增加一次结构修正重试，并用 `respx` 验证 401 不重试与连续 5 次 503 触发熔断。 | `test_defect1_real_consult_provider_and_review_schema_repair_and_circuit_breaker` (**PASS**) |
| 2 | 模拟数据污染正式配置 | `server/app/consult/templates.py`、`server/app/api/router.py`、`web/src/features/consult/ConsultPage.tsx` | `DEMO_MODE=false` 时 `/api/v1/meta` 与地区识别仍暴露虚构 `TEST_A/B/C` 模拟区；前端默认将 `demo_mode` 回退为 `true` 且默认选 `TEST_A`。 | 拆分 `PRODUCTION_REGIONS` 与 `DEMO_REGIONS`，非演示环境仅暴露真实地区编码（`460000`）；前端根据 `/api/v1/meta` 同步默认地区，仅在 `demo_mode === true` 时展示模拟横幅。 | `test_defect2_demo_mode_false_isolates_mock_regions` (**PASS**) |
| 3 | 硬编码模拟业务规则未受审核映射约束 | `server/app/consult/service.py` | 贷款单项判断直接按 `group_id == "loan"` 触发 S1 三期阈值模板，未按第 6.4 节检查 `RuleGroup.rule_key / rule_version`，导致缺少审核映射的新版本也可能误套模拟阈值。 | 将权属、贷款、频次受控模板严格绑定至已审核 `RuleGroup.rule_key` + `rule_version == "v1"`；未映射版本自动退回纯核验条款展示与待核实清单。 | `test_defect3_unmapped_rule_group_does_not_apply_hardcoded_s1_threshold` (**PASS**) |
| 4 | 回答后置引用与防编造校验不足 | `server/app/consult/service.py` | 组合输出缺少统一的后置校验函数，若真实模型编造热线电话、承诺获批或生成无据断言，缺乏强制拦截与降级回退。 | 新增 `verify_result_payload`：逐条核验 `citations` 与 `items` 的 `claim_id / evidence_id` 归属（剔除无据项），拦截原文未出现的电话/热线与获批承诺并回退安全摘要。 | `test_defect4_result_verifier_drops_ungrounded_items_and_blocks_fabricated_hotlines` (**PASS**) |
| 5 | 多轮追问上限与独立 `check_evidence` 接口缺失 | `server/app/consult/service.py`、`server/app/retrieval/service.py` | 未强制执行第 6.3 节“连续三次仍不足则汇总已知与待核实项”；冲突澄清硬编码 `balance_periods`；未暴露独立的 `check_evidence` 函数，且 `expand_groups` 未复检来源核验态。 | 增加 `MAX_CLARIFY_SLOTS = 3` 追问封顶与按冲突槽位动态生成选项；在 `retrieval/service.py` 暴露 `check_evidence(...)` 并在 `expand_groups` 校验 `RevisionSource` 归属与 `Source.verification == "verified"`。 | `test_defect5_max_three_clarifications_cap_and_check_evidence_api` (**PASS**) |
| 6 | 后台任务租约丢失覆盖写风险 | `server/app/ingest/service.py`、`server/app/retrieval/service.py`、`server/app/jobs/worker.py` | `execute_ingest_job` 与 `execute_build_index_job` 提交终态前未加锁复核 `lease_token`，超时重领后旧 Worker 晚到可能覆盖新任务状态。 | 传入 `expected_lease_token`，在任务开始与最终提交事务内 `FOR UPDATE` 复验 `state == 'running'` 且 `lease_token` 匹配，不匹配立即回滚放弃写入。 | `test_defect6_lease_loss_blocks_stale_ingest_and_build_index_commit` (**PASS**) |
| 7 | 审核日期核验误清已就绪索引 & 即时替换旧集未退役 | `server/app/review/service.py`、`server/app/publication/service.py` | `patch_revision` 仅勾选 `validity_verified` 时也会将 `ready` 索引置为 `retired`，导致先批后核日期时发布报 `INDEX_NOT_READY`；即时替换旧版时旧活跃集未同事务退役。 | 仅在影响索引清单的字段（`summary / claims / rule_groups / source_ids`）变更时退役 `ready` 索引；发布替换时，仅当旧版当日效力不再为 `current` 时退役其活跃集（未来替换继续保留旧版至生效日前一日）。 | `test_defect7_patch_validity_verified_preserves_ready_index` (**PASS**) |
| 8 | Docker 构建顺序与 Nginx 隐私日志隐患 | `deploy/Dockerfile.server`、`deploy/docker-compose.yml`、`deploy/nginx.conf` | `Dockerfile.server` 在 `COPY server/` 前执行 `uv pip install .` 会导致 hatchling 打包失败；`nginx.conf` 使用 `main` 日志格式会记录查询串；`compose` 强依赖 `.env` 文件存在。 | 调整 `Dockerfile.server` 先复制源码再安装；新增 `policy_tong_redacted` 日志格式仅记 `$uri` 禁记查询串与 Cookie；`compose` 将 `.env` 设为 `required: false` 并等待 `api` 健康后再启 `nginx`。 | CI `Docker Compose Build, Health & Nginx SSE Smoke` (**PASS**) |

---

## 2. 工程质量、测试与 CI 实际运行结果

### 2.1 GitHub Actions CI（隔离测试库 + 四容器 Docker 实测）

- **Workflow 配置**：[`.github/workflows/ci.yml`](../.github/workflows/ci.yml)（Push 与 Pull Request 自动触发）
- **Push 运行记录（`59400ad`）**：<https://github.com/Tshineof/policy-tong/actions/runs/52776846794> — **全部 3/3 Jobs PASS**
- **Pull Request #1 运行记录**：<https://github.com/Tshineof/policy-tong/actions/runs/52776846981> — **全部 3/3 Jobs PASS**

| CI Job | 覆盖内容 | 结果与耗时 |
|---|---|---|
| `Backend Lint, Typecheck & PGVector Integration Tests` | Python 3.12 + `uv --frozen`、`ruff`、`mypy`、`alembic upgrade head`（隔离 `pgvector/pgvector:pg17`）、37 项 pytest、模拟 Benchmark、OpenAPI 漂移校验 | **PASS**（1m29s / 1m40s） |
| `Frontend Typecheck, Lint, Unit Tests & Production Build` | Node 22 + `pnpm --frozen-lockfile`、`tsc --noEmit`、`eslint`、16 项 Vitest、`vite build` | **PASS**（23s / 30s） |
| `Docker Compose Build, Health & Nginx SSE Smoke` | `docker compose config`、四容器（`db / api / worker / nginx`）实际构建启动、`alembic` 迁移、种子初始化、`/health/live` & `/health/ready`、SPA 深链 `/policies`、容器内 Nginx SSE 首帧实测（`first_ms=33.18ms`, `eof_ms=881.73ms`, `saw_done=True`） | **PASS**（1m20s / 1m6s） |

### 2.2 本地检查与端到端验证

| 检查项 | 执行命令 | 实际结果 |
|---|---|---|
| 后端静态检查 (`ruff` + `mypy`) | `cd server && uv run ruff check app tests ..\evals && uv run mypy app` | **PASS**（0 errors，32 source files） |
| 后端集成与回归测试 | `cd server && uv run pytest -v` | **PASS**（**37/37**，含 Q01–Q20、E01–E05/E09–E11/E15–E16/E18–E22/T11、Defect #1–#7） |
| 前端静态检查、单测与生产构建 | `cd web && pnpm run typecheck && pnpm run lint && pnpm run test && pnpm run build` | **PASS**（**16/16** Vitest，0 errors，构建 3.84s） |
| 三次咨询主线 Playwright E2E（Vite 代理） | `cd web && pnpm run test:e2e` | **PASS**（2/2 用例，11.7s，3 次独立 `request_id`） |
| 三次咨询主线 Playwright E2E（本地 WSL Nginx + `dist`） | `$env:E2E_BASE_URL="http://172.22.159.174:8080"; cd web && pnpm run test:e2e` | **PASS**（2/2 用例，11.4s） |
| 本地 WSL Nginx SSE 首帧时序实测 | `cd server && uv run python ..\evals\verify_nginx_sse.py` | **PASS**（`headers=9.06ms`，`first_event=9.19ms`，`EOF=41.33ms`，`first_before_eof=True`） |

---

## 3. 基础 Benchmark 评测结果（严格区分模拟集与真实集）

独立评测入口：[`evals/benchmark.py`](../evals/benchmark.py)（或 `.\tasks.ps1 benchmark`）

### 3.1 模拟样本基线（`synthetic` — 隔离测试库 S1–S4，`PROVIDER_MODE=stub`）

完整明细见 [`evals/benchmark_synthetic_latest.md`](./benchmark_synthetic_latest.md) 与 [`evals/benchmark_synthetic_latest.json`](./benchmark_synthetic_latest.json)。

| 指标 | 实测结果（`dataset_type=synthetic`，样本数 N=15） |
|---|---|
| Recall@5 | **100.0% (12/12)** |
| Recall@20 | **100.0% (12/12)** |
| MRR（RRF 粗排首命中倒数排名均值） | **0.9167**（Q12/Q13 粗排第 2 位、精排提升至第 1 位） |
| 关键证据完整率（Critical Evidence Completeness） | **100.0% (12/12)** |
| 引用支持率（Citation Support Rate） | **100.0% (32/32)**，无依据断言数 `ungrounded=0` |
| 预期行为符合率（`answer / clarify / insufficient`） | **100.0% (15/15)** |
| 首事件耗时（进程内流生成） | mean `0.03ms`，P50 `0.03ms`，P95 `0.04ms` |
| 端到端总耗时（进程内含混合检索） | mean `29.54ms`，P50 `37.11ms`，P95 `39.50ms` |

### 3.2 真实样本评测（`real` — R 组海南公积金公开原件模板）

执行命令：`cd server && uv run python ..\evals\benchmark.py --dataset ..\evals\datasets\real_r_template.json`

| 指标 | 实测结果（`dataset_type=real`，样本数 N=0） |
|---|---|
| 状态 | **`NO_SAMPLES`**（尚未完成 R 组原始发布机关文件人工核验与入库，禁止伪造或复用旧项目数据） |
| Recall@5 / Recall@20 / MRR / 关键证据完整率 / 引用支持率 / 耗时 | 全部如实输出 **`N/A (0/0)`** |

---

## 4. Q01–Q20 与 E01–E24 覆盖汇总

- **Q01–Q20**（`server/tests/test_q01_q20_regression.py`）：**20/20 PASS**
- **E01–E05、E09–E11、E15–E16、E18–E22、T11**（`server/tests/test_e01_e22_faults.py`）：**10/10 PASS**
- **E06、E07、E08、E12、E14（与 `eventsource-parser` 逐字节对照）、E15、E17、E23、E24（200 帧回放）**（`web/tests/unit/*.test.{ts,tsx}`）：**16/16 PASS**
- **Code Review 缺陷专项测试（Defect #1–#7）**（`server/tests/test_code_review_defects.py`）：**7/7 PASS**

---

## 5. 尚未完成事项与外部阻塞（单独列报，不计入通过）

| 项目 | 当前状态 | 阻塞原因与后续动作 |
|---|---|---|
| DeepSeek / 百炼真实模型 API 冒烟 | **未验证** | 未配置付费 API 密钥（`DEEPSEEK_API_KEY` / `DASHSCOPE_API_KEY`）。真实适配器已通过 `respx` HTTP 协议与熔断重试测试，接入密钥后需设 `PROVIDER_MODE=real` 执行非敏感样例探测并记录真实延迟、输出质量与账单费用。 |
| R 组（海南公积金 3–5 份公开原件）真实评测 | **未验证** | 尚未获取并人工核对原始发布机关文件，待入库并填入 `evals/datasets/` 真实数据集后重跑 `benchmark.py`（单独报告，不与 `synthetic` 混报）。 |
| 本机 Windows Docker Desktop 启动 | **本机受阻 / CI 已实测通过** | 本地 Windows 宿主机 `com.docker.service` 处于停止状态，未在本地桌面启动容器；已在 GitHub Actions `ubuntu-latest` CI 环境完成四容器（`db / api / worker / nginx`）实际构建、迁移、健康探针与 Nginx SSE 流式端到端实测通过。 |
| 腾讯云目标主机实机部署 | **按要求暂不执行** | 本轮不部署到腾讯云，不开放公网访问。 |
