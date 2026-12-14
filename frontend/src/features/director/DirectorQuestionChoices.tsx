import { Button } from "../../components/ui";

/** The choices of the Director's latest question; tapping one sends it as the next message. */
export function DirectorQuestionChoices({
  options,
  disabled,
  onPick,
}: {
  options: string[];
  disabled: boolean;
  onPick: (option: string) => void;
}) {
  return (
    <div className="studio-chat-choices" role="group" aria-label="选择一个回答">
      {options.map((option) => (
        <Button
          key={option}
          tone="ghost"
          size="small"
          disabled={disabled}
          onClick={() => onPick(option)}
        >
          {option}
        </Button>
      ))}
    </div>
  );
}
