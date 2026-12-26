import { TABLE } from "@/components/eval-runs";
import { Button } from "@/components/ui";
import type { ComparedSide, Comparison } from "@/lib/api";
import { CHANGES, DATASETS, delta, percent, showValue, TAGS, when } from "@/lib/evals";

const ORDER = ["worse", "improved", "pending"] as const;

const side = (s: ComparedSide) =>
  s.score !== null ? `${s.score}점` : s.pending ? "판정 대기" : s.total > 1 ? `${s.passed}/${s.total}회 통과` : s.passed ? "통과" : "실패";

export function EvalComparison({ comparison, onBack }: { comparison: Comparison; onBack: () => void }) {
  const { base, target, config_changes, items, tags } = comparison;
  const same = items.filter((i) => i.change === "same").length;
  const measured = base.is_measurement && target.is_measurement;
  return (
    <section aria-label="실행 비교">
      <Button variant="quiet" className="-ml-4" onClick={onBack}>
        목록으로
      </Button>
      <h2 className="mt-1 text-xl font-bold">{DATASETS[base.dataset] ?? base.dataset}</h2>
      <p className="mt-1 text-sm text-mute">
        기준 {when(base.created_at)}, 비교 {when(target.created_at)}
      </p>

      <h3 className="mt-6 font-bold">지표</h3>
      {measured ? (
        <div className="mt-2 overflow-x-auto rounded-lg border border-line bg-paper">
          <table className={TABLE}>
            <thead>
              <tr>
                <th>지표</th>
                <th>기준</th>
                <th>비교</th>
                <th>차이</th>
              </tr>
            </thead>
            <tbody>
              {base.headline.map((m) => {
                const other = target.headline.find((t) => t.key === m.key);
                return (
                  other && (
                    <tr key={m.key}>
                      <td>{m.label}</td>
                      <td>{percent(m)}</td>
                      <td>{percent(other)}</td>
                      <td className="font-semibold">{delta(m, other)}</td>
                    </tr>
                  )
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="mt-2 text-sm text-mute">모의 응답으로 돌린 실행이 있어 품질 지표를 견주지 않습니다.</p>
      )}

      <h3 className="mt-6 font-bold">달라진 설정</h3>
      {config_changes.length === 0 ? (
        <p className="mt-2 text-sm text-mute">기록된 설정은 같습니다.</p>
      ) : (
        <ul className="mt-2 space-y-1 text-sm">
          {config_changes.map((c) => (
            <li key={c.key}>
              <span className="font-semibold">{c.key}</span>: {showValue(c.base)}에서 {showValue(c.target)}(으)로
            </li>
          ))}
        </ul>
      )}

      {ORDER.map((change) => {
        const found = items.filter((i) => i.change === change);
        return (
          <section key={change} aria-label={CHANGES[change]}>
            <h3 className="mt-6 font-bold">
              {CHANGES[change]} {found.length}문항
            </h3>
            <ul className="mt-2 space-y-1 text-sm">
              {found.map((i) => (
                <li key={i.item_id}>
                  <span className="font-semibold">{i.item_id}</span> {i.title}{" "}
                  <span className="text-mute">
                    (기준 {side(i.base)}, 비교 {side(i.target)})
                  </span>
                </li>
              ))}
            </ul>
          </section>
        );
      })}
      <p className="mt-6 text-sm text-mute">나머지 {same}문항은 결과가 같습니다.</p>

      <h3 className="mt-6 font-bold">사람이 붙인 오류 분류</h3>
      <ul className="mt-2 flex flex-wrap gap-x-6 gap-y-1 text-sm">
        {tags.map((t) => (
          <li key={t.tag}>
            {TAGS[t.tag] ?? t.tag}: 기준 {t.base}건, 비교 {t.target}건
          </li>
        ))}
      </ul>
    </section>
  );
}
