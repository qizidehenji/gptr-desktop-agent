import type { StoredReport, Task } from "./types";

/** Runtime helpers that work both inside Tauri and in a plain browser (dev preview). */

export const isTauri = typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;

export function formatTime(ms: number | null | undefined): string {
  if (!ms) return "—";
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function formatDuration(start: number | null | undefined, end: number | null | undefined): string {
  if (!start || !end || end < start) return "—";
  const s = (end - start) / 1000;
  if (s < 60) return `${s.toFixed(1)}s`;
  return `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`;
}

export const STATUS_LABEL: Record<string, string> = {
  queued: "排队中",
  running: "运行中",
  succeeded: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export const STAGE_LABEL: Record<string, string> = {
  starting: "准备",
  research: "研究检索",
  writing: "撰写报告",
  fact_checking: "引用校验",
  finalizing: "收尾",
  completed: "完成",
  cancelled: "已取消",
};

export const VERDICT_LABEL: Record<string, string> = {
  supported: "有支撑",
  partial: "部分支撑",
  unsupported: "无支撑",
  unverifiable: "无法核验",
};

export const REPORT_TYPE_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "research_report", label: "Research Report（标准研究报告）" },
  { value: "outline_report", label: "Outline Report（提纲式报告）" },
  { value: "resource_report", label: "Resource Report（资源清单）" },
  { value: "detailed_report", label: "Detailed Report（详细长报告）" },
  { value: "deep", label: "Deep Research（递归深挖）" },
];

export const TONE_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "Objective", label: "Objective 客观" },
  { value: "Formal", label: "Formal 正式" },
  { value: "Analytical", label: "Analytical 分析" },
  { value: "Comparative", label: "Comparative 对比" },
  { value: "Critical", label: "Critical 批判" },
  { value: "Explanatory", label: "Explanatory 解释" },
  { value: "Speculative", label: "Speculative 推演" },
  { value: "Reflective", label: "Reflective 反思" },
];

export function slugify(text: string): string {
  return (
    (text || "report")
      .replace(/[\\/:*?"<>|]/g, " ")
      .trim()
      .replace(/\s+/g, "-")
      .slice(0, 40) || "report"
  );
}

export async function saveTextFile(defaultName: string, content: string): Promise<string | null> {
  if (isTauri) {
    const [{ save }, { invoke }] = await Promise.all([
      import("@tauri-apps/plugin-dialog"),
      import("@tauri-apps/api/core"),
    ]);
    const path = await save({
      title: "导出报告",
      defaultPath: defaultName,
      filters: [{ name: "Markdown", extensions: ["md"] }],
    });
    if (!path) return null;
    await invoke("write_text_file", { path, content });
    return path;
  }
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = defaultName;
  a.click();
  URL.revokeObjectURL(a.href);
  return defaultName;
}

export async function notifyTaskFinished(title: string, body: string): Promise<void> {
  if (!isTauri) return;
  try {
    const plugin = await import("@tauri-apps/plugin-notification");
    let granted = await plugin.isPermissionGranted();
    if (!granted) granted = (await plugin.requestPermission()) === "granted";
    if (granted) plugin.sendNotification({ title, body });
  } catch (e) {
    console.warn("通知发送失败", e);
  }
}

// Local SQLite history via tauri-plugin-sql; falls back to localStorage in dev browsers.
const LS_KEY = "gptr.localHistory";
let dbPromise: Promise<any> | null = null;

function getDb(): Promise<any> {
  if (!dbPromise) {
    dbPromise = import("@tauri-apps/plugin-sql").then((m) => m.default.load("sqlite:gptr-client.db"));
  }
  return dbPromise;
}

export async function initDb(): Promise<void> {
  if (!isTauri) return;
  try {
    const db = await getDb();
    await db.execute(
      `CREATE TABLE IF NOT EXISTS history (
        task_id TEXT PRIMARY KEY,
        query TEXT NOT NULL,
        status TEXT NOT NULL,
        task_json TEXT NOT NULL,
        report_json TEXT,
        saved_at INTEGER NOT NULL
      )`,
    );
  } catch (e) {
    console.warn("本地历史数据库不可用", e);
  }
}

function readLocalHistory(): any[] {
  try {
    const raw = localStorage.getItem(LS_KEY);
    return raw ? JSON.parse(raw) : [];
  } catch {
    return [];
  }
}

export async function saveHistory(task: Task, report: StoredReport | null): Promise<void> {
  const savedAt = Date.now();
  if (isTauri) {
    try {
      const db = await getDb();
      await db.execute(
        `INSERT INTO history (task_id, query, status, task_json, report_json, saved_at)
         VALUES ($1, $2, $3, $4, $5, $6)
         ON CONFLICT(task_id) DO UPDATE SET
           query = $2, status = $3, task_json = $4, report_json = $5, saved_at = $6`,
        [task.id, task.query, task.status, JSON.stringify(task), report ? JSON.stringify(report) : null, savedAt],
      );
      return;
    } catch (e) {
      console.warn("写入本地历史失败，降级到 localStorage", e);
    }
  }
  const list = readLocalHistory().filter((h) => h.task_id !== task.id);
  list.unshift({ task_id: task.id, query: task.query, status: task.status, task_json: JSON.stringify(task), report_json: report ? JSON.stringify(report) : null, saved_at: savedAt });
  localStorage.setItem(LS_KEY, JSON.stringify(list.slice(0, 100)));
}

export async function loadHistory(): Promise<
  Array<{ task_id: string; query: string; status: string; task: Task; report: StoredReport | null; saved_at: number }>
> {
  let rows: any[] = [];
  if (isTauri) {
    try {
      const db = await getDb();
      rows = await db.select(
        "SELECT task_id, query, status, task_json, report_json, saved_at FROM history ORDER BY saved_at DESC LIMIT 100",
      );
    } catch (e) {
      console.warn("读取本地历史失败", e);
    }
  }
  if (!rows.length) rows = readLocalHistory();
  return rows
    .map((row) => ({
      task_id: row.task_id,
      query: row.query,
      status: row.status,
      task: JSON.parse(row.task_json),
      report: row.report_json ? JSON.parse(row.report_json) : null,
      saved_at: row.saved_at,
    }))
    .sort((a, b) => b.saved_at - a.saved_at);
}

export async function deleteHistory(taskId: string): Promise<void> {
  if (isTauri) {
    try {
      const db = await getDb();
      await db.execute("DELETE FROM history WHERE task_id = $1", [taskId]);
      return;
    } catch (e) {
      console.warn("删除本地历史失败", e);
    }
  }
  localStorage.setItem(LS_KEY, JSON.stringify(readLocalHistory().filter((h) => h.task_id !== taskId)));
}
