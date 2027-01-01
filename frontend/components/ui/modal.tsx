"use client";

import { useEffect, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { clsx } from "clsx";

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not([disabled])",
  "textarea:not([disabled])",
  "input:not([disabled])",
  "select:not([disabled])",
  '[tabindex]:not([tabindex="-1"])',
].join(",");

// 同时可能打开多层弹层（例如「添加项目」之上再弹目录选择器），
// 只有栈顶的弹层响应 Esc / Tab 循环。
const modalStack: symbol[] = [];

type ModalProps = {
  onClose: () => void;
  /** 是否允许 Esc / 点击遮罩关闭（loading 等场景可禁用）。 */
  dismissible?: boolean;
  ariaLabel?: string;
  ariaLabelledBy?: string;
  /** 遮罩层（fixed inset-0）的布局与背景类。 */
  containerClassName?: string;
  className?: string;
  children: ReactNode;
};

/**
 * 弹层基元：portal 到 body、fixed 全视口、遮罩点击关闭、Esc 关闭、
 * 焦点陷阱、打开时锁 body 滚动、关闭后归还焦点。
 * role="dialog" 放在全屏容器上，focus trap 覆盖其内部所有可聚焦元素。
 */
export function Modal({
  onClose,
  dismissible = true,
  ariaLabel,
  ariaLabelledBy,
  containerClassName,
  className,
  children,
}: ModalProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const dismissibleRef = useRef(dismissible);
  dismissibleRef.current = dismissible;

  useEffect(() => {
    if (typeof document === "undefined") return;
    const token = Symbol("modal");
    modalStack.push(token);

    const previouslyFocused = document.activeElement as HTMLElement | null;
    const previousOverflow = document.body.style.overflow;
    const previousPaddingRight = document.body.style.paddingRight;
    const scrollbarWidth = window.innerWidth - document.documentElement.clientWidth;
    document.body.style.overflow = "hidden";
    if (scrollbarWidth > 0) {
      document.body.style.paddingRight = `${scrollbarWidth}px`;
    }

    const focusFirst = () => {
      const container = containerRef.current;
      if (!container) return;
      const focusable = container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR);
      (focusable[0] ?? container).focus({ preventScroll: true });
    };
    const frame = window.requestAnimationFrame(focusFirst);

    function handleKeyDown(event: KeyboardEvent) {
      if (modalStack[modalStack.length - 1] !== token) return;
      if (event.key === "Escape") {
        if (!dismissibleRef.current) return;
        event.preventDefault();
        event.stopPropagation();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const container = containerRef.current;
      if (!container) return;
      const focusable = Array.from(
        container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
      ).filter((element) => element.getClientRects().length > 0);
      if (focusable.length === 0) {
        event.preventDefault();
        container.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement;
      if (event.shiftKey) {
        if (active === first || active === container || !container.contains(active)) {
          event.preventDefault();
          last.focus();
        }
      } else if (active === last || !container.contains(active)) {
        event.preventDefault();
        first.focus();
      }
    }

    document.addEventListener("keydown", handleKeyDown, true);

    return () => {
      window.cancelAnimationFrame(frame);
      document.removeEventListener("keydown", handleKeyDown, true);
      const index = modalStack.indexOf(token);
      if (index >= 0) modalStack.splice(index, 1);
      // 只有最外层关闭时才恢复 body 样式；内层关闭时外层仍然锁着。
      if (modalStack.length === 0) {
        document.body.style.overflow = previousOverflow;
        document.body.style.paddingRight = previousPaddingRight;
      }
      previouslyFocused?.focus?.({ preventScroll: true });
    };
  }, []);

  if (typeof document === "undefined") return null;

  return createPortal(
    <div
      ref={containerRef}
      role="dialog"
      aria-modal="true"
      aria-label={ariaLabel}
      aria-labelledby={ariaLabelledBy}
      tabIndex={-1}
      onMouseDown={(event) => {
        if (dismissible && event.target === event.currentTarget) {
          onCloseRef.current();
        }
      }}
      className={clsx("fixed inset-0 z-50 outline-none", containerClassName, className)}
    >
      {children}
    </div>,
    document.body,
  );
}
