import type { components } from "../shared/api/generated";

type VersionImpact =
  | components["schemas"]["FilmAssetVersionImpact"]
  | components["schemas"]["FilmCharacterVersionImpact"];

export function FilmVersionImpact({
  impacts,
  kind = "character",
  adoption = false,
}: {
  impacts: readonly VersionImpact[];
  kind?: "character" | "scene";
  adoption?: boolean;
}) {
  if (!impacts.length) return null;
  const subject = kind === "scene" ? "场景" : "角色";
  const heading = subject + "版本影响";
  return (
    <section aria-label={heading}>
      <h4>{heading}</h4>
      {impacts.map((impact) => {
        const clothing =
          kind === "character" && "clothing_change" in impact ? impact.clothing_change : null;
        const previousImage = clothing ? "原服装参考图" : `旧版${subject}图`;
        return (
          <div
            key={[
              impact.asset_id,
              impact.previous_version_id,
              impact.next_version_id,
              clothing?.previous_member_id,
              clothing?.next_member_id,
            ].join(":")}
          >
            {clothing ? (
              <p>
                {impact.display_name}的服装参考图：
                {clothing.previous_member_label || "原图待核对"}
                {" → "}
                {clothing.next_member_label || "本次指定的图片"}
              </p>
            ) : (
              <p>
                {impact.display_name}：
                {impact.previous_version_number == null
                  ? "原版待核对"
                  : `版本 ${impact.previous_version_number}`}{" "}
                →{" "}
                {impact.next_version_number == null
                  ? "本次指定版本"
                  : `版本 ${impact.next_version_number}`}
              </p>
            )}
            {impact.works.length === 0 && <p>还没有可核对的分集记录。</p>}
            {impact.works.map((work, index) => (
              <div key={`${work.title}:${index}`}>
                <p>{work.title}</p>
                {work.changed_episode_numbers.length > 0 && (
                  <p>
                    {clothing
                      ? "本次只在以下各集更换服装参考图："
                      : `本次只在以下各集更换这个${subject}版本：`}
                    {work.changed_episode_numbers.map((number) => `第 ${number} 集`).join("、")}。
                  </p>
                )}
                {work.proven_uses.length ? (
                  <ul aria-label={"已证明使用" + previousImage}>
                    {work.proven_uses.map((use) => (
                      <li key={use.episode_number}>
                        第 {use.episode_number} 集已使用{previousImage}（片段{" "}
                        {use.clip_ordinals.join("、")}）。
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p>还没有足够的记录证明哪些片段使用了{previousImage}。</p>
                )}
                {work.review_episode_numbers.length > 0 && (
                  <p>
                    仍需核对：
                    {work.review_episode_numbers.map((number) => `第 ${number} 集`).join("、")}。
                  </p>
                )}
              </div>
            ))}
          </div>
        );
      })}
      <p>
        {kind === "scene"
          ? "待核对不等于未受影响。用过同一场景图，不代表成片里的场景画面一致。"
          : "待核对不等于未受影响。服装没有独立的版本关联；参考图的使用不代表成片造型一致。"}
      </p>
      {adoption ? (
        <p>采用只更新素材版本，不会重做影片或调用模型；重新制作仍须确认方案并通过模型资格检查。</p>
      ) : (
        <p>不会自动替换其他集或增加制作操作。</p>
      )}
    </section>
  );
}
