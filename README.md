> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 积水泵房报修词典派单

排水热线坐席在系统中处理混有方言地名、编号和泵站俗称的汛期报修留言。分区域发布泵房旧称。防止相同短名串区，按积水级别和闸门到场能力排序。系统给出已交叉核对排水分区的值守班组交接卡。

## 启动

```sh
docker compose up -d --build
docker compose exec -T app gullydesk status
docker compose exec -T app gullydesk demo
docker compose exec -T app pytest -q
```

本机接口 [API 文档](http://localhost:18201/docs)。服务使用一个本地 SQLite 数据库，Docker 卷 `desk-state` 保存发布和业务回执。`demo` 使用临时库执行开库、提交、变更、复查和切换五步，打印 JSON。演示数据的业务时钟为 2030 年 6 月 5 日。

## 操作

```sh
docker compose exec -T app gullydesk dispatch --from sample_data/first-pump-request.json --groups pump-desk
docker compose exec -T app gullydesk history
docker compose exec -T app gullydesk publish --from sample_data/pump-change-notice.json
docker compose exec -T app gullydesk switch --generation 1 --cursor 2
```

`publish` 接受 `--from -` 读取标准输入。退出码 2 表示业务字段无法验证，3 表示游标或幂等标记冲突，4 表示输入文件或状态库不可用。JSON 回执的主列表为 `dispatch_crews`。在已有数据的库中发布时，应先读取 `status` 并更新变更单里的 `expected_cursor`。

本地 Python 3.12 也可直接运行 `pip install -r requirements.txt`、`pip install --no-deps -e .`、`gullydesk seed` 和 `gullydesk demo`。默认数据库路径 `state/gullydesk.sqlite`，可用环境变量 `APP_DB` 或 CLI `--db` 指定。

## HTTP 入口

`POST /pump/dispatch` 接收查询。读取当期回执用 `GET /pump/receipts/{identity}?scope=west-gate`。同一通来电的补报在请求里带 `conversation`，系统按轮次继承已问清的地点和事实；`GET /pump/calls/{conversation}?scope=west-gate` 按轮次回读整条来电的派单和签收。写操作 `POST /pump/publications` 和 `POST /pump/edition-switch` 需要值班凭据。设置 `.env` 的 `APP_OPERATOR_TOKEN` 及授权组 `APP_OPERATOR_GROUPS` 后重建服务，传 `Authorization: Bearer <值班凭据>`。预览样例所需业务授权组为 `pump-desk`。

匿名查询使用 `public` 主体，只读取公开资料。`APP_READERS_JSON` 可配置令牌到 `subject` 和 `groups` 的映射。权限由服务端映射解析。值班端可固定 `at` 回放业务，普通查询由服务端取当前时间。本地 CLI 由持有数据库文件权限的操作者使用。
