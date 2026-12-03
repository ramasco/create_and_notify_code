import { useEffect, useRef, useState, type FormEvent } from "react";
import { get, s3Url, type OnProgress } from "./s3";

type State =
  | { type: "idle" }
  | { type: "starting" }
  | { type: "uploading"; downloadId: string; progress: number }
  | {
      type: "ready_to_download";
      bucket: string;
      region: string | null; // null: simulate the download
      key: string;
      path: string;
      file_name: string | null; // null in downloads from older versions
      size_mb: number | null;
    }
  | { type: "downloaded"; file?: string }
  | { type: "cancelled" }
  | { type: "error"; message: string };

/** Return the last day of the previous month as YYYY-MM-DD, in local time. */
function lastDayOfPreviousMonth(): string {
  const now = new Date();
  const day = new Date(now.getFullYear(), now.getMonth(), 0); // day 0
  const month = String(day.getMonth() + 1).padStart(2, "0");
  return `${day.getFullYear()}-${month}-${String(day.getDate()).padStart(2, "0")}`;
}

type ReadyState = Extract<State, { type: "ready_to_download" }>;

/** Return the file name with its size in MB. */
function describe({ path, file_name, size_mb }: ReadyState): string {
  const name = file_name ?? path.split("/").pop() ?? path;
  return size_mb === null ? name : `${name} (${size_mb} MB)`;
}

/** Choices of the report list; a comma separates several reports. */
const REPORT_NAMES = [
  "1MB",
  "10MB",
  "100MB",
  "1GB",
  "10GB",
  "1GB,1GB,1GB",
  "10MB,10MB,10MB,10MB",
  "10GB,10GB",
];

const MB = 1024 * 1024; // bytes

/** Simulate a 3-second download, reporting the progress. */
async function simulateDownload(
  { size_mb }: ReadyState,
  onProgress: OnProgress,
  signal?: AbortSignal,
): Promise<void> {
  const total = (size_mb ?? 0) * MB || 1;
  const steps = 30;
  for (let step = 1; step <= steps; step++) {
    await new Promise((resolve) => setTimeout(resolve, 100));
    signal?.throwIfAborted();
    onProgress((total * step) / steps, total);
  }
}

/** Return the URL of the file, or null if the download must be simulated. */
function fileUrl({ bucket, region, key }: ReadyState): string | null {
  return region ? s3Url(bucket, region, key) : null;
}

