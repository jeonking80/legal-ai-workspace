/** 변경 요청의 Origin 이 이 서버와 같은지 본다. Origin 이 없으면 거부한다(브라우저는 항상 보낸다). */
export function isSameOrigin(headers: Headers): boolean {
  const origin = headers.get("origin");
  const host = headers.get("host");
  if (!origin || !host) return false;
  try {
    return new URL(origin).host === host;
  } catch {
    return false; // "null" 등
  }
}
