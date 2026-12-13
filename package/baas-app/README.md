# BaaS 配音生产协作台原型

这是 v3.1 的协作层原型：

- `index.html`、`app.js`、`styles.css` 是静态前端。
- 前端通过可配置的 BaaS SDK（`window.CollabBaaS` / `window.VoiceBaaS`）管理登录、`tasks` 集合和实时刷新。
- `local-agent/voice_agent.py` 只在本机回环地址提供工作区扫描和安全打开成品目录。
- 安装器会把兼容的看板扫描器复制到本地代理目录，安装后的代理不依赖仓库路径。
- Seedance、ffmpeg、API Key、CC Switch 和真实素材仍由本机原有 Skills 管理。

## 运行

先启动本地代理：

```powershell
py -3 .\local-agent\voice_agent.py --workspace-root "D:\配音工作区"
```

代理默认同时提供本目录中的页面和 API。访问 `http://127.0.0.1:8765/` 使用同源页面；代理会为当前会话注入仅供“打开成品”操作使用的短期令牌。也可以通过 `--ui-root` 指定静态页面目录。跨源页面只能使用精确允许的回环来源，`Origin: null` 会被拒绝。

在页面填写 BaaS 的公开 `appKey` 与服务地址，点击“连接 BaaS”。不要填写或保存 API Key。

## BaaS 集合约定

前端只在用户连接 BaaS 并显式点击“同步本机到 BaaS”后写入 `tasks` 集合。云端同步字段严格限定为 `external_key`、`project`、`task_id`、`stage`、`status`、`done`、`total`、`downloaded`、`complete`、`qc_verdict`、`updated_at`、`synced_from` 和 `synced_at`。台词、字幕、角色、输出文件、错误和本地路径不会同步。

## 安全边界

本地代理只绑定回环地址，没有任意命令执行、删除、移动、覆盖或 API 配置接口。`open-output` 要求当前会话令牌，只接受通过本地扫描确认完成且质检未失败的任务，并拒绝解析到项目目录之外的文件或工作区之外的目录。
