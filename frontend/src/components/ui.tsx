"use client";

import { useEffect, useRef, type ButtonHTMLAttributes, type ReactNode } from "react";

const VARIANTS = {
  primary: "bg-act text-white hover:bg-act-deep",
  plain: "border border-line bg-paper hover:bg-desk",
  quiet: "text-act hover:bg-act-soft",
};

export function Button({
  variant = "primary",
  className = "",
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: keyof typeof VARIANTS }) {
  return (
    <button
      type="button"
      {...props}
      className={`rounded-md px-4 py-2 text-sm font-semibold disabled:cursor-not-allowed disabled:opacity-45 ${VARIANTS[variant]} ${className}`}
    />
  );
}

const TONES = {
  info: "border-line bg-paper",
  warn: "border-[#f0b48a] bg-warn-soft text-warn",
  stop: "border-stop/40 bg-[#fdeceb] text-stop",
};

export function Notice({ tone = "info", children }: { tone?: keyof typeof TONES; children: ReactNode }) {
  return (
    <div role={tone === "info" ? "status" : "alert"} className={`rounded-md border px-3 py-2 text-sm ${TONES[tone]}`}>
      {children}
    </div>
  );
}

export function Disclaimer() {
  return (
    <p className="sticky top-0 z-10 bg-ink px-4 py-1.5 text-center text-sm font-semibold text-white">
      법률 자문 아님(검토용 보조 도구)
    </p>
  );
}

/** 열려 있는 동안만 렌더링한다. Esc 로 닫히고 초점은 브라우저가 가둔다. */
export function Modal({
  title,
  onClose,
  children,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);
  return (
    <dialog
      ref={ref}
      aria-label={title}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      className="m-auto max-h-[85vh] w-[min(560px,calc(100vw-32px))] overflow-y-auto rounded-lg bg-paper p-6 text-ink shadow-2xl"
    >
      <h2 className="text-xl font-bold">{title}</h2>
      {children}
    </dialog>
  );
}
