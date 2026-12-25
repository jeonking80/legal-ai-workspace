/**
 * 서버의 위치값은 유니코드 코드포인트 기준이고 JS 문자열은 UTF-16 기준이다.
 * 이모지나 확장 한자가 하나만 있어도 뒤쪽 위치가 모두 밀리므로 경계에서 반드시 변환한다.
 */
export interface Range {
  start: number;
  end: number;
}

export class OffsetMap {
  readonly #starts: number[] | null; // 코드포인트 번호 → UTF-16 위치
  readonly #length: number;

  constructor(text: string) {
    this.#length = text.length;
    if (!/[\ud800-\udfff]/.test(text)) {
      this.#starts = null; // 두 기준이 같다
      return;
    }
    const starts: number[] = [];
    let position = 0;
    for (const char of text) {
      starts.push(position);
      position += char.length;
    }
    starts.push(position);
    this.#starts = starts;
  }

  toUtf16(value: number): number {
    const codePoint = Math.max(0, value);
    if (!this.#starts) return Math.min(codePoint, this.#length);
    return this.#starts[Math.min(codePoint, this.#starts.length - 1)] ?? 0;
  }

  toCodePoint(value: number): number {
    const utf16 = Math.max(0, value);
    if (!this.#starts) return Math.min(utf16, this.#length);
    let low = 0;
    let high = this.#starts.length - 1;
    while (low < high) {
      const middle = (low + high) >> 1;
      if ((this.#starts[middle] ?? 0) < utf16) low = middle + 1;
      else high = middle;
    }
    return low;
  }

  rangeToUtf16<T extends Range>(range: T): T {
    return { ...range, start: this.toUtf16(range.start), end: this.toUtf16(range.end) };
  }

  rangeToCodePoint<T extends Range>(range: T): T {
    return { ...range, start: this.toCodePoint(range.start), end: this.toCodePoint(range.end) };
  }
}

export function codePointLength(text: string): number {
  return [...text].length;
}
