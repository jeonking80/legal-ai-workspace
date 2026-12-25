const LAW_PREFIX_PARTS = 3; // 종류:문서:시행일

/** `statute:kr-…:2026-01-02:제7조:제2항` → `제7조 제2항` */
export function unitLabel(canonicalId: string): string {
  const path = canonicalId.split(":").slice(LAW_PREFIX_PARTS);
  return path.join(" ") || canonicalId;
}

const TITLE = /^\s*(제\d+조(?:의\d+)?|부칙|별표\s*\d*|별지\s*\d*\)?)\s*\(([^)\n]{1,40})\)/;

/** 조문 첫머리의 괄호 제목. 없으면 빈 문자열 */
export function articleTitle(body: string): string {
  return TITLE.exec(body)?.[2] ?? "";
}

export interface UnitLike {
  canonical_citation_id: string;
  article_no: string | null;
  paragraph_no: string | null;
  item_no: string | null;
  char_start: number;
  char_end: number;
}

export interface TocEntry<U extends UnitLike> {
  unit: U;
  children: U[];
}

/** 조·특약을 뼈대로, 그 아래 항을 가지로 묶는다. 앞 조문과 겹치는 단위는 뼈대로 쓰지 않는다. */
export function buildToc<U extends UnitLike>(units: readonly U[]): TocEntry<U>[] {
  const entries: TocEntry<U>[] = [];
  for (const unit of units) {
    const last = entries.at(-1);
    const inside = last && unit.char_start < last.unit.char_end;
    if (!unit.paragraph_no && !unit.item_no) {
      if (!inside) entries.push({ unit, children: [] });
    } else if (last && unit.paragraph_no && !unit.item_no) {
      last.children.push(unit);
    }
  }
  return entries;
}
