import { fireEvent, render, screen } from "@testing-library/react";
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
});
