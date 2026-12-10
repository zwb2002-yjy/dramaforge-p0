import { Drawer as AntDrawer, Typography } from "antd";
import { useEffect, type ReactNode } from "react";

export function Drawer({
  open,
  onClose,
  onOpenComplete,
  onRestoreFocus,
  title,
  kicker,
  children,
  actions,
  size = "default",
  testId,
  placement = "right",
  closeLabel = "关闭",
  className,
  inline = false,
  modal = true,
}: {
  open: boolean;
  onClose: () => void;
  onOpenComplete?: () => void;
  onRestoreFocus?: () => void;
  title: string;
  kicker?: string;
  children?: ReactNode;
  actions?: ReactNode;
  size?: "default" | "wide";
  testId?: string;
  placement?: "left" | "right";
  closeLabel?: string;
  className?: string;
  inline?: boolean;
  /**
   * A modal drawer owns the whole surface. A non-modal one leaves the page behind it
   * operable, so the project conversation stays usable while a tool is open.
   */
  modal?: boolean;
}) {
  // Escape must keep closing the drawer after a nested dialog (such as the asset
  // draft form) has been dismissed; the browser then leaves the key to the page.
  // Ant Design already closes the drawer that holds focus, so this listener only
  // covers the case where focus sits outside every drawer.
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      // A nested drawer is opened later and owns Escape while it is up.
      if (document.querySelectorAll('[role="dialog"]').length > 1) return;
      const active = document.activeElement;
      if (active instanceof Element && active.closest(".ant-drawer")) return;
      onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  return (
    <AntDrawer
      open={open}
      onClose={onClose}
      afterOpenChange={(visible) => {
        if (visible) onOpenComplete?.();
        else onRestoreFocus?.();
      }}
      getContainer={inline ? false : undefined}
      rootStyle={inline ? { position: "fixed" } : undefined}
      mask={modal ? undefined : false}
      focusable={
        modal
          ? onRestoreFocus
            ? { trap: true, focusTriggerAfterClose: false }
            : { trap: true }
          : { trap: false, focusTriggerAfterClose: false }
      }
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
      placement={placement}
      rootClassName={className}
      size={size === "wide" ? "large" : "default"}
      footer={actions}
      destroyOnHidden={false}
      closable={{ "aria-label": closeLabel }}
      data-testid={testId}
    >
      {children}
    </AntDrawer>
  );
}
