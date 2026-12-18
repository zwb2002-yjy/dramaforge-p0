import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Drawer } from "../../src/components/ui/Drawer";

describe("Drawer", () => {
  it("closes on Escape like the project tool drawer the institution flow relies on", () => {
    const onClose = vi.fn();
    render(
      <Drawer open title="素材" onClose={onClose}>
        <p>内容</p>
      </Drawer>,
    );

    expect(screen.getByText("内容")).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape", keyCode: 27 });

    expect(onClose).toHaveBeenCalled();
  });

  it("contains only the opt-in drawer and Escape dismisses the higher settings surface first", () => {
    const closeTool = vi.fn();
    const closeSettings = vi.fn();
    const view = (showSettings: boolean) => (
      <>
        <div data-testid="central-workspace">
          <Drawer open inPlace title="审片" onClose={closeTool}>
            <p>中栏内容</p>
          </Drawer>
        </div>
        <textarea aria-label="给导演的想法" />
        <Drawer open={showSettings} title="全局设置" onClose={closeSettings} />
      </>
    );
    const { rerender } = render(view(true));
    const central = screen.getByTestId("central-workspace");
    const tool = within(central).getByRole("dialog");
    // The installed antd intentionally reuses a mock title ID under NODE_ENV=test.
    const settings =
      screen.getAllByRole("dialog").find((dialog) => !central.contains(dialog)) ?? null;
    expect(central).toContainElement(tool);
    expect(tool).toHaveAttribute("aria-modal", "false");
    expect(central).not.toContainElement(settings);
    expect(settings).toHaveAttribute("aria-modal", "true");

    fireEvent.keyDown(document, { key: "Escape" });
    expect(closeSettings).toHaveBeenCalledTimes(1);
    expect(closeTool).not.toHaveBeenCalled();
    rerender(view(false));
    fireEvent.keyDown(screen.getByRole("textbox", { name: "给导演的想法" }), { key: "Escape" });
    expect(closeTool).toHaveBeenCalledTimes(1);
  });
});
