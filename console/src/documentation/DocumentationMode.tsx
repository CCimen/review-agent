import { Banner } from "@astryxdesign/core/Banner";
import { VStack } from "@astryxdesign/core/Layout";
import { Text } from "@astryxdesign/core/Text";
import type { components } from "../api.generated";
import { ScopedLink as Link, useScope } from "../scope";

export type Mode = components["schemas"]["DocumentationMode"];

type ResolvedMode = components["schemas"]["ResolvedDocumentationMode"];

export const modeOptions = [
  { value: "off", label: "Off" },
  { value: "manual", label: "Manual" },
  { value: "automatic", label: "Automatic" },
];

export function documentationModeLabel(mode: Mode) {
  return modeOptions.find((option) => option.value === mode)?.label ?? mode;
}

function modeSource(mode: ResolvedMode) {
  return mode.source === "repository"
    ? "Repository override"
    : mode.source === "team"
      ? "Team default"
      : "Unassigned default";
}

export function EffectiveMode({ mode }: { mode: ResolvedMode }) {
  return (
    <VStack gap={1}>
      <Text>{documentationModeLabel(mode.effective_mode)}</Text>
      <Text type="supporting" color="secondary">
        {modeSource(mode)}
        {!mode.deployment_enabled
          ? ` · ${documentationModeLabel(mode.configured_mode)} when enabled`
          : ""}
      </Text>
    </VStack>
  );
}

export function ModeHelp() {
  return (
    <Text as="p" color="secondary">
      Manual runs when a developer posts /review docs. Automatic also checks
      eligible pull request changes. Off prevents documentation reviews.
      Repository rules determine which documents and changes are relevant.
    </Text>
  );
}

export function DeploymentPaused({ enabled }: { enabled: boolean }) {
  const scope = useScope();
  return !enabled ? (
    <Banner
      status="info"
      title="Documentation reviews are disabled for this deployment"
      description="Your mode is saved, but reviews remain off until an owner enables documentation reviews in Settings."
      /* An owner can act on this here rather than hunting for the switch. */
      endContent={
        scope.current.role === "owner" ? (
          <Link to="/settings">Open Settings</Link>
        ) : undefined
      }
    />
  ) : null;
}
