# GPTR Desktop（Tauri 2 + Vue 3 + TypeScript）

GPT Researcher 后端的桌面客户端，功能与结构说明见仓库根目录 `UPGRADES.zh-CN.md` 第三节。

## 功能
- 新建研究任务（类型/来源/语气/预算/重试次数/引用校验开关）
- 任务列表与实时时间线（`WS /ws/tasks/{id}`，断线携带 `after_seq` 重连续传）
- 报告渲染（marked + DOMPurify）、引用校验面板（claim 级 verdict/置信度/证据）
- 本地 SQLite 历史（离线可看，`tauri-plugin-sql`）
- 系统托盘（显示主窗口/退出；关窗口改为隐藏到托盘）、任务完成桌面通知
- 导出 Markdown（保存对话框 + Rust `write_text_file`）、复制 Markdown

## 目录
```
client/
  src/
    api.ts            # REST 封装 + TaskStream(WebSocket 重连/续传)
    utils.ts          # 时间/文案/导出/通知/本地 SQLite 历史（浏览器降级 localStorage）
    types.ts
    App.vue
    components/NewTaskForm.vue | TaskList.vue | TaskDetail.vue
               ReportView.vue | FactCheckPanel.vue | EventTimeline.vue
    styles.css
  src-tauri/
    src/lib.rs        # 插件注册、托盘、write_text_file、关闭到托盘
    tauri.conf.json
    capabilities/default.json
    icons/
```

## 开发与构建
```bash
npm install                     # .npmrc -> registry.npmmirror.com
npm run build                   # vue-tsc 类型检查 + vite 构建
npm run tauri dev               # 需要后端在 http://127.0.0.1:8000
npm run tauri build -- --no-bundle
```
默认后端地址 `http://127.0.0.1:8000`，可在顶栏修改（写入 localStorage）。

## 依赖的系统库（Arch）
`webkit2gtk-4.1`、`gtk3`、`libsoup-3.0`、`javascriptcoregtk-4.1`；Rust 工具链（stable）。
Rust crate 走 `src-tauri/.cargo/config.toml` 的 rsproxy 镜像。
