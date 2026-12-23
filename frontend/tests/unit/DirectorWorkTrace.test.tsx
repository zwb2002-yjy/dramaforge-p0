import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { DirectorWorkTrace } from "../../src/features/director/DirectorWorkTrace";

const advisory = {
  code: "long_turn_usage" as const,
  message: "本轮已累计 110000 token、1 次模型调用，超过软提醒阈值；本轮会继续，不会中断。",
  prompt_tokens: 60000,
  completion_tokens: 50000,
  total_tokens: 110000,
  model_calls: 1,
  token_limit: 100000,
  model_call_limit: 20,
};

describe("DirectorWorkTrace usage advisory", () => {
  it("shows the soft usage reminder while a turn keeps running", () => {
    render(
      <DirectorWorkTrace
        rows={[]}
        toolSteps={1}
        modelSteps={2}
        startedAt={Date.now()}
        running
        answerLength={0}
        usageAdvisory={advisory}
      />,
    );
    expect(screen.getByText(advisory.message)).toBeInTheDocument();
  });
});
