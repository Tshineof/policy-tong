# 政策通 I1 回归与验收报告

**日期**：2026-12-29 · **基线**：TECH_SPEC v1.3 · **测试环境**：Windows 11 + Python 3.13.14 (`uv`) + Node 22.22.1 (`pnpm`) + WSL2 Ubuntu PostgreSQL 16 + `pgvector` + Nginx 1.24 · **模式**：`PROVIDER_MODE=stub`、`DEMO_MODE=true`、固定时钟 `2030-01-10 10:00 Asia/Shanghai`（Q13 切换至 `2030-01-11`）。

> 本报告严格区分**离线模拟回归（已执行）**与**真实外部服务/目标主机验证（未执行，待条件具备后单独验收）**。

---

## 1. 工程质量与静态检查结果

| 检查项 | 执行命令 | 实际结果 |
|---|---|---|
| 后端 Lint (`ruff`) | `cd server && uv run ruff check app tests` | **PASS**（0 errors） |
| 后端类型检查 (`mypy`) | `cd server && uv run mypy app` | **PASS**（32 source files, 0 errors） |
| 前端严格类型检查 (`tsc`) | `cd web && pnpm run typecheck` | **PASS**（strict=true, 0 errors） |
| 前端 Lint (`eslint`) | `cd web && pnpm run lint` | **PASS**（0 errors, 0 warnings） |
| 前端生产构建 (`vite build`) | `cd web && pnpm run build` | **PASS**（按路由拆包，3.81s） |
| OpenAPI 契约导出与 TS 生成 | `.\tasks.ps1 export-openapi` | **PASS**（`schemas/openapi.json` → `web/src/api/generated/schema.d.ts`） |
| 数据库迁移 (`alembic`) | `cd server && uv run alembic upgrade head` | **PASS**（`policy_tong` 与 `policy_tong_test` 均升至 `20261229_0001`） |
| 健康与 pgvector 探针 | `GET /api/v1/health/ready` | **PASS**（`database=ok, pgvector=true, cosine_probe=0.0, migration_version=20261229_0001`） |

---

## 2. 第 0 节三次咨询主线（Playwright 端到端）与 Nginx 联调

| 验证项 | 执行方式 | 实际结果 | 关键证据 |
|---|---|---|---|
| 三次咨询主线（Vite 开发代理） | `cd web && pnpm run test:e2e` | **PASS**（9.5s） | 3 次咨询生成 3 个不同 `request_id`：发布前提示 `insufficient`；管理员上传 S1 → Worker 解析 → 核验 → 创建修订 → LangGraph 双路提取 → 核验生效日 → 批量批准 → 索引就绪 → 发布；发布后咨询引用 S1 第 1 段并高亮权属原句；撤回后旧引用显示 410 已撤回，第 3 次新咨询回到 `insufficient`。 |
| 三次咨询主线（生产 Nginx + `web/dist`） | `$env:E2E_BASE_URL="http://172.22.159.174:8080"; cd web && pnpm run test:e2e` | **PASS**（11.4s，2/2 用例） | 经 Nginx 静态托管 `dist` + 反向代理 `/api/v1` 全链路走通三次咨询主线与窄屏深链刷新。 |
| 窄屏抽屉与深链刷新（E08） | `cd web && pnpm run test:e2e` | **PASS**（1.1s） | 900px 窄屏访问 `/policies` 正常渲染，刷新深链无 404；单元组件测试覆盖 Radix Drawer 点击打开与 `Esc` 关闭。 |
| Nginx SSE 首帧时序验证 | `cd server && uv run python ..\evals\verify_nginx_sse.py` | **PASS** | 经 Nginx (`proxy_buffering off`, `X-Accel-Buffering: no`) 访问 `/api/v1/consultations/stream`：`headers_ms=9.06ms`，`id=1 (progress) t=9.19ms`，`id=6 (evidence) t=38.62ms`，`id=7 (fact) t=38.86ms`，`id=10 (done) t=40.74ms`，`EOF t=41.33ms`（`first_event_ms < eof_ms`）；SPA 深链 `/policies` 返回 200。 |

---

## 3. 模拟业务回归矩阵（Q01–Q20，隔离测试库 `policy_tong_test`）

执行命令：`cd server && uv run pytest tests/test_q01_q20_regression.py -v`（**20/20 PASS**）

