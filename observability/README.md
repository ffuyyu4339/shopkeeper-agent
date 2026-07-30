# 生产可观测性

- Prometheus 抓取后端的 `/internal/metrics`（需运维凭据）。
- 将 `grafana-dashboard.json` 导入 Grafana。
- 将 `prometheus-alerts.yml` 挂载到 Prometheus 的 rule_files。
- 设置 `TRACING_ENABLED=true`、`OTEL_EXPORTER_OTLP_ENDPOINT` 和采样率，将 HTTP、Agent 节点及外部依赖 spans 发送到 OTLP Collector。
- Trace 属性采用固定白名单，不记录查询文本、SQL、租户、用户或检索内容。
