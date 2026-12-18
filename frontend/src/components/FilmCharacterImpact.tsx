import type { components } from "../shared/api/generated";

type CharacterImpact = components["schemas"]["FilmCharacterVersionImpact"];

export function FilmCharacterImpact({
  impacts,
  adoption = false,
}: {
  impacts: readonly CharacterImpact[];
  adoption?: boolean;
}) {
  if (!impacts.length) return null;
  return (
    <section aria-label="角色版本影响">
      <h4>角色版本影响</h4>
      {impacts.map((impact) => (
        <div
          key={[
            impact.asset_id,
            impact.previous_version_id,
            impact.next_version_id,
            impact.clothing_change?.previous_member_id,
            impact.clothing_change?.next_member_id,
          ].join(":")}
        >
          {impact.clothing_change ? (
            <p>
              {impact.display_name}的服装参考图：
              {impact.clothing_change.previous_member_label || "原图待核对"}
              {" → "}
              {impact.clothing_change.next_member_label || "本次指定的图片"}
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
                  {impact.clothing_change
                    ? "本次只在以下各集更换服装参考图："
                    : "本次只在以下各集更换这个角色版本："}
                  {work.changed_episode_numbers.map((number) => `第 ${number} 集`).join("、")}。
                </p>
              )}
              {work.proven_uses.length ? (
                <ul
                  aria-label={
                    impact.clothing_change ? "已证明使用原服装参考图" : "已证明使用旧版角色图"
                  }
                >
                  {work.proven_uses.map((use) => (
                    <li key={use.episode_number}>
                      第 {use.episode_number} 集已使用
                      {impact.clothing_change ? "原服装参考图" : "旧版角色图"}（片段{" "}
                      {use.clip_ordinals.join("、")}）。
                    </li>
                  ))}
                </ul>
              ) : (
                <p>
                  还没有足够的记录证明哪些片段使用了
                  {impact.clothing_change ? "原服装参考图" : "旧版角色图"}。
                </p>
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
      ))}
      <p>待核对不等于未受影响。服装没有独立的版本关联；参考图的使用不代表成片造型一致。</p>
      {adoption ? (
        <p>采用只更新素材版本，不会重做影片或调用模型；重新制作仍须确认方案并通过模型资格检查。</p>
      ) : (
        <p>不会自动替换其他集或增加制作操作。</p>
      )}
    </section>
  );
}
