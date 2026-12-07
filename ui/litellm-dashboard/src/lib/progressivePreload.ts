import { isModuleLoadError, reportModuleLoadError } from "./dashboardRecovery";

export type PreloadTaskRunner = (signal: AbortSignal) => unknown | Promise<unknown>;

type Preload = () => unknown | Promise<unknown>;

export interface PreloadTask {
  id: string;
  run: PreloadTaskRunner;
  critical?: boolean;
  timeoutMs?: number;
  retries?: number;
}

const TASK_TIMEOUT_MS = 30_000;
const DEFAULT_RETRY_DELAY_MS = 150;
const DEFAULT_OPTIONAL_CONCURRENCY = 2;

export interface PreloadProgress {
  completed: number;
  total: number;
  failed: number;
  succeededIds?: readonly string[];
  failedIds?: readonly string[];
}

export interface PreloadStageProgress {
  primary: PreloadProgress;
  background: PreloadProgress;
  stage: "primary" | "background" | "complete";
}

export interface RunPreloadStagesOptions {
  signal?: AbortSignal;
  loadBackground?: () => Promise<readonly (readonly PreloadTask[])[]>;
  onProgress?: (progress: PreloadStageProgress) => void;
  isVisible?: () => boolean;
  waitForVisible?: () => Promise<void>;
  yieldBetweenTasks?: () => Promise<void>;
  optionalPrimaryConcurrency?: number;
  skipIds?: ReadonlySet<string>;
  retryDelayMs?: number;
}

const emptyProgress = (total: number): PreloadProgress => ({
  completed: 0,
  total,
  failed: 0,
  succeededIds: [],
  failedIds: [],
});

const defaultYield = (signal?: AbortSignal) => new Promise<void>((resolve) => {
  const finish = () => {
    window.clearTimeout(timer);
    signal?.removeEventListener("abort", finish);
    resolve();
  };
  const timer = window.setTimeout(finish, 250);
  signal?.addEventListener("abort", finish, { once: true });
  if (signal?.aborted) finish();
});

const defaultIsVisible = () => !document.hidden;

const waitForVisible = async (isVisible: () => boolean, signal?: AbortSignal) => {
  if (isVisible()) return;
  await new Promise<void>((resolve) => {
    const finish = () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      signal?.removeEventListener("abort", finish);
      resolve();
    };
    const onVisibilityChange = () => {
      if (!isVisible()) return;
      finish();
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    signal?.addEventListener("abort", finish, { once: true });
    if (signal?.aborted) finish();
  });
};

const waitForRetryDelay = (delayMs: number, signal?: AbortSignal) =>
  new Promise<void>((resolve) => {
    if (delayMs <= 0 || signal?.aborted) {
      resolve();
      return;
    }
    const finish = () => {
      window.clearTimeout(timer);
      signal?.removeEventListener("abort", finish);
      resolve();
    };
    const timer = window.setTimeout(finish, delayMs);
    signal?.addEventListener("abort", finish, { once: true });
  });

const chunkTasks = (tasks: readonly PreloadTask[], size: number): PreloadTask[][] => {
  const step = Math.max(1, size);
  return Array.from({ length: Math.ceil(tasks.length / step) }, (_, index) =>
    tasks.slice(index * step, index * step + step),
  );
};