/** Form that starts a single download and follows it through SSE. */
export function SingleDownload({
  user,
  onUserChange,
}: {
  user: string;
  onUserChange: (user: string) => void;
}) {
  const [date, setDate] = useState(lastDayOfPreviousMonth);
  const [name, setName] = useState(REPORT_NAMES[0]);
  const [state, setState] = useState<State>({ type: "idle" });
  const [taskId, setTaskId] = useState("");
  const [saving, setSaving] = useState(false);
  const [savePercent, setSavePercent] = useState<number | null>(0);
  const [saveError, setSaveError] = useState("");
  const [cancelError, setCancelError] = useState("");
  const events = useRef<EventSource | null>(null);
  const request = useRef<AbortController | null>(null);

  const query = `?${new URLSearchParams({ user: user.trim() })}`;

  useEffect(
    () => () => {
      request.current?.abort();
      events.current?.close();
    },
    [],
  );

  /** Follow a download until it finishes. */
  function follow(downloadId: string) {
    const es = new EventSource(`/downloads/${downloadId}/events${query}`);
    events.current = es;
    setTaskId(downloadId);
    setState({ type: "uploading", downloadId, progress: 0 });

    es.addEventListener("progress", (e) => {
      const { progress } = JSON.parse(e.data);
      setState({ type: "uploading", downloadId, progress });
    });
    es.addEventListener("download", (e) => {
      es.close(); // otherwise it reconnects
      const msg: State = JSON.parse(e.data);
      setState(msg);
      if (msg.type === "ready_to_download") void save(downloadId, msg);
    });
    es.onerror = () => {
      // temporary errors reconnect automatically
      if (es.readyState === EventSource.CLOSED)
        setState({ type: "error", message: "Connection lost" });
    };
  }

  /** Start the download. */
  async function submit(e: FormEvent) {
    e.preventDefault();
    const controller = new AbortController();
    request.current = controller;
    setCancelError("");
    setSaveError("");
    setTaskId("");
    setState({ type: "starting" });
    try {
      const names = name.split(",");
      const multiple = names.length > 1;
      const endpoint = multiple ? "/multiple_download" : "/single_download";
      const res = await fetch(`${endpoint}${query}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(
          multiple
            ? { report_names: names }
            : { report_date: date, report_name: name }, // YYYY-MM-DD
        ),
        signal: controller.signal,
      });
      if (!res.ok) throw new Error(`Request failed (${res.status})`);
      const { downloadId } = await res.json();
      if (!controller.signal.aborted) follow(downloadId);
    } catch (err) {
      if (controller.signal.aborted) return;
      setState({
        type: "error",
        message: err instanceof Error ? err.message : "Request failed",
      });
    }
  }

  /** Ask the server to cancel; the result arrives through SSE. */
  async function cancel(downloadId: string) {
    setCancelError("");
    try {
      const res = await fetch(`/downloads/${downloadId}/cancel${query}`, {
        method: "POST",
      });
      // 409: already finished, SSE sends the outcome
      if (!res.ok && res.status !== 409) throw new Error();
    } catch {
      setCancelError("Cancel failed, try again");
    }
  }

  /** Save the file, then tell the server that it was downloaded. */
  async function save(downloadId: string, ready: ReadyState) {
    const source = fileUrl(ready);
    setSaveError("");
    setSaving(true);
    setSavePercent(0);
    const signal = request.current?.signal;
    const onProgress: OnProgress = (downloaded, total) =>
      setSavePercent(
        total > 0 ? Math.min(100, Math.round((downloaded / total) * 100)) : null,
      );
    try {
      if (source) {
        const file = await get(source, (ready.size_mb ?? 0) * MB, onProgress, signal);
        const url = URL.createObjectURL(file);
        const link = document.createElement("a");
        link.href = url;
        link.download =
          ready.file_name ?? ready.key.split("/").pop() ?? "";
        link.click();
        window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
      } else {
        await simulateDownload(ready, onProgress, signal);
      }
      const res = await fetch(`/downloads/${downloadId}/downloaded${query}`, {
        method: "POST",
      });
      if (!res.ok) throw new Error(`Confirmation failed (${res.status})`);
      setState({ type: "downloaded", file: describe(ready) });
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "Download failed");
    } finally {
      setSaving(false);
    }
  }

  // one bar, used first for the upload and then for the download
  const bar =
    state.type === "uploading"
      ? { label: "Creating and Uploading", percent: state.progress }
      : state.type === "ready_to_download" && saving
        ? { label: `Downloading ${describe(state)}`, percent: savePercent }
        : null;

  const busy = saving || state.type === "starting" || state.type === "uploading";

  return (
    <main>
      <h1>Report download</h1>
      <form onSubmit={submit}>
        <label>
          User
          <input
            required
            maxLength={100}
            pattern=".*\S.*"
            title="Enter a user name"
            disabled={busy}
            value={user}
            onChange={(e) => onUserChange(e.target.value)}
          />
        </label>
        <label>
          Report date
          <input
            type="date"
            max="9999-12-31"
            required
            disabled={busy}
            value={date}
            onChange={(e) => setDate(e.target.value)}
          />
        </label>
        <label>
          Report name
          <select
            disabled={busy}
            value={name}
            onChange={(e) => setName(e.target.value)}
          >
            {REPORT_NAMES.map((value) => (
              <option key={value}>{value}</option>
            ))}
          </select>
        </label>
        <button disabled={busy}>Create and download report</button>
      </form>

      {taskId && <p>Task ID: <code>{taskId}</code></p>}
      {state.type === "starting" && <p>Starting…</p>}
      {bar && (
        <>
          <p>
            {bar.label}
            {bar.percent === null ? "…" : `: ${bar.percent}%`}
          </p>
          <progress
            aria-label={bar.label}
            max={100}
            value={bar.percent ?? undefined}
          />
        </>
      )}
      {state.type === "uploading" && (
        <>
          <button onClick={() => cancel(state.downloadId)}>Cancel</button>
          {cancelError && <p role="alert" className="error">{cancelError}</p>}
        </>
      )}
      {state.type === "ready_to_download" && (
        <>
          <p>Ready: {describe(state)}</p>
          <p><code>{state.path}</code></p>
          <button disabled={saving} onClick={() => save(taskId, state)}>
            {saving
              ? "Downloading…"
              : fileUrl(state)
                ? "Download"
                : "Download (simulated)"}
          </button>
          {saveError && <p role="alert" className="error">{saveError}</p>}
        </>
      )}
      {state.type === "downloaded" && <p>Downloaded {state.file}</p>}
      {state.type === "cancelled" && <p>Cancelled</p>}
      {state.type === "error" && <p role="alert" className="error">{state.message}</p>}
    </main>
  );
}
