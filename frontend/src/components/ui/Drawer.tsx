import { Drawer as AntDrawer, Typography } from "antd";
import type { ReactNode } from "react";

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
}) {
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
      focusable={onRestoreFocus ? { trap: true, focusTriggerAfterClose: false } : { trap: true }}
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
