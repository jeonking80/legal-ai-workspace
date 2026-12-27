"use client";

import { useState, type FormEvent } from "react";
import { MaskList } from "@/components/mask-list";
import { MaskableText } from "@/components/maskable-text";
import { Button, Modal, Notice } from "@/components/ui";
import {
  api,
  ApiError,
  messageOf,
  type Aliases,
  type BindingPreview,
  type DocumentSummary,
  type DraftType,
} from "@/lib/api";
import { aliasName, aliasOptions, DOC_NAMES, tokenKind, unbound } from "@/lib/draft";
import { codePointLength, OffsetMap } from "@/lib/offsets";
import type { PiiSpan } from "@/lib/spans";

const MIN_FACTS = 10;
const MAX_FACTS = 10_000;
const MAX_DOCUMENTS = 5;

interface Pending {
  id: string;
  facts: string;
  spans: PiiSpan[];
}

/** 사실관계 입력 → 개인정보 검수(필수) → 당사자 매칭. 확정하기 전에는 아무것도 저장하지 않는다. */
export function DraftIntake({
  documents,
  onSubmitted,
  onCreated,
  onCancel,
  onError,
}: {
  documents: DocumentSummary[];
  /** 서버가 사실관계를 접수했다. 작업 시간은 서버가 알려 준 시작 시각부터 잰다. */
  onSubmitted: (startedAt: string) => void;
  onCreated: (id: string) => void;
  onCancel: () => void;
  onError: (error: unknown) => void;
}) {
  const [type, setType] = useState<DraftType>("notice");
  const [facts, setFacts] = useState("");
  const [attached, setAttached] = useState<string[]>([]);
  const [pending, setPending] = useState<Pending | null>(null);
  const [binding, setBinding] = useState<BindingPreview | null>(null);
  const [picks, setPicks] = useState<Aliases>({});
  const [matched, setMatched] = useState(""); // picks 를 고를 때 본 글의 해시
  const [previous, setPrevious] = useState<string | undefined>(undefined); // 앞서 접수한 번호
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const mine = documents.filter((d) => !d.is_public_corpus);
  const length = codePointLength(facts.trim());

  async function guarded(work: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await work();
    } catch (e) {
      // 임시로 둔 원문이 지워졌으면 입력부터 다시 한다. 적은 글은 화면에 남아 있다.
      if (e instanceof ApiError && e.status === 404) {
        setPending(null);
        setBinding(null);
      }
      if (e instanceof ApiError && (e.code === "VERSION_CONFLICT" || e.code === "UNMASKED_PII")) setBinding(null);
      setError(messageOf(e));
      onError(e);
    } finally {
      setBusy(false);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void guarded(async () => {
      const created = await api.createDraft({
        doc_type: type,
        facts,
        document_ids: attached,
        previous_id: previous,
      });
      setPrevious(created.draft_id);
      onSubmitted(created.started_at);
      const map = new OffsetMap(created.facts);
      setMatched("");
      setPending({
        id: created.draft_id,
        facts: created.facts,
        spans: created.spans.map((s) => map.rangeToUtf16(s)),
      });
    });
  }

  const codeSpans = ({ facts: text, spans }: Pending) => {
    const map = new OffsetMap(text);
    return spans.map((s) => map.rangeToCodePoint(s));
  };

  function match(current: Pending) {
    void guarded(async () => {
      const next = await api.previewDraft(current.id, codeSpans(current));
      // 가린 곳이 달라지면 [인물A] 가 가리키는 사람도 달라지므로 앞서 고른 역할을 버린다.
      if (next.facts_sha256 !== matched) setPicks({});
      setMatched(next.facts_sha256);
      setBinding(next);
    });
  }

  function start(current: Pending, { facts_sha256 }: BindingPreview) {
    void guarded(async () => {
      await api.confirmDraft(current.id, { spans: codeSpans(current), facts_sha256, aliases: picks });
      onCreated(current.id);
    });
  }

  function pick(source: string, token: string, alias: string) {
    setPicks((old) => {
      const next = { ...old[source] };
      if (alias) next[token] = alias;
      else delete next[token];
      return { ...old, [source]: next };
    });
  }

  const left = binding ? unbound(binding.sources, picks) : 0;
  return (
    <div className="p-5">
      {pending ? (
        <div className="space-y-4">
          <div>
            <h2 className="text-lg font-bold">사실관계에서 가릴 개인정보를 확인해 주세요</h2>
            <p className="mt-1 text-sm text-mute">
              검게 표시한 부분은 가명으로 바뀝니다. 빠진 곳은 끌어서 선택하거나 아래에 직접 적으세요.
            </p>
          </div>
          <MaskableText
            text={pending.facts}
            spans={pending.spans}
            onChange={(spans) => setPending({ ...pending, spans })}
            label="사실관계에서 가릴 부분 선택"
            className="rounded-md border border-line bg-paper p-3 leading-relaxed"
          />
          <MaskList
            text={pending.facts}
            spans={pending.spans}
            onChange={(spans) => setPending({ ...pending, spans })}
          />
          {error && !binding && <Notice tone="stop">{error}</Notice>}
          <div className="flex gap-2">
            <Button disabled={busy} onClick={() => match(pending)}>
              {busy && !binding ? "가명을 정리하는 중" : "다음: 당사자 확인"}
            </Button>
            <Button variant="plain" disabled={busy} onClick={() => setPending(null)}>
              사실관계 고치기
            </Button>
          </div>
        </div>
      ) : (
        <form onSubmit={submit} className="space-y-4">
          <h2 className="text-lg font-bold">새 초안</h2>
          <fieldset>
            <legend className="text-sm font-bold">서면 종류</legend>
            <div className="mt-1 flex gap-5 text-sm">
              {(Object.keys(DOC_NAMES) as DraftType[]).map((value) => (
                <label key={value} className="flex items-center gap-2 py-1">
                  <input type="radio" name="draft_type" checked={type === value} onChange={() => setType(value)} />
                  {DOC_NAMES[value]}
                </label>
              ))}
            </div>
          </fieldset>
          <div>
            <label htmlFor="facts" className="text-sm font-bold">
              사실관계
            </label>
            <textarea
              id="facts"
              rows={9}
              value={facts}
              onChange={(e) => setFacts(e.target.value)}
              placeholder="누가, 언제, 무엇을 했고 지금 무엇이 문제인지 적어 주세요. 가상 사건만 넣을 수 있습니다."
              className="mt-1 w-full resize-y rounded-md border border-line bg-paper px-3 py-2.5 leading-relaxed"
            />
            <p className={`text-sm tabular-nums ${length > MAX_FACTS ? "font-bold text-stop" : "text-mute"}`}>
              {length.toLocaleString()}/{MAX_FACTS.toLocaleString()}자
            </p>
          </div>
          {mine.length > 0 && (
            <fieldset>
              <legend className="text-sm font-bold">함께 볼 내 문서 ({MAX_DOCUMENTS}개까지)</legend>
              {mine.map((d) => (
                <label key={d.id} className="flex items-center gap-2 py-1 text-sm">
                  <input
                    type="checkbox"
                    checked={attached.includes(d.id)}
                    disabled={!attached.includes(d.id) && attached.length >= MAX_DOCUMENTS}
                    onChange={() =>
                      setAttached((old) => (old.includes(d.id) ? old.filter((x) => x !== d.id) : [...old, d.id]))
                    }
                  />
                  {d.title}
                </label>
              ))}
            </fieldset>
          )}
          {error && <Notice tone="stop">{error}</Notice>}
          <div className="flex gap-2">
            <Button type="submit" disabled={busy || length < MIN_FACTS || length > MAX_FACTS}>
              {busy ? "개인정보를 찾는 중" : "다음: 개인정보 확인"}
            </Button>
            <Button variant="plain" disabled={busy} onClick={onCancel}>
              취소
            </Button>
          </div>
        </form>
      )}

      {pending && binding && (
        <Modal title="누가 누구인지 정해 주세요" onClose={() => !busy && setBinding(null)}>
          <p className="mt-2 text-sm text-mute">
            가명은 자료마다 따로 매겨서, 사실관계의 [인물A]와 계약서의 [인물A]가 다른 사람일 수 있습니다. 같은 사람이면
            같은 역할을 고르세요. 인물은 모두 정해야 합니다.
          </p>
          {binding.sources.every((s) => s.tokens.length === 0) && (
            <p className="mt-4 text-sm">가명이 없어 정할 것이 없습니다.</p>
          )}
          {binding.sources
            .filter((s) => s.tokens.length > 0)
            .map((s) => (
              <section key={s.key} className="mt-4">
                <h3 className="font-bold">{s.label}</h3>
                <ul className="divide-y divide-line">
                  {s.tokens.map(({ token, hint }) => {
                    const person = tokenKind(token) === "인물";
                    const value = picks[s.key]?.[token] ?? "";
                    return (
                      <li key={token} className="grid gap-x-3 py-2 text-sm sm:grid-cols-[1fr_11rem]">
                        <div className="min-w-0">
                          <span className="font-semibold">{token}</span>
                          <p className="text-mute">{hint}</p>
                        </div>
                        <select
                          aria-label={`${s.label} ${token}`}
                          value={value}
                          onChange={(e) => pick(s.key, token, e.target.value)}
                          className="h-9 rounded-md border border-line bg-paper px-2"
                        >
                          <option value="">{person ? "역할 고르기" : "이 자료의 것으로 구분"}</option>
                          {aliasOptions(s.key, token, picks).map((o) => (
                            <option key={o.alias} value={o.alias} disabled={o.taken}>
                              {aliasName(o.alias)}
                            </option>
                          ))}
                        </select>
                      </li>
                    );
                  })}
                </ul>
              </section>
            ))}
          {error && (
            <div className="mt-3">
              <Notice tone="stop">{error}</Notice>
            </div>
          )}
          <p className="mt-4 text-sm text-mute">시작하면 가린 글만 저장하고, 입력한 원문은 바로 지웁니다.</p>
          <div className="mt-4 flex items-center justify-end gap-2">
            {left > 0 && <span className="mr-auto text-sm font-semibold text-warn">{left}명이 남았습니다</span>}
            <Button variant="plain" disabled={busy} onClick={() => setBinding(null)}>
              뒤로
            </Button>
            <Button disabled={busy || left > 0} onClick={() => start(pending, binding)}>
              {busy ? "저장하는 중" : "초안 작성 시작"}
            </Button>
          </div>
        </Modal>
      )}
    </div>
  );
}
