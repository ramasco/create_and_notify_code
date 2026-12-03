import { useState } from "react";
import { DownloadsList } from "./DownloadsList";
import { SingleDownload } from "./SingleDownload";

declare const __WINDOWS_USER__: string; // set in vite.config.ts

/** Page with the download form and the list of downloads. */
export function App() {
  const [user, setUser] = useState(__WINDOWS_USER__);

  return (
    <>
      <SingleDownload user={user} onUserChange={setUser} />
      <DownloadsList user={user.trim()} />
    </>
  );
}
