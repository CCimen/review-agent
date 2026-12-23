import { NumberInput } from "@astryxdesign/core/NumberInput";
import type { ComponentProps, InputHTMLAttributes } from "react";

export const maxJobs = 2_147_483_647;

export function IntegerInput({
  value,
  onChange,
  min = 1,
  max,
  ...props
}: Pick<
  ComponentProps<typeof NumberInput>,
  "label" | "description" | "size" | "isDisabled" | "isReadOnly" | "onFocus" | "onBlur"
> & {
  min?: number;
  max?: number;
  value: number | null;
  onChange: (limit: number | null) => void;
}) {
  return (
    <NumberInput
      {...props}
      isIntegerOnly
      isRequired
      isWheelEnabled={false}
      min={min}
      max={max}
      value={value}
      onChange={(limit) => {
        // Keep keyboard steps, but never submit a value clamped on blur or Enter.
        if (value !== null) onChange(limit);
      }}
      status={
        value === null
          ? {
              type: "error",
              message: max === undefined
                ? `Enter a whole number of at least ${min}.`
                : `Enter a whole number from ${min} to ${max}.`,
            }
          : undefined
      }
      statusVariant="detached"
      {...({
        required: true,
        // NumberInput otherwise commits on blur. Protect a typed draft during refresh.
        onInput: (event) => {
          const text = event.currentTarget.value;
          const limit = Number(text);
          onChange(
            /^\d+$/.test(text) && Number.isSafeInteger(limit) &&
              limit >= min && (max === undefined || limit <= max)
              ? limit
              : null,
          );
        },
      } satisfies InputHTMLAttributes<HTMLInputElement>)}
    />
  );
}
