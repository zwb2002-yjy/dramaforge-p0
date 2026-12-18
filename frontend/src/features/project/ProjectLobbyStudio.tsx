import { Clapperboard, Film, Layers3 } from "lucide-react";
import type { ReactNode } from "react";
import { Button } from "../../components/ui";
import type { ProjectWorkType } from "./projectIntent";

const templates = [
  { type: "animation_promo", label: "新建宣传片", icon: Film },
  { type: "single_comic", label: "新建单集漫剧", icon: Clapperboard },
  { type: "serial_comic", label: "新建连续漫剧", icon: Layers3 },
] as const;

export function ProjectLobbyStudio({
  heading,
  children,
  canCreate,
  onCreate,
}: {
  heading: ReactNode;
  children: ReactNode;
  canCreate: boolean;
  onCreate: (type: ProjectWorkType) => void;
}) {
  return (
    <div className="df-lobby-studio">
      <header className="lobby-heading">{heading}</header>
      <section className="lobby-templates" aria-label="快速新建作品">
        {templates.map(({ type, label, icon: Icon }) => (
          <Button
            key={type}
            className="lobby-template"
            onClick={() => onCreate(type)}
            disabled={!canCreate}
          >
            <Icon size={21} aria-hidden="true" />
            {label}
          </Button>
        ))}
      </section>
      {children}
    </div>
  );
}