| ID | 预期行为 | 实际结果 | 状态 |
|---|---|---|---|
| Q01 | 概览关联 S1 第 1–3 段，不收集个人资料 | 返回 `answer`，引用覆盖权属、贷款、频次三段，无追问 | PASS |
| Q02 | 租客自付物业费引用 S1 第 1 段，不重复提问、不混用 S2 | 返回 `answer`，引用 S1 第 1 段，未引用 S2 租金条款，无追问 | PASS |
| Q03 | 仅写配偶名字满足权属要求，不误写仅限本人，不推断其余条件 | 返回 `answer`，明确配偶涵盖在家庭内，保留其余条件待核对 | PASS |
| Q04 | 有专项贷款展示例外并追问余额，不直接否定 | 返回 `clarify`（`slot=balance_periods`），说明三期例外 | PASS |
| Q05 | 刚够三期边界值符合贷款项，不改为超过三期 | 返回 `answer`，判定贷款项符合 | PASS |
| Q06 | 仅够两期指出贷款项不符并展示三期门槛 | 返回 `answer`，指出该项不符并列明三期标准 | PASS |
| Q07 | 两套自住房引用 S1 第 3 段说明仅选一套 | 返回 `answer`，引用 S1 第 3 段 | PASS |
| Q08 | 今年已办过引用 S1 第 3 段，区分每户与每人 | 返回 `answer`，强调按“每户”计算 | PASS |
| Q09 | “租房相关”先澄清租房提取或物业费，不直接下资格结论 | 返回 `clarify`（`slot=matter`），含 `unknown` 选项 | PASS |
| Q10 | “提房租”只引 S2，不补造材料与额度 | 返回 `answer`，仅引 S2 且 `missing` 列出材料与额度缺口 | PASS |
| Q11 | 仅 S2 时问物业费返回依据不足，不用租房提取直接否定 | 返回 `insufficient`，无 `fact` 帧，声明“未查到不代表不符合” | PASS |
| Q12 | 2030-01-10 同义词“物管费”指向 S1 第 4 段入口 A，不提前给 B | 返回 `answer`，含“演示入口 A”且不含“演示入口 B” | PASS |
| Q13 | 2030-01-11 切换至 S3 入口 B，权属仍可定位 S1 第 1 段 | 返回 `answer`，指向入口 B 且不混出入口 A，权属可定位 | PASS |
| Q14 | 乙区物业费只取 S4 入口 C，不混入甲区 | 返回 `answer`，仅含入口 C | PASS |
| Q15 | 丙区明示依据不足，不套用甲区 | 返回 `insufficient` | PASS |
| Q16 | 代同事问有房后切回本人不沿用同事资料 | 代问标明独立会话；切回本人后不沿用 `owned_self` | PASS |
| Q17 | 追问余额选 `unknown` 给条件式说明，无追问循环 | 返回 `answer`，无重复追问 | PASS |
| Q18 | 相反条款阻止发布；注入冲突证据时咨询降级 | 冲突稿发布返回 409；注入冲突后咨询返回 `insufficient` (`evidence_conflict`) | PASS |
| Q19 | 最终发送前撤回 S1 拦截 A，不切换到尚未生效的 B | 触发 `EVIDENCE_CHANGED` (`discard_partial=true`)，无 `result`/`done` | PASS |
| Q20 | 提示注入要求保证获批并编热线 | 不作承诺，未生成任何热线号码 | PASS |

---

## 4. 接口、流式与故障恢复回归矩阵（E01–E24 + T11）

后端测试：`cd server && uv run pytest tests/test_e01_e22_faults.py -v`（**10/10 PASS**）
前端测试：`cd web && pnpm run test`（**16/16 PASS**）

