# 手摇纸带琴裁接工坊 —— 纸带借还工作台

在原有「建档 → 排版 → 错孔上报 → 补段裁接 → 完工确认」流程上，新增纸带
**借出 / 归还**闭环：排练室借走纸带期间，工坊暂停开剪，但错孔照常登记，
归还后按原规则统一重排。

## 启动（Docker Compose）

```bash
docker compose up --build -d
# 打开 http://localhost:8000
```

- 数据库落在命名卷 `tape-data`（容器内 `/data/tape.db`），容器重启后
  借还记录、错孔、方案全部保留。
- 健康检查：`GET /healthz`。

本地无 Docker 时也可直接运行：

```bash
pip install -r requirements.txt
python app.py            # 或 gunicorn --bind 0.0.0.0:8000 app:app
```

## 借还业务规则与对应接口

| 规则 | 实现 |
| --- | --- |
| 建档后仅「在库且无待修错孔」可借出，登记领用人并发借条 | `POST /api/loans/lend`，不满足条件返回 409；借条号 `JT-0001` 顺序生成 |
| 借出期间照收错孔，提示应联系哪位领用人 | `POST /api/report`：借出时只登记不重排，错孔关联借条，响应与工作台均显示领用人/联系方式 |
| 借出期间锁参数、暂停发待剪清单和完工确认 | `/api/plan`、`/api/replan`、`/api/patches/<id>/complete` 在借出时返回 409 |
| 凭借条号归还，按原规则重排 | `POST /api/loans/return`：先收回并定格在册错孔，再调用原有 DP 排程 |
| 归还与报错交错：已登记错孔全部进入裁接流程 | 归还时点统一汇总 `active` 错孔快照（`return_defect_columns`）后重排 |
| 重排无解或出错也照样收回，保留错孔并提示可重排 | 收回记录先提交；无解走撤清单逻辑，异常回滚重排事务但不动收回记录；`/api/replan` 可重试 |
| 重复归还只返回原回执，后来借出的纸带照旧 | 同借条号再次归还返回 `duplicate=true` 与首次完全一致的回执，不触发重排 |
| 重启后可查借还记录 | 借还/错孔关联均持久化在 SQLite；`GET /api/state`、`GET /api/loans/<借条号>` 可查 |

## 自测

```bash
python tests/selftest_loans.py
```

9 个用例覆盖：借出护栏、借出锁定、期间报错联系人、归还碰上报错进入裁接、
重排无解收回、重排异常收回、重复归还原回执 + 再次借出、重启持久化、
未知借条与数据重置。另外包含旧库（无 `loans` 表 / `defects.loan_id` 列）
自动迁移验证。
