# gemini-web2cli

基于 [`gemini-webapi`](https://github.com/HanaokaYuzu/Gemini-API) 封装的 **多账号 OpenAI 兼容反代服务 + CLI Cookie Profile 管理系统**。

## 核心特性

- **多账号 Profile 管理**：每个账号独立目录（`profiles/<name>/profile.json` + `cookies.json`，严格 `0600` 权限），支持按账号配置权重、最大并发、刷新间隔和独立代理（支持 `socks5h://`、`http://` 或 `direct` 绕过全局代理）。
- **一键从 Firefox 导入 Cookie**：CLI 支持热拷贝读取 Firefox `cookies.sqlite`（含 WAL/SHM），**无需关闭浏览器**即可提取 Google Cookie 存入指定 Profile，并自动热重载服务端。
- **每账号独立自动刷新与持久化**：每个启用的 Profile 拥有独立的 `GeminiClient`、独立 HTTP Session 和独立后台 `1PSIDTS` 自动轮换刷新任务（带随机抖动），并定时将最新 Cookie 同步回写到各自的 `cookies.json`。
- **全异步并发与负载均衡**：彻底移除全局单锁，采用 **加权最小并发 + 轮询（Weighted Least-Connections + Round-Robin）** 在多账号间异步分发请求；单账号异常或触发限流时自动指数退避冷却并透明故障转移到其他健康账号。
- **反风控机制保留与增强**：
  - `curl_cffi` 浏览器 TLS 指纹模拟；
  - 严格的 `GoogleSession` 仅 `*.google.com` HTTPS 重定向校验；
  - 多账号启动错峰随机抖动（避免同毫秒并发撞向 Google）；
  - `temporary=True` 无痕会话 + `ContextVar` 协程隔离的 Thinking Level 控制（自动发现 `-low` / `-medium` / `-high` 档位）。
- **OpenAI 兼容 + Tool Calling**：完整支持 `/v1/models`、`/v1/chat/completions`（流式 SSE / 非流式）、多模态 base64 图片/文件上传，以及 OpenAI `tools` / `tool_choice` / `tool_calls` / `role: tool` 工具调用协议。

## 快速开始

### 1. 安装依赖

```bash
python3 -m venv ~/.venvs/gemini-webapi
~/.venvs/gemini-webapi/bin/pip install -r requirements.txt
cp config.example.json config.json
chmod 600 config.json
# 编辑 config.json 填入 api_key、默认 firefox_profile（可选）与默认 proxy（可选）
```

### 2. 安装全局 CLI 入口

```bash
mkdir -p ~/.local/bin
cat <<'EOF' > ~/.local/bin/gemini-api
#!/usr/bin/env bash
exec ~/.venvs/gemini-webapi/bin/python /path/to/gemini-web2cli/cli.py "$@"
EOF
chmod 755 ~/.local/bin/gemini-api
```

### 3. 启动服务

```bash
~/.venvs/gemini-webapi/bin/python -m uvicorn server:app --host 0.0.0.0 --port 8082
```

也可参考 `gemini-api.service.example` 配置 systemd 后台常驻服务。

## CLI 使用指南

```bash
# 查看本机自动发现的 Firefox Profile（含是否检测到 Gemini Cookie）
gemini-api firefox-profiles

# 创建账号 Profile（可附带 --import-firefox 直接导入，也可指定独立代理与权重）
gemini-api profile create acc1 --note "主号" --weight 2 --max-concurrency 2
gemini-api profile create acc2 --proxy socks5h://127.0.0.1:7892 --note "副号"
gemini-api profile create acc3 --proxy direct --note "直连号"

# 从 Firefox 导入一次 Cookie 到指定 Profile（默认自动热重载运行中的服务）
gemini-api profile import-firefox acc1
gemini-api profile import-firefox acc2 --firefox-profile /path/to/another-firefox-profile

# 查看所有 Profile 及实时运行态（状态/并发/请求数/错误数/代理/最近刷新时间）
gemini-api profile list
gemini-api status

# 动态调整单账号配置（权重、并发上限、独立代理、刷新间隔、备注）
gemini-api profile update acc2 --weight 3 --max-concurrency 3 --proxy socks5h://127.0.0.1:7893
gemini-api profile update acc2 --clear-proxy   # 恢复继承全局代理

# 启停 / 删除 Profile
gemini-api profile disable acc2
gemini-api profile enable acc2
gemini-api profile delete acc2 -y

# 手动立即触发单账号或全部账号的 Cookie 轮换刷新
gemini-api profile refresh acc1
gemini-api profile refresh

# 手动热重载服务端账号池
gemini-api reload
```

## API 端点

| 端点 | 鉴权 | 说明 |
| --- | --- | --- |
| `GET /health` | 无 | 轻量健康检查（健康账号数、并发数） |
| `GET /v1/models` | Bearer `api_key` | 聚合全部健康账号的可用模型与思考档位别名 |
| `POST /v1/chat/completions` | Bearer `api_key` | OpenAI 兼容对话接口（支持流式/非流式、多模态、Tool Calling），响应头 `X-Gemini-Profile` 标识实际命中的账号 |
| `GET /admin/status` | Bearer `api_key` | 完整连接池状态与各账号统计 |
| `POST /admin/reload` | Bearer `api_key` | 热重载磁盘上的 Profile 配置与 Cookie |
| `POST /admin/refresh` | Bearer `api_key` | 立即触发指定（`?profile=xxx`）或全部账号 Cookie 刷新 |
