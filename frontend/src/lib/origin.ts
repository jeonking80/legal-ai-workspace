/**
 * 변경 요청의 Origin 이 이 서버와 같은지(스킴·호스트·포트) 본다. Origin 이 없으면 거부한다(브라우저는 항상 보낸다).
 * publicOrigin 을 정해 두면 그 값과 정확히 같아야 하고, 없으면 접속한 주소와 비교한다.
 */
export function isSameOrigin(headers: Headers, protocol: string, publicOrigin?: string): boolean {
  const origin = headers.get("origin");
  if (!origin) return false;
  if (publicOrigin) return origin === new URL(publicOrigin).origin;
  const host = headers.get("host");
  if (!host || (protocol !== "http:" && protocol !== "https:")) return false;
  try {
    const parsed = new URL(origin);
    return parsed.protocol === protocol && parsed.host === host;
  } catch {
    return false; // "null" 등
  }
}
