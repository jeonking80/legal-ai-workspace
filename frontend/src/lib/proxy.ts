export class BodyTooLargeError extends Error {}

/** 본문을 메모리에만 모은다. 길이 헤더를 믿지 않고 실제로 받은 크기가 상한을 넘으면 바로 멈춘다. */
export async function readBody(stream: ReadableStream<Uint8Array> | null, limit: number): Promise<Uint8Array<ArrayBuffer>> {
  const chunks: Uint8Array[] = [];
  let total = 0;
  if (stream) {
    const reader = stream.getReader();
    for (let next = await reader.read(); !next.done; next = await reader.read()) {
      total += next.value.byteLength;
      if (total > limit) {
        await reader.cancel().catch(() => undefined);
        throw new BodyTooLargeError();
      }
      chunks.push(next.value);
    }
  }
  const body = new Uint8Array(total);
  let position = 0;
  for (const chunk of chunks) {
    body.set(chunk, position);
    position += chunk.byteLength;
  }
  return body;
}

/** 요청 주소를 백엔드 주소로 바꾼다. 백엔드의 /api 밖으로 나가면 null */
export function backendUrl(requestUrl: string, backend: string): URL | null {
  const { pathname, search } = new URL(requestUrl);
  const target = new URL(pathname + search, backend);
  return target.origin === new URL(backend).origin && target.pathname.startsWith("/api/") ? target : null;
}
