"use client";

import { useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";
import { Button, Disclaimer, Notice } from "@/components/ui";
import { api, messageOf } from "@/lib/api";

const FIELD = "mt-1 w-full rounded-md border border-line bg-paper px-3 py-2.5 text-base";

export default function LoginPage() {
  const router = useRouter();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setBusy(true);
    setError("");
    try {
      await api.login(String(form.get("email")), String(form.get("password")));
      router.replace("/");
    } catch (e) {
      setError(messageOf(e));
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-full flex-col">
      <Disclaimer />
      <main className="m-auto w-full max-w-sm px-4 py-12">
        <h1 className="text-3xl font-extrabold tracking-tight">리걸AI 워크스페이스</h1>
        <p className="mt-2 text-mute">주택임대차 문서를 검토하고, 원문 근거가 확인된 답만 봅니다.</p>
        <form onSubmit={submit} className="mt-8 space-y-4">
          <label className="block text-sm font-semibold">
            이메일
            <input name="email" type="email" required autoComplete="username" className={FIELD} />
          </label>
          <label className="block text-sm font-semibold">
            비밀번호
            <input name="password" type="password" required autoComplete="current-password" className={FIELD} />
          </label>
          {error && <Notice tone="stop">{error}</Notice>}
          <Button type="submit" disabled={busy} className="w-full">
            {busy ? "로그인하는 중" : "로그인"}
          </Button>
        </form>
        <p className="mt-6 text-sm text-mute">계정은 운영자가 만들어 드립니다.</p>
      </main>
    </div>
  );
}
