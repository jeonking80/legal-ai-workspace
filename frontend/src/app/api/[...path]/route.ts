// 브라우저는 이 서버하고만 통신한다. 세션 쿠키가 같은 출처에만 머물고,
// 다른 사이트에서 보낸 변경 요청은 백엔드에 닿기 전에 거부한다.
import { isSameOrigin } from "@/lib/origin.ts";
import { backendUrl, BodyTooLargeError, readBody } from "@/lib/proxy.ts";

export const dynamic = "force-dynamic";

const BACKEND = process.env.BACKEND_URL ?? "http://127.0.0.1:8000";
// 백엔드의 업로드 한도(20MB)에 멀티파트 여유분을 더한 값
const MAX_BODY_BYTES = 20 * 1024 * 1024 + 64 * 1024;
const REQUEST_HEADERS = ["content-type", "cookie", "accept"];
const RESPONSE_HEADERS = ["content-type"];

function refuse(status: number, code: string, message: string): Response {
  return Response.json({ code, message }, { status });
}

function tooLarge(): Response {
  return refuse(413, "FILE_TOO_LARGE", "파일은 20MB 까지 올릴 수 있습니다");
}

async function forward(request: Request): Promise<Response> {
  const mutating = request.method !== "GET";
  if (mutating && !isSameOrigin(request.headers, new URL(request.url).protocol, process.env.PUBLIC_ORIGIN)) {
    return refuse(403, "CROSS_ORIGIN_BLOCKED", "다른 사이트에서 보낸 요청은 처리하지 않습니다");
  }
  let body: Uint8Array<ArrayBuffer> | undefined;
  if (mutating) {
    const length = request.headers.get("content-length");
    if (length !== null && !/^\d+$/.test(length)) {
      return refuse(400, "INVALID_LENGTH", "본문 길이가 올바르지 않습니다");
    }
    if (Number(length ?? 0) > MAX_BODY_BYTES) return tooLarge();
    try {
      // 길이를 밝히지 않은 요청(HTTP/2·앞단 프록시)도 받는다. 백엔드에는 fetch 가 실제 길이를 적어 보낸다.
      body = await readBody(request.body, MAX_BODY_BYTES);
    } catch (e) {
      if (e instanceof BodyTooLargeError) return tooLarge();
      throw e;
    }
  }
  const headers = new Headers();
  for (const name of REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const url = backendUrl(request.url, BACKEND);
  if (!url) return refuse(404, "NOT_FOUND", "없는 주소입니다");
  let upstream: Response;
  try {
    upstream = await fetch(url, {
      method: request.method,
      headers,
      body,
      cache: "no-store",
      redirect: "manual",
    });
  } catch {
    return refuse(502, "BACKEND_UNAVAILABLE", "서버에 연결하지 못했습니다. 잠시 뒤 다시 시도해 주세요");
  }
  const out = new Headers({ "cache-control": "no-store" });
  for (const name of RESPONSE_HEADERS) {
    const value = upstream.headers.get(name);
    if (value) out.set(name, value);
  }
  for (const cookie of upstream.headers.getSetCookie()) out.append("set-cookie", cookie);
  return new Response(upstream.status === 204 ? null : upstream.body, { status: upstream.status, headers: out });
}

export { forward as GET, forward as POST, forward as PUT };
