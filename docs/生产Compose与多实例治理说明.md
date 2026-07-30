# 生产 Compose 与多实例治理说明

## 目标与边界

`docker/compose.production.yaml` 是单机生产基线，用于验证镜像、网络、认证、
迁移和多副本行为。公网 TLS 应由云负载均衡器或入口控制器终止，Compose 网关
仅监听宿主机 `8080`；MySQL、Redis、Keycloak、检索服务、前后端都不发布宿主机
端口。

生产环境强制启用 OIDC、字段级授权和 Redis 限流。后端固定每容器一个 Uvicorn
worker，通过 `--scale backend=N` 横向扩容，网关借助 Docker DNS 发现副本。

## 上线步骤

1. 复制 `docker/.env.production.example` 为 `docker/.env.production`。
2. 将所有 `replace-with-...` 值换成密钥管理系统生成的独立随机值；该文件不得
   提交。`OAUTH2_PROXY_COOKIE_SECRET` 使用 oauth2-proxy 支持的随机长度，
   `PUBLIC_BASE_URL` 填写用户实际访问的 HTTPS 根地址。
3. 验证最终配置：

   ```bash
   docker compose --env-file docker/.env.production \
     -f docker/compose.production.yaml config --quiet
   ```

4. 备份数据库，然后一条命令启动两个后端副本。Compose 会先运行一次性迁移
   任务，只有迁移成功才启动后端：

   ```bash
   docker compose --env-file docker/.env.production \
     -f docker/compose.production.yaml up -d --build --scale backend=2
   ```

5. 检查 `GET /api/health/live`、登录跳转、`GET /api/me`、SSE 查询和受保护的
   `/metrics`。就绪检查会探测 MySQL、Redis、Qdrant、Elasticsearch 与 Embedding。

首次部署或元数据变更时，通过同一后端镜像构建、校验并启用知识库版本。升级旧
环境时先完成以下三步，再滚动替换在线后端；全新环境则在开放网关流量前完成：

```bash
docker compose --env-file docker/.env.production \
  -f docker/compose.production.yaml run --rm backend \
  python -m app.scripts.build_meta_knowledge build -c config/meta_config.yaml
docker compose --env-file docker/.env.production \
  -f docker/compose.production.yaml run --rm backend \
  python -m app.scripts.build_meta_knowledge validate <build_id>
docker compose --env-file docker/.env.production \
  -f docker/compose.production.yaml run --rm backend \
  python -m app.scripts.build_meta_knowledge activate <build_id>
```

构建不会改动当前 alias；只有校验通过并显式 `activate` 后，在线查询才读取新版本。

Keycloak realm 导入中的客户端密钥、测试用户密码、回调地址均从环境变量替换，
不会固化进镜像。首次登录后应立刻替换或删除演示用户。

## Redis 限流语义

限流键为 `shopkeeper:rate:{tenant_id}:{subject}`。Lua 脚本以原子方式执行
`INCR`，并只在窗口首次请求时设置 TTL，因此任一后端副本收到的请求都会累加到
同一窗口。超过限制时返回 `429 rate_limited` 和 `Retry-After`；Redis 连接失败时
安全关闭，返回 `503 dependency_unavailable`，不会静默退回各进程独立计数。

开发与测试默认仍使用内存限流，避免本地测试强依赖 Redis；生产配置若没有显式
设置 `RATE_LIMIT_BACKEND=redis`，应用会在连接外部服务前拒绝启动。

## 安全与运行约束

- 后端、前端和网关以非 root 用户运行，根文件系统只读，移除 Linux capabilities，
  临时文件仅写入受限 `tmpfs`。
- 镜像使用锁文件安装依赖；`.dockerignore` 排除 `.env`、Git 元数据、测试、日志和
  本地模型，防止密钥与无关资产进入构建上下文。
- 日志采用 JSON 驱动并限制文件大小和数量。生产后端关闭应用文件日志，由容器
  平台统一采集标准输出。
- SSE 路径关闭代理缓冲，读写超时为一小时；普通请求仍应用小体积请求限制。
- 运维端点既不由浏览器会话自动放行，也不公开匿名访问，必须提供运维密钥或
  `observability:read` scope。

## 变更、轮换与回滚

更新版本时先构建不可变镜像并运行 CI，再备份数据、执行迁移、逐步替换副本。
数据库迁移必须保持向后兼容，确保旧、新后端在滚动窗口内都能工作。

轮换 OIDC 客户端、Cookie、Redis、数据库或运维密钥时，先把新值写入密钥管理
系统，再重建相关容器。Cookie 密钥轮换会使现有浏览器会话失效，应提前通知。

应用回滚使用上一版镜像重新启动；数据库只在已有独立备份且回退脚本经过演练时
回退。若 Redis 故障，先恢复 Redis 或切换其受管实例，不要将生产限流降级为内存
模式。迁移失败时不要继续启动新版本后端。
