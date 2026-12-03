/** Report the bytes downloaded so far and the total size (0 if unknown). */
export type OnProgress = (downloaded: number, total: number) => void;

/** Return the HTTPS URL of an S3 object. */
export function s3Url(bucket: string, region: string, key: string): string {
  const path = key.split("/").map(encodeURIComponent).join("/");
  return `https://${bucket}.s3.${region}.amazonaws.com/${path}`;
}

/**
 * Download a file with GET, reporting the progress after each chunk.
 *
 * `expectedSize` (bytes) is used if the response has no Content-Length.
 */
export async function get(
  url: string,
  expectedSize: number,
  onProgress: OnProgress,
  signal?: AbortSignal,
): Promise<Blob> {
  const res = await fetch(url, { signal });
  if (!res.ok || !res.body) throw new Error(`Download failed (${res.status})`);

  const total = Number(res.headers.get("Content-Length")) || expectedSize;
  const reader = res.body.getReader();
  const chunks: Uint8Array<ArrayBuffer>[] = [];
  let downloaded = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    downloaded += value.length;
    onProgress(downloaded, total);
  }
  return new Blob(chunks);
}
