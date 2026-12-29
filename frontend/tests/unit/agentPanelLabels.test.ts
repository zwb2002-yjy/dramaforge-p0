import { describe, expect, it } from "vitest";

import { agentTurnFailureMessage } from "../../src/features/director/agentPanelLabels";

describe("agent turn failure labels", () => {
  it("explains a strict-window option rejection instead of the generic fallback", () => {
    const message = agentTurnFailureMessage("DIRECTOR_TOKEN_OPTION_UNSUPPORTED");
    expect(message).toContain("生成选项");
    expect(message).not.toContain("请检查文本模型连接");
  });

  it("distinguishes a normal but blank reply from a provider refusal", () => {
    const message = agentTurnFailureMessage("model_output_empty");
    expect(message).toContain("没有返回可读答复");
    expect(message).not.toContain("拒绝");
  });

  it("keeps the generic fallback for a reason without a label", () => {
    const message = agentTurnFailureMessage("SOMETHING_NEW");
    expect(message).toContain("导演未能完成这条要求");
    expect(message).not.toContain("SOMETHING_NEW");
  });
});