export async function runPreloadStages(
  primaryTasks: readonly PreloadTask[],
  backgroundBatches: readonly (readonly PreloadTask[])[],
  options: RunPreloadStagesOptions = {},
): Promise<PreloadStageProgress> {
  const isVisible = options.isVisible ?? defaultIsVisible;
  const waitUntilVisible = options.waitForVisible ?? (() => waitForVisible(isVisible, options.signal));
  const yieldBetweenTasks = options.yieldBetweenTasks ?? (() => defaultYield(options.signal));
  const optionalConcurrency = options.optionalPrimaryConcurrency ?? DEFAULT_OPTIONAL_CONCURRENCY;
  const retryDelayMs = options.retryDelayMs ?? DEFAULT_RETRY_DELAY_MS;
  let primary = emptyProgress(primaryTasks.length);
  let criticalFailed = false;
  const backgroundTotal = backgroundBatches.reduce((total, batch) => total + batch.length, 0);
  let background = emptyProgress(backgroundTotal);
  let progress: PreloadStageProgress = { primary, background, stage: "primary" };
  await Promise.resolve();
  if (options.signal?.aborted) return progress;
  options.onProgress?.(progress);

  const recordTaskOutcome = (taskId: string, target: "primary" | "background", failed: boolean) => {
    const current = target === "primary" ? primary : background;
    const next: PreloadProgress = {
      completed: current.completed + 1,
      total: current.total,
      failed: current.failed + (failed ? 1 : 0),
      succeededIds: failed ? (current.succeededIds ?? []) : [...(current.succeededIds ?? []), taskId],
      failedIds: failed ? [...(current.failedIds ?? []), taskId] : (current.failedIds ?? []),
    };
    if (target === "primary") primary = next;
    else background = next;
    progress = { primary, background, stage: progress.stage };
    options.onProgress?.(progress);
  };

  const runTask = async (
    task: PreloadTask,
    target: "primary" | "background",
    { shouldYield }: { shouldYield: boolean },
  ) => {
    if (options.signal?.aborted) return;
    if (options.skipIds?.has(task.id)) {
      recordTaskOutcome(task.id, target, false);
      return;
    }
    await waitUntilVisible();
    if (options.signal?.aborted) return;
    const maxRetries = Math.max(0, task.retries ?? 0);
    const timeoutMs = task.timeoutMs ?? TASK_TIMEOUT_MS;
    let failed = false;
    for (let attempt = 0; attempt <= maxRetries; attempt++) {
      if (options.signal?.aborted) return;
      const taskController = new AbortController();
      const abortTask = () => taskController.abort(options.signal?.reason);
      options.signal?.addEventListener("abort", abortTask, { once: true });
      if (options.signal?.aborted) abortTask();
      let deadline: number | undefined;
      let stopWaiting: (() => void) | undefined;
      try {
        const taskPromise = Promise.resolve().then(() =>
          taskController.signal.aborted ? undefined : task.run(taskController.signal),
        );
        void taskPromise.catch(() => {});
        await Promise.race([
          taskPromise,
          new Promise<void>((resolve, reject) => {
            deadline = window.setTimeout(() => {
              const timeoutError = new Error(`Preload timed out: ${task.id}`);
              taskController.abort(timeoutError);
              reject(timeoutError);
            }, timeoutMs);
            stopWaiting = resolve;
            options.signal?.addEventListener("abort", stopWaiting, { once: true });
            if (options.signal?.aborted) resolve();
          }),
        ]);
        failed = false;
        break;
      } catch (error) {
        const timedOut = error instanceof Error && error.message.startsWith("Preload timed out:");
        const canRetry = !options.signal?.aborted && !timedOut && !isModuleLoadError(error) && attempt < maxRetries;
        if (canRetry) {
          await waitForRetryDelay(retryDelayMs, options.signal);
          continue;
        }
        failed = true;
        if (task.critical !== false) criticalFailed = true;
        reportModuleLoadError(error);
        break;
      } finally {
        window.clearTimeout(deadline);
        if (stopWaiting) options.signal?.removeEventListener("abort", stopWaiting);
        options.signal?.removeEventListener("abort", abortTask);
      }
    }
    if (options.signal?.aborted) return;
    recordTaskOutcome(task.id, target, failed);
    if (shouldYield) await yieldBetweenTasks();
  };

  const criticalTasks = primaryTasks.filter((item) => item.critical !== false);
  const optionalTasks = primaryTasks.filter((item) => item.critical === false);
  await Promise.all(criticalTasks.map((item) => runTask(item, "primary", { shouldYield: false })));
  for (const batch of chunkTasks(optionalTasks, optionalConcurrency)) {
    if (options.signal?.aborted) return progress;
    await Promise.all(batch.map((item) => runTask(item, "primary", { shouldYield: true })));
  }
  if (options.signal?.aborted || criticalFailed) return progress;
  progress = { primary, background, stage: "background" };
  options.onProgress?.(progress);

  let additionalBatches: readonly (readonly PreloadTask[])[] = [];
  try {
    additionalBatches = options.loadBackground ? await options.loadBackground() : [];
  } catch {
    if (options.signal?.aborted) return progress;
    progress = { primary, background: { completed: 1, total: 1, failed: 1, succeededIds: [], failedIds: ["background-discovery"] }, stage: "complete" };
    options.onProgress?.(progress);
    return progress;
  }
  if (options.signal?.aborted) return progress;
  background = emptyProgress(backgroundTotal + additionalBatches.reduce((total, batch) => total + batch.length, 0));
  progress = { primary, background, stage: "background" };
  options.onProgress?.(progress);

  for (const batch of [...backgroundBatches, ...additionalBatches]) {
    if (options.signal?.aborted) return progress;
    await Promise.all(batch.map((item) => runTask(item, "background", { shouldYield: true })));
  }

  if (options.signal?.aborted) return progress;
  progress = { primary, background, stage: "complete" };
  options.onProgress?.(progress);
  return progress;
}

export function schedulePreloads(loaders: readonly Preload[]): () => void {
  const connection = (navigator as Navigator & { connection?: { saveData?: boolean; effectiveType?: string } })
    .connection;
  if (connection?.saveData || ["slow-2g", "2g"].includes(connection?.effectiveType ?? "")) return () => {};

  let index = 0;
  let stopped = false;
  let running = false;
  let timer: number | undefined;
  let idle: number | undefined;

  const cancelScheduled = () => {
    window.clearTimeout(timer);
    if (idle !== undefined) window.cancelIdleCallback?.(idle);
    timer = undefined;
    idle = undefined;
  };
  const schedule = () => {
    if (stopped || document.hidden || running || index >= loaders.length || timer !== undefined || idle !== undefined)
      return;
    timer = window.setTimeout(() => {
      timer = undefined;
      if (typeof window.requestIdleCallback === "function") idle = window.requestIdleCallback(run);
      else void run();
    }, 1500);
  };
  const run = async () => {
    idle = undefined;
    if (stopped || document.hidden) return;
    running = true;
    await Promise.allSettled([Promise.resolve().then(loaders[index++])]);
    running = false;
    schedule();
  };
  const onVisibilityChange = () => {
    if (document.hidden) cancelScheduled();
    else schedule();
  };
  document.addEventListener("visibilitychange", onVisibilityChange);
  schedule();
  return () => {
    stopped = true;
    cancelScheduled();
    document.removeEventListener("visibilitychange", onVisibilityChange);
  };
}
