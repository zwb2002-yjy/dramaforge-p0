import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { FilmVersionImpact } from "../../src/components/FilmVersionImpact";
import { AssetAdoptionPreview } from "../../src/features/assets/AssetAdoptionPreview";
import { emptyPublicDisplay } from "../../src/features/assets/adoptionDisplay";
import type { components } from "../../src/shared/api/generated";

const impact: components["schemas"]["FilmCharacterVersionImpact"] = {
  asset_id: "character-x",
  display_name: "小林",
  previous_version_id: "prior-x",
  previous_version_number: 1,
  next_version_id: "next-x",
  next_version_number: 2,
  works: [
    {
      title: "河岸",
      changed_episode_numbers: [1],
      proven_uses: [
        { episode_number: 1, clip_ordinals: [1, 3] },
        { episode_number: 2, clip_ordinals: [2] },
      ],
      review_episode_numbers: [3],
    },
  ],
};

it("distinguishes a cross-episode dependency from the edited episode and unreviewed ones", () => {
  render(<FilmVersionImpact impacts={[impact]} />);
  expect(screen.getByText(/小林：版本 1.*版本 2/)).toBeVisible();
  expect(screen.getByText("本次只在以下各集更换这个角色版本：第 1 集。")).toBeVisible();
  expect(screen.getByText(/第 2 集已使用旧版角色图/)).toBeVisible();
  expect(screen.getByText("仍需核对：第 3 集。")).toBeVisible();
  expect(screen.getByText(/服装没有独立的版本关联/)).toBeVisible();
  expect(screen.getByText("不会自动替换其他集或增加制作操作。")).toBeVisible();
});

it("does not equate an unproven version impact with no dependency when adopting", () => {
  render(
    <FilmVersionImpact
      adoption
      impacts={[
        {
          ...impact,
          works: [
            {
              ...impact.works[0],
              changed_episode_numbers: [],
              proven_uses: [],
              review_episode_numbers: [1, 2, 3],
            },
          ],
        },
      ]}
    />,
  );
  expect(screen.queryByRole("list", { name: "已证明使用旧版角色图" })).not.toBeInTheDocument();
  expect(screen.getByText("仍需核对：第 1 集、第 2 集、第 3 集。")).toBeVisible();
  expect(screen.getByText(/采用只更新素材版本，不会重做影片或调用模型/)).toBeVisible();
});

it("shows an outfit picture change without implying a new character edition or a final look", () => {
  render(
    <FilmVersionImpact
      impacts={[
        {
          ...impact,
          next_version_id: impact.previous_version_id ?? "prior-x",
          next_version_number: 1,
          clothing_change: {
            previous_member_id: "old-shirt",
            previous_member_label: "旅途外衣",
            next_member_id: "new-shirt",
            next_member_label: "仪式礼服",
          },
        },
      ]}
    />,
  );
  expect(screen.getByText("小林的服装参考图：旅途外衣 → 仪式礼服")).toBeVisible();
  expect(screen.getByText("本次只在以下各集更换服装参考图：第 1 集。")).toBeVisible();
  expect(screen.getByText(/第 2 集已使用原服装参考图/)).toBeVisible();
  expect(screen.getByText(/参考图的使用不代表成片造型一致/)).toBeVisible();
});

it("shows proven scene usage and review-only episodes without promising consistent footage", () => {
  const scene: components["schemas"]["FilmAssetVersionImpact"] = {
    ...impact,
    asset_id: "location-x",
    display_name: "河岸",
  };
  render(<FilmVersionImpact impacts={[scene]} kind="scene" />);
  expect(screen.getByRole("heading", { name: "场景版本影响" })).toBeVisible();
  expect(screen.getByText("本次只在以下各集更换这个场景版本：第 1 集。")).toBeVisible();
  expect(screen.getByText("第 2 集已使用旧版场景图（片段 2）。")).toBeVisible();
  expect(screen.getByText("仍需核对：第 3 集。")).toBeVisible();
  expect(screen.getByText(/用过同一场景图，不代表成片里的场景画面一致/)).toBeVisible();
  expect(screen.queryByText(/服装没有独立的版本关联/)).not.toBeInTheDocument();
});

it("shows the scene version findings in the ordinary private adoption preview", () => {
  render(
    <AssetAdoptionPreview
      eligibility={{
        status: "private",
        generated_member_count: 0,
        generated_members: [],
        eligibility_fingerprint: "same-adoption-fingerprint",
        scene_version_impact: {
          ...impact,
          asset_id: "location-x",
          display_name: "石桥",
          works: [{ ...impact.works[0], changed_episode_numbers: [] }],
        },
      }}
      loading={false}
      error={null}
      retry={() => {}}
      draft={emptyPublicDisplay}
      onChange={() => {}}
      locked={false}
    />,
  );
  expect(screen.getByText(/石桥：版本 1.*版本 2/)).toBeVisible();
  expect(screen.getByText("第 2 集已使用旧版场景图（片段 2）。")).toBeVisible();
  expect(screen.getByText(/采用只更新素材版本，不会重做影片或调用模型/)).toBeVisible();
  expect(screen.queryByRole("heading", { name: "角色版本影响" })).not.toBeInTheDocument();
  expect(screen.queryByText(/本次只在以下各集/)).not.toBeInTheDocument();
});
