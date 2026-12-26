"use client";

import { useCallback, useEffect, useState } from "react";
import { CostConfirm } from "@/components/eval-cost";
import { useNotedSave } from "@/components/eval-note";
import { TABLE } from "@/components/eval-runs";
import { Button, Notice } from "@/components/ui";
import { api, messageOf, type ConfigOverview, type ConfigVersion } from "@/lib/api";
import { DATASETS, isChanged, SEARCH_LABELS, when } from "@/lib/evals";

export function ConfigVersions({
  canEdit,
  onError,
  onStarted,
}: {
  canEdit: boolean;
  onError: (e: unknown) => void;
  onStarted: () => void;
}) {
  const [found, setFound] = useState<ConfigOverview | null>(null);
  const [openId, setOpenId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const load = useCallback(async () => {
    try {
      setFound(await api.configs());
    } catch (e) {
      setError(messageOf(e));
      onError(e);
    }
  }, [onError]);
  useEffect(() => {
    api.configs().then(setFound, (e) => {
      setError(messageOf(e));
      onError(e);
    });
  }, [onError]);

  const opened = found?.versions.find((v) => v.id === openId);
  if (found && opened)
    return (
      <VersionDetail
        key={opened.id}
        version={opened}
        overview={found}
        canEdit={canEdit}
        onError={onError}
        onStarted={onStarted}
        onBack={() => setOpenId(null)}
        onChanged={async (id) => {
          await load();
          setOpenId(id);
        }}
      />
    );
  return (
    <section aria-label="설정 버전 목록">
      {error && <Notice tone="stop">{error}</Notice>}
      {!found && !error && <p className="text-mute">불러오는 중입니다.</p>}
      {found && (
        <>
          <p className="mb-3 text-sm text-mute">
            지시문의 업무 규칙과 검색 수치입니다. 저장하면 새 버전이 되고, 평가를 통과해야 운영할 수 있습니다.
          </p>
          <div className="overflow-x-auto rounded-lg border border-line bg-paper">
            <table className={TABLE}>
              <thead>
                <tr>
                  <th>버전</th>
                  <th>메모</th>
                  <th>만든 때</th>
                  <th>상태</th>
                </tr>
              </thead>
              <tbody>
                {found.versions.map((v) => (
                  <tr key={v.id}>
                    <td>
                      <button
                        type="button"
                        className="font-semibold text-act hover:underline"
                        onClick={() => setOpenId(v.id)}
                      >
                        {v.version_tag}
                      </button>
                    </td>
                    <td>{v.note}</td>
                    <td>
                      {when(v.created_at)}
                      {v.author && ` · ${v.author}`}
                    </td>
                    <td>{stateOf(v)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </section>
  );
}

function stateOf(version: ConfigVersion): string {
  if (version.is_active) return "운영 중";
  if (version.activated_at) return "운영한 적 있음";
  return version.gates.every((g) => g.met) ? "운영할 수 있음" : "평가 필요";
}

function VersionDetail({
  version,
  overview,
  canEdit,
  onError,
  onStarted,
  onBack,
  onChanged,
}: {
  version: ConfigVersion;
  overview: ConfigOverview;
  canEdit: boolean;
  onError: (e: unknown) => void;
  onStarted: () => void;
  onBack: () => void;
  onChanged: (id: string) => Promise<void>;
}) {
  const [prompts, setPrompts] = useState(version.prompts);
  const [numbers, setNumbers] = useState(() =>
    Object.fromEntries(Object.entries(version.search).map(([k, v]) => [k, String(v)])),
  );
  const [dataset, setDataset] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const noted = useNotedSave(onError);

  const search = Object.fromEntries(Object.entries(numbers).map(([k, v]) => [k, Number(v)]));
  const changed = isChanged(version, { prompts, search });
  const valid = Object.entries(overview.limits).every(([key, { min, max, integer }]) => {
    const value = search[key];
    return (
      !!numbers[key]?.trim() && value !== undefined && value >= min && value <= max && (!integer || Number.isInteger(value))
    );
  });
  const ready = version.activated_at !== null || version.gates.every((g) => g.met);

  async function activate() {
    setBusy(true);
    setError("");
    try {
      await api.activateConfig(version.id);
      await onChanged(version.id);
    } catch (e) {
      setError(messageOf(e));
      onError(e);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-label="설정 버전">
      <Button variant="quiet" className="-ml-4" onClick={onBack}>
        버전 목록으로
      </Button>
      <h2 className="mt-1 text-xl font-bold">
        {version.version_tag} <span className="text-sm font-semibold text-mute">{stateOf(version)}</span>
      </h2>
      <p className="mt-1 text-sm text-mute">{version.note}</p>
      {error && (
        <div className="mt-3">
          <Notice tone="stop">{error}</Notice>
        </div>
      )}
      {version.gates.length > 0 && (
        <ul aria-label="운영 조건" className="mt-3 space-y-1 text-sm">
          {version.gates.map((g) => (
            <li key={g.dataset}>
              <span className="font-semibold">{DATASETS[g.dataset] ?? g.dataset}</span>:{" "}
              {g.met ? "통과" : g.reason}
            </li>
          ))}
        </ul>
      )}
      {canEdit && (
        <div className="mt-4 flex flex-wrap items-center gap-2">
          {!version.is_active && (
            <Button disabled={busy || changed || !ready} onClick={() => void activate()}>
              이 버전으로 운영
            </Button>
          )}
          {Object.entries(DATASETS).map(([name, label]) => (
            <Button
              key={name}
              variant="plain"
              disabled={changed || !overview.can_run}
              onClick={() => setDataset(name)}
            >
              {label} 평가
            </Button>
          ))}
          {!overview.can_run && (
            <p className="text-sm text-mute">이 서버는 실제 AI 호출이 꺼져 있어 평가를 시작할 수 없습니다.</p>
          )}
          {changed && <p className="text-sm text-mute">고친 내용은 새 버전으로 저장한 뒤 평가할 수 있습니다.</p>}
        </div>
      )}
      {dataset && (
        <CostConfirm
          title={`${version.version_tag}: ${DATASETS[dataset]} 평가`}
          estimate={() => api.estimateRun(dataset, version.id)}
          run={(cost) => api.startRun(dataset, version.id, cost)}
          onDone={onStarted}
          onClose={() => setDataset(null)}
          onError={onError}
        />
      )}

      {overview.stages.map(({ stage, label, segments }) => {
        const length = Object.values(prompts[stage] ?? {}).reduce((n, t) => n + t.length, 0);
        return (
          <section key={stage} aria-label={label} className="mt-6 rounded-lg border border-line bg-paper p-5">
            <h3 className="font-bold">
              {label}{" "}
              <span className="text-[13px] font-normal text-mute">
                규칙 {length.toLocaleString()}/{overview.max_stage_chars.toLocaleString()}자
              </span>
            </h3>
            {segments.map((s, i) =>
              "text" in s ? (
                // 칸 사이의 줄바꿈과 번호만 있는 토막은 보여 줄 것이 없다.
                !/^[\s\d.]*$/.test(s.text) && (
                <details key={i} className="mt-3 text-sm">
                  <summary className="text-mute">고칠 수 없는 문구: {s.text.trim().split("\n")[0]?.slice(0, 40)}</summary>
                  <p className="mt-2 leading-relaxed whitespace-pre-wrap text-mute">{s.text.trim()}</p>
                </details>
                )
              ) : (
                <label key={i} className="mt-3 block text-sm font-semibold">
                  {s.label}
                  {s.optional && " (선택)"}
                  <textarea
                    value={prompts[stage]?.[s.slot] ?? ""}
                    readOnly={!canEdit}
                    rows={3}
                    onChange={(e) => {
                      setPrompts({ ...prompts, [stage]: { ...prompts[stage], [s.slot]: e.target.value } });
                      noted.recheck();
                    }}
                    className="mt-1 w-full rounded-md border border-line bg-paper px-3 py-2 text-sm leading-relaxed font-normal"
                  />
                </label>
              ),
            )}
          </section>
        );
      })}
      <details className="mt-6 text-sm">
        <summary className="font-semibold">근거 재검증 지시문(고칠 수 없음)</summary>
        <p className="mt-2 leading-relaxed whitespace-pre-wrap text-mute">{overview.verify}</p>
      </details>

      <section aria-label="검색 수치" className="mt-6 rounded-lg border border-line bg-paper p-5">
        <h3 className="font-bold">검색 수치</h3>
        <div className="mt-3 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {Object.entries(overview.limits).map(([key, { min, max, integer }]) => (
            <label key={key} className="block text-sm font-semibold">
              {SEARCH_LABELS[key] ?? key} ({min}~{max})
              <input
                type="number"
                min={min}
                max={max}
                step={integer ? 1 : "any"}
                readOnly={!canEdit}
                value={numbers[key] ?? ""}
                onChange={(e) => setNumbers({ ...numbers, [key]: e.target.value })}
                className="mt-1 w-full rounded-md border border-line bg-paper px-3 py-2 text-sm font-normal"
              />
            </label>
          ))}
        </div>
        {!valid && <p className="mt-3 text-sm text-warn">괄호 안의 범위에 맞게 적어 주세요.</p>}
      </section>

      {canEdit && changed && (
        <form
          aria-label="새 버전 저장"
          className="mt-6 space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            let id = "";
            void noted
              .save(async (extra) => {
                ({ id } = await api.saveConfig({ base_id: version.id, prompts, search, ...extra }));
              })
              .then(async (saved) => {
                if (saved) await onChanged(id);
              });
          }}
        >
          {noted.field("무엇을 왜 바꿨나요", 200)}
          <Button type="submit" disabled={noted.busy || !valid || !noted.note.trim()}>
            새 버전으로 저장
          </Button>
        </form>
      )}
    </section>
  );
}
