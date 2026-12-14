import type { NewTaskPayload, StoredReport, Task, TaskEvent } from "./types";

export function normalizeBaseUrl(url: string): string {
  const trimmed = (url || "").trim().replace(/\/+$/, "");
  return trimmed || "http://127.0.0.1:8000";
}

export function wsBase(base: string): string {
  return base.replace(/^https:/i, "wss:").replace(/^http:/i, "ws:");
}

async function request<T>(base: string, path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${base}${path}`, {
      headers: { "Content-Type": "application/json" },
      ...init,
    });
  } catch (e) {
    throw new Error(`无法连接后端 ${base}：${(e as Error).message}`);
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      if (body?.detail) detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* keep statusText */
    }
    throw new Error(`${res.status} ${detail}`);
  }
  return (await res.json()) as T;
}

export const api = {
  async listTasks(base: string, limit = 200): Promise<Task[]> {
    const res = await request<{ tasks: Task[] }>(base, `/api/tasks?limit=${limit}`);
    return res.tasks;
  },
  async getTask(base: string, id: string): Promise<Task> {
    const res = await request<{ task: Task }>(base, `/api/tasks/${encodeURIComponent(id)}`);
    return res.task;
  },
  async createTask(base: string, payload: NewTaskPayload): Promise<Task> {
    const body = { ...payload, budget_usd: payload.budget_usd ?? undefined };
    const res = await request<{ task: Task }>(base, "/api/tasks", {
      method: "POST",
      body: JSON.stringify(body),
    });
    return res.task;
  },
  async cancelTask(base: string, id: string): Promise<Task> {
    const res = await request<{ task: Task }>(base, `/api/tasks/${encodeURIComponent(id)}/cancel`, {
      method: "POST",
    });
    return res.task;
  },
  async retryTask(base: string, id: string): Promise<Task> {
    const res = await request<{ task: Task }>(base, `/api/tasks/${encodeURIComponent(id)}/retry`, {
      method: "POST",
    });
    return res.task;
  },
  async getEvents(base: string, id: string, afterSeq = 0): Promise<{ task: Task; events: TaskEvent[] }> {
    return request<{ task: Task; events: TaskEvent[] }>(
      base,
      `/api/tasks/${encodeURIComponent(id)}/events?after_seq=${afterSeq}`,
    );
  },
  async getReport(base: string, id: string): Promise<StoredReport> {
    const res = await request<{ report: StoredReport }>(base, `/api/reports/${encodeURIComponent(id)}`);
    return res.report;
  },
};

export interface TaskStreamHandlers {
  onTask: (task: Task) => void;
  onEvent: (event: TaskEvent) => void;
  onConnectionChange?: (online: boolean) => void;
}

/**
 * WebSocket subscription to /ws/tasks/{id} with replay + auto-reconnect.
 * After a disconnect it reconnects with ?after_seq=<lastSeq>, so the server
 * replays exactly the events that were missed while offline.
 */
export class TaskStream {
  private ws: WebSocket | null = null;
  private lastSeq: number;
  private closed = false;
  private retry = 0;
  private retryTimer: number | null = null;

  constructor(
    private readonly taskId: string,
    private readonly base: string,
    private readonly handlers: TaskStreamHandlers,
    afterSeq = 0,
  ) {
    this.lastSeq = afterSeq;
    this.connect();
  }

  get lastEventSeq(): number {
    return this.lastSeq;
  }

  private connect(): void {
    if (this.closed) return;
    const url = `${wsBase(this.base)}/ws/tasks/${encodeURIComponent(this.taskId)}?after_seq=${this.lastSeq}`;
    let ws: WebSocket;
    try {
      ws = new WebSocket(url);
    } catch {
      this.scheduleReconnect();
      return;
    }
    this.ws = ws;
    ws.onopen = () => {
      this.retry = 0;
      this.handlers.onConnectionChange?.(true);
    };
    ws.onmessage = (msg) => {
      try {
        const data = JSON.parse(msg.data as string);
        if (data.type === "task" && data.task) {
          this.handlers.onTask(data.task);
        } else if (data.type === "event" && data.event) {
          const event = data.event as TaskEvent;
          if (event.seq <= this.lastSeq) return;
          this.lastSeq = event.seq;
          this.handlers.onEvent(event);
        }
      } catch {
        /* ignore malformed frames */
      }
    };
    ws.onerror = () => {
      /* onclose follows; reconnect handled there */
    };
    ws.onclose = () => {
      this.handlers.onConnectionChange?.(false);
      if (!this.closed) this.scheduleReconnect();
    };
  }

  private scheduleReconnect(): void {
    if (this.closed || this.retryTimer !== null) return;
    const delay = Math.min(10000, 800 * 2 ** Math.min(this.retry, 4));
    this.retry += 1;
    this.retryTimer = window.setTimeout(() => {
      this.retryTimer = null;
      this.connect();
    }, delay);
  }

  close(): void {
    this.closed = true;
    if (this.retryTimer !== null) {
      window.clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    try {
      this.ws?.close();
    } catch {
      /* already closed */
    }
    this.ws = null;
  }
}