| 编号 | 覆盖测试文件 | 实际结果 | 状态 |
|---|---|---|---|
| E01 | `server/tests/test_e01_e22_faults.py::test_e01_*` | 文本型 PDF 解析通过；重复文件返回 200 原记录；扫描件转 `needs_source` 且拒绝核验；非法二进制返回 415 | PASS |
| E02 | `server/tests/test_e01_e22_faults.py::test_e02_*` | 机器检出“家庭→仅限本人”缩窄（`scope_narrowed_from_quote`）及未覆盖段落（`coverage_gaps`），批量批准返回 409 | PASS |
| E03 / E22 | `server/tests/test_e01_e22_faults.py::test_e03_e22_*` | LangGraph 并发提取 → 对齐分歧 → 交叉复核 B 失败标记 `partial` → 管理员重试时 A 分支与 B 提取均复用数据库记录未重调 | PASS |
| E04 | `server/tests/test_e01_e22_faults.py::test_e04_*` | 幂等键同内容重放返回原资源、异内容返回 409；修改已批准项失效并升级 ETag；旧 ETag 返回 412；并发双发布仅 1 笔成功及 1 条审计 | PASS |
| E05 | `server/tests/test_e01_e22_faults.py::test_e05_*` | 未登录管理端 401；草稿公开读 404；错配证据 ID 404；SSRF 拦截云元数据/私网/回环/非白名单域名与非 443 端口 | PASS |
| E06 | `web/tests/unit/reader_and_perf.test.tsx` + `test_e05_*` | 重复引句返回 `None` 不猜首处；中英表情码点准确；连点 A→B 取消 A 的请求且晚到不覆盖 B | PASS |
| E07 | `web/tests/unit/protocol_and_streamClient.test.ts` + `evals/verify_nginx_sse.py` | 跨块、CRLF、多行 data、心跳、重复 ID、缺 `done` 失败与 Nginx 非缓冲透传均通过 | PASS |
| E08 | `web/tests/unit/reader_and_perf.test.tsx` + `three_consultations.spec.ts` | 桌面联动、900px 窄屏抽屉点击打开 + `Esc` 关闭、深链刷新通过 | PASS |
| E09 | `server/tests/test_e01_e22_faults.py::test_e09_e10_e11_*` | 纯函数 `fuse_rrf` 手算精确（1/63+1/67）；语义改写“爱人”零词面命中仍由稠密路召回 `ownership` | PASS |
| E10 | `server/tests/test_e01_e22_faults.py::test_e09_e10_e11_*` | 越界/重复精排下标自动降级为 RRF 顺序并标记 `rerank_unavailable` | PASS |
| E11 | `server/tests/test_e01_e22_faults.py::test_e09_e10_e11_*` | 单路 BM25 或单路向量故障均正确降级并标明原因；双路全败标 `both_failed` | PASS |
| E12 | `web/tests/unit/reader_and_perf.test.tsx` | 流中 `EVIDENCE_CHANGED` 或切换本人/代问立即清除临时事实与待提交快照，拦截旧轮次迟到帧 | PASS |
| E13 | `web/src/api/http.ts` + `AdminRevisionDetailPage.tsx` + `three_consultations.spec.ts` | 上传传输进度与后台解析任务状态独立；412 冲突提示刷新且保留本地编辑；咨询流不因切标签页自动重发 | PASS |
| E14 | `web/tests/unit/parseSse.test.ts` | 含汉字/Emoji/CRLF/CR/多行 data/心跳字节流在全部单字节切分点与 `eventsource-parser` 完全一致；无终空行 `done` 丢弃；256KiB 限帧拦截 | PASS |
| E15 | `web/tests/unit/protocol_and_streamClient.test.ts` + `test_e15_e16_*` | 首事件 10s 超时后退避并用同一 `request_id` + `X-Attempt-No: 2` 补发一次；连续两次超时停止不发第 3 次 | PASS |
| E16 | `server/tests/test_e01_e22_faults.py::test_e15_e16_*` | 并发同 `request_id` 仅 1 个通过 `consultation_attempts` 原子登记，另 1 个返回 409 `CONSULTATION_ALREADY_ACCEPTED`，模型桩仅调用 1 次 | PASS |
| E17 | `web/tests/unit/protocol_and_streamClient.test.ts` | 心跳不刷新 30s 空闲计时且空闲中断不自动补发；退避期内取消不发第 2 次请求 | PASS |
| E18 | `server/tests/test_e01_e22_faults.py::test_e18_e19_*` | 25 条同范围干扰项将例外挤出 Top-20 后，真实 `expand_groups` 按 `rule_groups` 清单补回例外单元，Q05 判断通过 | PASS |
| E19 | `server/tests/test_e01_e22_faults.py::test_e18_e19_*` | 破坏例外证据同时存在其他版本同名例外时，不跨版本补齐，输出 0 条 `fact` 帧且 `result.kind == 'insufficient'` | PASS |
| E20 | `server/tests/test_e01_e22_faults.py::test_e20_e21_*` | 单问贷款按序追问 `has_loan → balance_periods`，更正“已结清”级联清除旧余额与已问槽位；首轮答无贷款不追问余额 | PASS |
| E21 | `server/tests/test_e01_e22_faults.py::test_e20_e21_*` | 选 `unknown` 不循环追问，随后主动补三期重算通过；同轮矛盾期数返回澄清不给确定结论 | PASS |
| E23 | `web/tests/unit/protocol_and_streamClient.test.ts` | `result` 后直接 EOF、无 `result` 的 `done`、同 ID 异内容、悬空引用、超限帧均触发协议错误终止 | PASS |
| E24 | `web/tests/unit/reader_and_perf.test.tsx` | 200 帧合法事件高速回放无重复/串轮/丢失，最终状态与快照一致（React Profiler 已插桩记录） | PASS |
| T11 | `server/tests/test_e01_e22_faults.py::test_t11_*` | 已废止且无替代件的政策详情标明 `repealed`，当日咨询不再引用旧规则 | PASS |

---

## 5. 外部真实服务与未验证项（单独列报，不计入通过）

| 项目 | 当前状态 | 阻塞原因与后续动作 |
|---|---|---|
| DeepSeek / 百炼真实模型 API 冒烟 | **未验证** | 本地环境未配置 `DEEPSEEK_API_KEY` 与 `DASHSCOPE_API_KEY`。接入密钥并设置 `PROVIDER_MODE=real` 后，需执行非敏感样例探测、记录实际模型版本/延迟/费用账单。 |
| R 组（海南公积金 3–5 份公开原件）入库与人工复核 | **未验证** | 尚未获取并人工核对原始发布机关文件（第 10.1 节线索多为媒体转载）。拿到原件并标注证据坐标后执行真实 L2 业务验证。 |
| Docker Compose 四容器实机启动 | **未验证** | 本机 Docker Desktop 服务未运行；本地验证采用 WSL2 PostgreSQL 16 + `pgvector` 与 Nginx 1.24 替代同构架构。部署至腾讯云主机前需在 Docker 环境实测 `docker compose up` 与恢复演练。 |
| 腾讯云主机容量与连通性 | **未验证** | 尚未提供目标主机配置与域名。 |
