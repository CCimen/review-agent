import { Selector } from "@astryxdesign/core/Selector";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import type { components } from "./api.generated";

type Purpose = components["schemas"]["ReviewPurpose"];

export function reviewPurposeLabel(purpose: Purpose) {
  return purpose === "documentation" ? "Documentation review" : "Code review";
}

export function selectedReviewPurpose(value: string | null): Purpose | "" {
  return value === "code" || value === "documentation" ? value : "";
}

export function ReviewPurposeFilter({
  value,
  onChange,
  allowAll = true,
}: {
  value: Purpose | "";
  onChange: (value: string) => void;
  allowAll?: boolean;
}) {
  const small = useMediaQuery("(max-width: 374px)");
  return (
    <Selector
      presentation="adaptive"
      label="Review purpose"
      value={value}
      onChange={onChange}
      options={[
        ...(allowAll
          ? [{ value: "", label: small ? "All" : "All purposes" }]
          : []),
        { value: "code", label: "Code" },
        { value: "documentation", label: small ? "Docs" : "Documentation" },
      ]}
    />
  );
}
