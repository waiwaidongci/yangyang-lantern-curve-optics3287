# 纸灯罩折叠几何打样选样

弦月社区活动站四人纸样组，制作节庆纸灯罩的无灯源展示外壳的纯后端工作流。纸样员量折面展开宽度、压扁高度、弹回弧长和边缘偏差。固定半径会冲淡密排平折样，又容易丢掉几何分散的弧折样。疏漏直到合页拼接时才暴露。把不同密度的几何家族和游离纸样交给拼接工位，按架位容量领用代表样或重新量弧。

## 本机启动

```bash
cp .env.example .env
python3 -c 'import pathlib,secrets; p=pathlib.Path(".env"); s=p.read_text(); p.write_text(s.replace("replace-with-a-random-string-of-32-or-more-characters",secrets.token_hex(32))); p.chmod(0o600)'
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18311/healthz
curl --fail http://127.0.0.1:18311/api/workflow
```

直接访问 API 使用端口 19311，通过网关使用 18311，PostgreSQL 映射至 17811。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `xianyue-paperfold-S12.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-lantern-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/lantern-paper-fold-profiles` 定位 `xianyue-paperfold-S12.csv`。自有批次通过 `POST /api/lantern-paper-fold-profiles` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 OPTICS 可达性密度聚类 指标 `holdout_supported_share`。门槛为 ≥ 0.70，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18311/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-lantern-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 容量约束交接

审批通过后，`GET /api/runs/{id}/release/shade-template-checks?capacity=5` 生成本班次计划。
容量接受 0–500 的整数。容量为 0 时交接项为空，同时保留本批的需求摘要。下游可用返回的输入 SHA-256 定位源批次。

纸样组记录六套模板的几何尺寸，样本中兼有集中平折形、松散大弧形和少量游离样。值班员导入 `xianyue-paperfold-S12.csv` 对应的 JSON，再向纸样拼接工位发布需实物带去的样片号。

模型以展开跨度、压扁高度和弧长相对跨度的比例及边缘偏差为特征，通过拟合样本的中位数和四分位距缩放。OPTICS 按密度可达距离构造排序，邻域搜索上限为 0.85 个标准化距离单位，再按 xi 提取形态家族。对未参与拟合的样片，计算到各家族成员的最近距离除以该家族由核心距离统计导出的支持半径，取最小比例，只有比例不超过 1 的样片归入家族。门槛为留出已归组占比。若弧长小于跨度、压扁高度超过跨度，或聚类不足两个家族，作业失败。拟合最多取 420 条，所有样本均估计支持度。

`capacity` 计纸样架位。优先用能代表各家族的实物样片填满不同家族，再在余下位置中优先安排边缘偏差较大的游离样。模板系列已安排得较少的样片优先入余位。同一工位可用参考样与游离样对照重测。

检查容量为 0、5、覆盖全部候选时的装架变化，核对两个及以上家族至少各一件有参考样可供带去，并用不可能的几何尺寸验证失败记录。

## 跨班族互认与量弧签收接续

每批（一个导入批次）只认一份获批分群：即该批次一个 `succeeded` 且经 reviewer `approve` 的运行报告。族号 `F1/F2…` 只在该运行内有意义，所有族引用都是 `(run_id, family)`，不存在全局族号。

同一张纸样（批次内唯一的样片 `id`，即随实物流转的样片号）在两个获批分群中都归入真实家族（非 `unassigned`）时，两个 `(批, 族)` 才构成一条**互认链接**，共享样片就是互认凭据；互认图由运行报告与更正记录实时推导，可跨班接续前班的量弧签收。

- `GET /api/recognition/graph`（别名 `/api/recognition/mutual-recognitions`、`/api/mutual-recognitions`）返回全部族节点、互认链接（含见证样片）、连通分量与同批双族冲突标记；`GET /api/runs/{run_id}/mutual-recognitions` 给出单批视图。
- `POST /api/runs/{run_id}/handoffs` 为该批家族物化待签交接单（body 可传 `{"families":["F1"]}`、`{"family":"F1"}`、`{"capacity":5}` 或空体表示全部家族；幂等）。`GET /api/runs/{run_id}/handoffs` 列出交接单及其实时互认状态。
- 互认连通分量一旦牵到**同一批的两个族**，分量内所有相关待签交接自动置为 `stopped`（`stop_reason=same_batch_family_conflict`），签收返回 `409 recognition_conflict`。
- 迟到的认错记录用 `POST /api/recognition/corrections`（或 `POST /api/runs/{run_id}/recognition-corrections`）提交 `{run_id, sample_id, wrong_family?, reason}`；更正撤掉该样片的错认边并立即重算：冲突消解后，仍有有效互认的 `stopped` 交接恢复为 `pending`，失去全部互认的保持停止（`stop_reason=no_mutual_recognition`）。
- 前班对某族的原量弧签收用 `POST /api/handoffs/{order_id}/sign` 提交 `{"credential":{"measurements":[{"sample_id":"…","arc_after_open_mm":239.0}]}}`，落单时冻结量弧凭据与当时的认族凭据快照，单据为 `kind=original`。
- 本班沿互认接续前班签收用 `POST /api/handoffs/{order_id}/continue`（body `{"source_order_id":<前班原单或转签单>}`，别名 `/transfer`；另有 `POST /api/runs/{run_id}/family-handoffs/continue` 按 `{family, source_order_id}` 接续）。落单在同一把互认咨询锁内重验当前互认：链接已被更正撤掉时返回 `409 mutual_recognition_required`，交接保持待签。更正与签收并发时据此串行化。
- 转签单 `kind=transfer` 不产生新的量弧凭据：其 `arc_credential` 从链路根的原单复制并带 `provenance`，`root_order_id` 始终指向最初的原单。`GET /api/handoffs/{order_id}` 回读单据与 `original_credential`；`GET /api/handoffs/{order_id}/credential` 按原单回读当时冻结的认族凭据与量弧凭据。已签单据不可重复签收（`409 handoff_already_signed`），其历史快照不因后续更正改变。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `template_series` | 类别字符串 |
| `span_mm` | 20–900 |
| `collapsed_mm` | 1–300 |
| `arc_after_open_mm` | 20–1500 |
| `edge_offset_mm` | 0–50 |

调优字段为 `xi`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发使用 Python 3.11.2，容器构建时验证补丁版本。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
