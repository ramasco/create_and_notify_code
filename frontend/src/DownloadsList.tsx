import { useEffect, useState } from "react";

type Download = {
  id: string;
  user: string;
  status: string;
  progress: number;
  path: string | null;
  file_name: string | null;
  size_mb: number | null;
  created: string;
};

const COLUMNS: { key: keyof Download; label: string }[] = [
  { key: "created", label: "Created (UTC)" },
  { key: "id", label: "Task ID" },
  { key: "user", label: "User" },
  { key: "status", label: "Status" },
  { key: "progress", label: "Progress" },
  { key: "file_name", label: "File" },
  { key: "size_mb", label: "Size (MB)" },
  { key: "path", label: "Path" },
];

/** Compare two downloads by a column, in ascending order. */
function compare(a: Download, b: Download, key: keyof Download): number {
  if (key === "progress" || key === "size_mb")
    return (a[key] ?? -1) - (b[key] ?? -1);
  return (a[key] ?? "").localeCompare(b[key] ?? "");
}

/** Table of all the downloads in the database, updated every 2 seconds. */
export function DownloadsList({ user }: { user: string }) {
  const [downloads, setDownloads] = useState<Download[] | null>(null);
  const [error, setError] = useState("");
  const [actionError, setActionError] = useState("");
  const [sort, setSort] = useState<{ key: keyof Download; asc: boolean }>({
    key: "created",
    asc: true,
  });
  const [superUser, setSuperUser] = useState("");
  const isSuperUser = user !== "" && superUser === user; // last user confirmed as super user
  const [cleaning, setCleaning] = useState(false);
  const [busyIds, setBusyIds] = useState<string[]>([]);

  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;

    async function load() {
      try {
        const res = await fetch("/downloads", { signal: controller.signal });
        if (!res.ok) throw new Error(`Cannot load downloads (${res.status})`);
        setDownloads(await res.json());
        setError("");
      } catch (err) {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : "Cannot load downloads");
      }
      if (!controller.signal.aborted) timer = window.setTimeout(load, 2000);
    }

    void load();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, []);

  useEffect(() => {
    if (!user) return;
    const controller = new AbortController();
    async function check() {
      try {
        const res = await fetch(`/me?${new URLSearchParams({ user })}`, {
          signal: controller.signal,
        });
        if (!res.ok) throw new Error();
        const { isSuperUser } = await res.json();
        if (!controller.signal.aborted) setSuperUser(isSuperUser ? user : "");
      } catch {
        if (!controller.signal.aborted) setSuperUser("");
      }
    }
    void check();
    return () => controller.abort();
  }, [user]);

  /** Cancel or delete a download, then update its row. */
  async function act(
    d: Download,
    action: "cancel" | "delete",
    asAdmin = false,
  ) {
    const owner = asAdmin ? ` of ${d.user}` : "";
    if (
      action === "delete" &&
      !window.confirm(`Delete ${d.id}${owner} and its S3 file?`)
    )
      return;
    setActionError("");
    setBusyIds((ids) => [...ids, d.id]);
    try {
      const query = `?${new URLSearchParams({ user, as_admin: String(asAdmin) })}`;
      const res =
        action === "cancel"
          ? await fetch(`/downloads/${d.id}/cancel${query}`, { method: "POST" })
          : await fetch(`/downloads/${d.id}${query}`, { method: "DELETE" });
      if (!res.ok) throw new Error(`Cannot ${action} ${d.id} (${res.status})`);
      setDownloads(
        (list) =>
          list &&
          (action === "delete"
            ? list.filter((x) => x.id !== d.id)
            : list.map((x) => (x.id === d.id ? { ...x, status: "cancelled" } : x))),
      );
    } catch (err) {
      setActionError(err instanceof Error ? err.message : `Cannot ${action}`);
    } finally {
      setBusyIds((ids) => ids.filter((id) => id !== d.id));
    }
  }

  /** Delete the error, downloaded and cancelled downloads. */
  async function clean(allUsers: boolean) {
    if (
      !window.confirm(
        `Delete all error, downloaded and cancelled tasks of ${
          allUsers ? "ALL USERS" : user
        } and their S3 files?`,
      )
    )
      return;
    setActionError("");
    setCleaning(true);
    try {
      const query = `?${new URLSearchParams({ user, all_users: String(allUsers) })}`;
      const res = await fetch(`/downloads${query}`, { method: "DELETE" });
      if (!res.ok) throw new Error(`Cannot clean (${res.status})`);
      const { failed } = await res.json();
      if (failed) setActionError(`${failed} tasks not deleted: S3 error`);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Cannot clean");
    } finally {
      setCleaning(false);
    }
  }

  const sorted = [...(downloads ?? [])].sort(
    (a, b) => compare(a, b, sort.key) * (sort.asc ? 1 : -1),
  );

  return (
    <section>
      <h2>Download Status</h2>
      <p>
        <button disabled={cleaning || !user} onClick={() => clean(false)}>
          Clean error, downloaded, cancelled
        </button>{" "}
        {isSuperUser && (
          <button
            className="danger"
            disabled={cleaning || !user}
            onClick={() => clean(true)}
          >
            Clean error, downloaded, cancelled as Admin
          </button>
        )}
      </p>
      {error && <p role="alert" className="error">{error}</p>}
      {actionError && <p role="alert" className="error">{actionError}</p>}
      {downloads?.length === 0 && <p>No downloads</p>}
      {downloads && downloads.length > 0 && (
        <div className="table">
          <table>
            <thead>
              <tr>
                {COLUMNS.map(({ key, label }) => {
                  const active = sort.key === key;
                  return (
                    <th
                      key={key}
                      aria-sort={
                        !active ? undefined : sort.asc ? "ascending" : "descending"
                      }
                    >
                      <button
                        className="sort"
                        onClick={() => setSort({ key, asc: !active || !sort.asc })}
                      >
                        {label}
                        <span aria-hidden="true">
                          {!active ? " ↕" : sort.asc ? " ▲" : " ▼"}
                        </span>
                      </button>
                    </th>
                  );
                })}
                <th>Cancel</th>
                <th>Delete</th>
                {isSuperUser && <th>Admin cancel</th>}
                {isSuperUser && <th>Admin delete</th>}
              </tr>
            </thead>
            <tbody>
              {sorted.map((d) => (
                <tr key={d.id}>
                  <td>{d.created}</td>
                  <td><code>{d.id}</code></td>
                  <td>{d.user}</td>
                  <td>{d.status}</td>
                  <td>{d.progress}%</td>
                  <td>{d.file_name}</td>
                  <td>{d.size_mb}</td>
                  <td>{d.path}</td>
                  <td>
                    {d.user === user && (
                      <button
                        disabled={
                          d.status !== "uploading" || busyIds.includes(d.id)
                        }
                        onClick={() => act(d, "cancel")}
                      >
                        Cancel
                      </button>
                    )}
                  </td>
                  <td>
                    {d.user === user && (
                      <button
                        disabled={busyIds.includes(d.id)}
                        onClick={() => act(d, "delete")}
                      >
                        Delete
                      </button>
                    )}
                  </td>
                  {isSuperUser && (
                    <>
                      <td>
                        <button
                          className="danger"
                          disabled={
                            d.status !== "uploading" || busyIds.includes(d.id)
                          }
                          onClick={() => act(d, "cancel", true)}
                        >
                          Cancel
                        </button>
                      </td>
                      <td>
                        <button
                          className="danger"
                          disabled={busyIds.includes(d.id)}
                          onClick={() => act(d, "delete", true)}
                        >
                          Delete
                        </button>
                      </td>
                    </>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
