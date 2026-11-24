import { Field, Select } from "../../components/ui";
import {
  productionGoalKey,
  productionGoalUnavailable,
  type ProductionGoal,
  type ProductionPlanRef,
} from "./api";

export function ProductionGoalSelect({
  goals,
  value,
  onChange,
  standaloneLabel,
}: {
  goals: ProductionGoal[];
  value?: ProductionPlanRef;
  onChange: (plan?: ProductionPlanRef) => void;
  standaloneLabel: string;
}) {
  const unavailable = productionGoalUnavailable(value, goals);
  if (!goals.length && !unavailable) return null;
  return (
    <Field>
      <span>关联持续目标</span>
      <Select
        aria-label="关联持续目标"
        value={value ? productionGoalKey(value) : ""}
        options={[
          { value: "", label: standaloneLabel },
          ...goals.map(({ title, plan }) => ({ value: productionGoalKey(plan), label: title })),
        ]}
        onChange={(key) =>
          onChange(goals.find(({ plan }) => productionGoalKey(plan) === key)?.plan)
        }
      />
      {unavailable && <p role="alert">该目标的计划已变化，请重新选择。</p>}
    </Field>
  );
}
