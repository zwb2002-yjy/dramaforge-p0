import { Disclosure } from "../../components/ui";
import type { components } from "../../shared/api/generated";

type Update = components["schemas"]["FilmStoryUpdatePreview"];

function fields(text: Update["after"]): Array<[string, string | null]> {
  if (text.kind === "episode")
    return [
      ["标题", text.title],
      ["分集内容", text.synopsis],
    ];
  if (text.kind === "scene") return [["场景内容", text.synopsis]];
  return [
    ["画面描述", text.visual_description],
    ["对白", text.dialogue],
    ["图片创作要求", text.image_prompt],
    ["视频创作要求", text.video_prompt],
  ];
}

function target(update: Update) {
  if (update.before.kind === "episode") return "分集内容";
  const scene = update.scene_number == null ? "场景" : `第 ${update.scene_number} 场`;
  if (update.before.kind === "scene") return scene;
  return `${scene} · ${update.shot_number == null ? "镜头" : `第 ${update.shot_number} 镜`}`;
}

function visible(value: string | null | undefined) {
  return value == null ? "未设置" : value || "空白";
}

export function FilmStoryUpdates({ updates }: { updates: Update[] }) {
  if (!updates.length) return null;
  return (
    <section aria-label="确认后的内容修改">
      <h4>确认后的内容修改</h4>
      {updates.map((update, index) => {
        const before = new Map(fields(update.before_text));
        const changes = fields(update.after).filter(([name, value]) => before.get(name) !== value);
        return (
          <Disclosure key={index} title={target(update)} compact>
            <dl>
              {changes.map(([name, value]) => (
                <div key={name}>
                  <dt>{name}</dt>
                  <dd>
                    <span>修改前</span>
                    <p className="pre-wrap">{visible(before.get(name))}</p>
                  </dd>
                  <dd>
                    <span>修改后</span>
                    <p className="pre-wrap">{visible(value)}</p>
                  </dd>
                </div>
              ))}
            </dl>
          </Disclosure>
        );
      })}
    </section>
  );
}
