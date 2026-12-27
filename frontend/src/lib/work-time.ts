/** 이보다 오래 손을 대지 않았으면 그동안은 일하지 않은 것으로 본다. */
export const IDLE_MS = 5 * 60_000;

/** 보낸 결과. dropped: 이번 값만 버림, retry: 연결이 끊겨 다시 보내야 함, closed: 이 과업은 더 받지 않음 */
export type Sent = "ok" | "dropped" | "retry" | "closed";

/** 과업 하나에 실제로 쓴 시간. 화면을 보며 손을 움직인 사이만 더하고, 멈춘 시간은 버린다. */
export class WorkTimer {
  private ms = 0;
  private last: number | null = null; // 마지막으로 손댄 때. null 이면 쉬는 중
  private closed = false;
  private sending: Promise<void> = Promise.resolve();
  /** 시간을 보낼 과업. 초안은 접수를 확정한 뒤에 생기므로 그 전에는 모아만 둔다. */
  task: string | null = null;

  private readonly send: (task: string, seconds: number) => Promise<Sent>;
  private readonly now: () => number;

  constructor(send: (task: string, seconds: number) => Promise<Sent>, now: () => number) {
    this.send = send;
    this.now = now;
  }

  resume() {
    this.touch();
    this.last = this.now();
  }

  touch() {
    if (this.last === null) return;
    const now = this.now();
    if (now - this.last <= IDLE_MS) this.ms += now - this.last;
    this.last = now;
  }

  pause() {
    this.touch();
    this.last = null;
  }

  /** 모은 시간을 보낸다. 먼저 보내던 것이 있으면 그것까지 끝나야 끝난다. */
  flush(): Promise<void> {
    this.sending = this.sending.then(() => this.deliver());
    return this.sending;
  }

  /** 초 단위로 보내고, 남은 1초 미만은 다음에 보낸다. */
  private async deliver(): Promise<void> {
    const seconds = Math.floor(this.ms / 1000);
    if (!this.task || this.closed || seconds < 1) return;
    this.ms -= seconds * 1000;
    const sent = await this.send(this.task, seconds);
    if (sent === "retry") this.ms += seconds * 1000;
    if (sent === "closed") this.closed = true;
  }
}
