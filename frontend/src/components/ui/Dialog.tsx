import { Modal, Typography } from "antd";
import { useEffect, type ReactNode } from "react";

// A drawer and a modal can be open at once (the settings drawer behind the
// provider dialog). antd closes the modal from a window-capture handler, which
// runs before any drawer listener can inspect the DOM, so the modal claims the
// keystroke itself: a drawer that sees a claimed event stays open.
export const modalClaimedEscapes = new WeakSet<KeyboardEvent>();

export function Dialog({
  open,
  title,
  kicker,
  onClose,
  children,
  actions,
  size = "default",
  testId,
  afterClose,
}: {
  open: boolean;
  title: string;
  kicker?: string;
  onClose: () => void;
  children: ReactNode;
  actions?: ReactNode;
  size?: "default" | "wide";
  testId?: string;
  afterClose?: () => void;
}) {
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") modalClaimedEscapes.add(event);
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [open]);

  return (
    <Modal
      open={open}
      destroyOnHidden
      afterClose={afterClose}
      centered
      title={
        <span role="heading" aria-level={2}>
          {kicker && (
            <Typography.Text aria-hidden="true" type="secondary">
              {kicker} ·{" "}
            </Typography.Text>
          )}
          {title}
        </span>
      }
      onCancel={onClose}
      footer={actions ?? null}
      width={
        size === "wide" ? "var(--df-dialog-wide-width, 64rem)" : "var(--df-dialog-width, 38rem)"
      }
      closable={{ "aria-label": "关闭" }}
      modalRender={(node) => <div data-testid={testId}>{node}</div>}
    >
      {children}
    </Modal>
  );
}
