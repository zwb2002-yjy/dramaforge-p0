import { Button, Dialog } from "../../components/ui";
import { useLayoutEffect, useRef, useState } from "react";

type UnsavedChangesDialogProps = {
  title: string;
  detail: string;
  discardLabel: string;
  onReturnToSave: () => void;
  onDiscard: () => void | Promise<void>;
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
  const [discarding, setDiscarding] = useState(false);
  const [error, setError] = useState<string | null>(null);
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
  const returnToSave = () => {
    if (decision.current !== null) return;
    decision.current = "return";
    onReturnToSave();
  };
  const discard = async () => {
    if (decision.current !== null) return;
    decision.current = "discard";
    setDiscarding(true);
    setError(null);
    try {
      await onDiscard();
    } catch (cause) {
      decision.current = null;
      setDiscarding(false);
      setError(cause instanceof Error ? cause.message : "放弃失败，草稿已保留。");
    }
  };
  return (
    <Dialog
      open
      title={title}
      kicker="未保存的镜头设计"
      testId="unsaved-changes-guard"
      onClose={returnToSave}
      actions={
        <>
          <Button type="button" onClick={returnToSave} disabled={discarding}>
            返回保存
          </Button>
          <Button type="button" onClick={() => void discard()} disabled={discarding}>
            {discardLabel}
          </Button>
        </>
      }
    >
      <p>{detail}</p>
      {error && <p role="alert">{error}</p>}
    </Dialog>
  );
}
