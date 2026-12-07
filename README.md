# 矿产资源开采审批调度服务

接收矿区登记、开采方案与安全核查请求，分配可过期的审批租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 争议签收与独立复核

安全检查（`safety`）仍是后续提交结论的办理入口；争议复核在其上增加一层“争议案 + 签收凭据 + 范围结清”工作流，实现见 `backend/app/dispute_feature.py`（兼容导入名 `app.review_feature`），数据保存在 `backend/runtime/dispute_review.sqlite3`，每次新增签收同步写入 `audit` 审计日志。

典型办理链（身份字段同时接受中文键与英文键，如 `审计员`/`auditor`/`operator`）：

```sh
# 1. 原检查人甲登记原安全结论（既有入口），得到 entry.id
curl -X POST http://127.0.0.1:8000/api/intake/safety -H 'Content-Type: application/json' \
  -d '{"矿区编号":"ZONE-01","审查日期":"2026-12-01","审查项目":"排水核查","审查结论":"排水不合格","整改项":"整改排水沟槽","审查员":"甲"}'

# 2. 登记争议号并锚定原安全检查
curl -X POST http://127.0.0.1:8000/api/disputes -H 'Content-Type: application/json' \
  -d '{"safety_id":6,"争议号":"ZD-2026-001"}'

# 3. 独立复核审计员乙争议签收：只提交原争议号与已现场核验的结论/证据范围，返回原回执
curl -X POST http://127.0.0.1:8000/api/disputes/sign -H 'Content-Type: application/json' \
  -d '{"争议号":"ZD-2026-001","审计员":"乙","核验结论":"原排水证据不合格","证据范围":["原排水证据"]}'

# 4. 甲通过既有 /api/intake/safety 补送同一整改项的新检查记录（结论可冲突）

# 5. 从现有安全检查入口查询：原范围可否先结清、哪份补料待独立复核、结清条件
curl http://127.0.0.1:8000/api/safety/6/dispute
curl http://127.0.0.1:8000/api/disputes/ZD-2026-001

# 6. 仅凭据归属复核人乙可复核补料并结清（甲或其他经办人返回 403；补料未复核结清返回 409）
curl -X POST http://127.0.0.1:8000/api/disputes/ZD-2026-001/close -H 'Content-Type: application/json' \
  -d '{"operator":"乙","scope":"original","decision":"维持原结论，先结清原范围"}'
curl -X POST http://127.0.0.1:8000/api/disputes/ZD-2026-001/review -H 'Content-Type: application/json' \
  -d '{"operator":"乙","safety_id":7,"conclusion":"补料复核合格","verdict":"复核合格"}'
curl -X POST http://127.0.0.1:8000/api/disputes/ZD-2026-001/close -H 'Content-Type: application/json' \
  -d '{"operator":"乙","safety_id":7}'

# 7. 结清后重新提交原签收仍返回同一份原回执；回执可按回执号/争议号查得
curl -X POST http://127.0.0.1:8000/api/disputes/sign -H 'Content-Type: application/json' \
  -d '{"争议号":"ZD-2026-001","审计员":"乙","核验结论":"原排水证据不合格","证据范围":["原排水证据"]}'
curl http://127.0.0.1:8000/api/disputes/ZD-2026-001/receipt
```

关键约束：原检查人不能签收或确认本人登记的争议结论、对复核决定只读（403）；后续复核/结清按签收凭据确定的归属人核验，越权经办不能改动已核对的证据范围；重复签收（含结案后重提）幂等返回原回执且不重复写审计；补送检查仅按“同一矿区 + 同一整改项”关联，只能用于它实际覆盖的整改项；原范围可凭签收时已核验结论先结清，冲突补料须经归属复核人独立复核后才能结清，全部在范围材料结清后争议案才结案。路由同时提供 `/api/dispute/...`、`/api/review/disputes/...`、`/api/receipts/{回执号}` 等别名，测试见 `backend/tests/test_dispute_review.py`。
