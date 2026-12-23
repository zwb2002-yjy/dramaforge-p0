import { Drawer as AntDrawer, Typography } from "antd";
import { forwardRef, useEffect, useRef, type ReactNode } from "react";
import { modalClaimedEscapes } from "./Dialog";

// One Escape closes exactly one surface: the first drawer that acts on the event
// records it here, so sibling listeners (and repeated dispatch) stay silent.
const handledEscapes = new WeakSet<KeyboardEvent>();

// A marker inside the drawer title; walking up from it reaches this drawer's own
// ant-drawer root, which is how the listener learns which drawer it belongs to.
const DrawerRootMarker = forwardRef<HTMLSpanElement>(function DrawerRootMarker(_, ref) {
  return <span ref={ref} hidden aria-hidden="true" />;
});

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
  inPlace = false,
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
  /** A non-modal drawer in its parent layout, not over another column. */
  inPlace?: boolean;
  /**
   * A modal drawer owns the whole surface. A non-modal one leaves the page behind it
   * operable, so the project conversation stays usable while a tool is open.
   */
  modal?: boolean;
}) {
  // Escape must keep closing the drawer after a nested dialog (such as the asset
  // draft form) has been dismissed; the browser then leaves the key to the page.
  // Ant Design's own Escape handling is disabled below, so this listener is the
  // single owner: one Escape closes exactly one drawer. Several drawers may be
  // open at once (a non-modal tool drawer plus a nested one); Escape belongs to
  // the topmost open drawer, which is the last one in DOM order.
  const rootRef = useRef<HTMLSpanElement | null>(null);
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      if (handledEscapes.has(event)) return;
      // An open antd Modal claims its own Escape via a window-capture listener
      // (Dialog), because antd closes the modal before a drawer listener can
      // still observe it in the DOM.
      if (modalClaimedEscapes.has(event)) return;
      // Open drawers, in DOM order. antd keeps a closed drawer's content mounted, so
      // the open modifier class — not content presence — decides which roots are up.
      const openRoots = [...document.querySelectorAll<HTMLElement>(".ant-drawer")].filter((node) =>
        node.className.toString().includes("ant-drawer-open"),
      );
      const ownRoot = rootRef.current?.closest(".ant-drawer") ?? null;
      if (openRoots.length === 0 || openRoots[openRoots.length - 1] !== ownRoot) return;
      handledEscapes.add(event);
      onClose();
    };
    // Bubble phase: an active timeline gesture consumes Escape at capture on its
    // own element and stops propagation, so a drag never closes this drawer.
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
      getContainer={inline || inPlace ? false : undefined}
      rootStyle={
        inPlace
          ? { position: "relative", inset: "auto", zIndex: "auto" }
          : inline
            ? { position: "fixed" }
            : undefined
      }
      {...(inPlace && {
        "aria-modal": false,
        autoFocus: false,
        // No sliding across the neighboring conversation, even during open/close.
        motion: { motionAppear: false, motionEnter: false, motionLeave: false },
        push: false,
        styles: {
          wrapper: {
            position: "relative",
            inset: "auto",
            width: "100%",
            boxShadow: "none",
            zIndex: "auto",
          },
        },
      })}
      // The document listener above already covers Escape (including the case where
      // focus sits outside every drawer). Ant Design's own Escape handling would close
      // a focused drawer a second time for the same keystroke, so it stays off.
      keyboard={false}
      mask={modal && !inPlace ? undefined : false}
      focusable={
        modal && !inPlace
          ? onRestoreFocus
            ? { trap: true, focusTriggerAfterClose: false }
            : { trap: true }
          : { trap: false, focusTriggerAfterClose: false }
      }
      title={
        <span role="heading" aria-level={2}>
          <DrawerRootMarker ref={rootRef} />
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
