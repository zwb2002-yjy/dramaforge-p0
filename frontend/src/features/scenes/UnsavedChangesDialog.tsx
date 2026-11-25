import { Button, Dialog } from "../../components/ui";
import { useLayoutEffect, useRef } from "react";

type UnsavedChangesDialogProps = {
  title: string;
  detail: string;
  discardLabel: string;
  onReturnToSave: () => void;
  onDiscard: () => void;
};

/** Explicit save-or-discard boundary for a browser-only Shot design draft. */
export function UnsavedChangesDialog({
  title,
  detail,
  discardLabel,
  onReturnToSave,
  onDiscard,
}: UnsavedChangesDialogProps) {
  const decision = useRef<"return" | "discard" | null>(null);
  useLayoutEffect(() => {
    const trigger = document.activeElement;
    return () => {
      if (decision.current !== "return") return;
      queueMicrotask(() => {
        if (trigger instanceof HTMLElement && trigger.isConnected) {
          trigger.focus({ preventScroll: true });
        }
      });
    };
  }, []);
  // Resolve the navigation choice even if dialog motion never finishes.
  const resolve = (choice: "return" | "discard") => {
    if (decision.current !== null) return;
    decision.current = choice;
    if (choice === "return") onReturnToSave();
    else onDiscard();
  };
  const returnToSave = () => resolve("return");
  return (
    <Dialog
      open
      title={title}
      kicker="未保存的镜头设计"
      testId="unsaved-changes-guard"
      onClose={returnToSave}
      actions={
        <>
          <Button type="button" onClick={returnToSave}>
            返回保存
          </Button>
          <Button type="button" onClick={() => resolve("discard")}>
            {discardLabel}
          </Button>
        </>
      }
    >
      <p>{detail}</p>
    </Dialog>
  );
}
