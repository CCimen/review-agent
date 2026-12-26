import { Banner } from "@astryxdesign/core/Banner";
import { Code } from "@astryxdesign/core/CodeBlock";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { VStack } from "@astryxdesign/core/Layout";
import { MetadataList, MetadataListItem } from "@astryxdesign/core/MetadataList";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import type { components } from "../api.generated";
import { ExternalLink } from "../ui";

export function DocumentationReviewEvidence({
  result,
  repository,
}: {
  result: components["schemas"]["DocumentationReviewSummary"];
  repository: string;
}) {
  const isNarrow = useMediaQuery("(max-width: 768px)");
  const labels: Record<components["schemas"]["DocumentationOutcome"], string> =
    {
      not_needed: "No relevant documentation changes",
      no_mismatch_found: "No mismatch found in the selected scope",
      findings: "Documentation changes suggested",
      incomplete: "Documentation review incomplete",
      not_configured: "No merged documentation rules",
      invalid_configuration: "Documentation rules need correction",
      unavailable: "Documentation evidence unavailable",
    };
  const source = (revision: string, path: string) =>
    `https://github.com/${repository}/blob/${revision}/${path.split("/").map(encodeURIComponent).join("/")}`;
  const incomplete =
    result.outcome !== null &&
    ["incomplete", "invalid_configuration", "unavailable"].includes(
      result.outcome,
    );
  return (
    <VStack gap={4}>
      {incomplete ? (
        <Banner
          status="warning"
          title={labels[result.outcome!]}
          description="The selected documentation could not be fully assessed. Review the recorded gaps before relying on this result."
        />
      ) : (
        <Heading level={3}>
          {result.outcome
            ? labels[result.outcome]
            : "Documentation assessment in progress"}
        </Heading>
      )}
      <Text as="p" color="secondary">
        {result.outcome === "not_needed"
          ? "No documentation assessment was needed for the matched changes."
          : result.coverage_complete
            ? "Selected documentation coverage is complete."
            : "Selected documentation coverage is not complete."}{" "}
        This result applies to the recorded change and scope.{" "}
        {result.outcome === null
          ? "The assessment is not final."
          : result.semantic_inference_used
            ? "Model-assisted assessment was used."
            : "No model-assisted assessment was used."}
      </Text>
      {result.incomplete_reasons.length > 0 && (
        <VStack as="ul" gap={2}>
          {result.incomplete_reasons.map((reason) => (
            <li key={reason}>{reason.replaceAll("_", " ")}</li>
          ))}
        </VStack>
      )}
      <Collapsible
        defaultIsOpen={false}
        trigger="Documentation scope and evidence"
      >
        <VStack gap={4}>
          <MetadataList
            columns={isNarrow ? "single" : "multi"}
            label={{ position: isNarrow ? "start" : "top" }}
          >
            <MetadataListItem label="Policy at target base">
              <ExternalLink
                href={source(
                  result.base_sha,
                  ".review-agent/documentation.toml",
                )}
              >
                <Code>{result.base_sha.slice(0, 12)}</Code>
              </ExternalLink>
            </MetadataListItem>
            <MetadataListItem label="Comparison commit">
              {result.comparison_sha ? (
                <ExternalLink
                  href={`https://github.com/${repository}/commit/${result.comparison_sha}`}
                >
                  <Code>{result.comparison_sha.slice(0, 12)}</Code>
                </ExternalLink>
              ) : (
                "Unavailable"
              )}
            </MetadataListItem>
            <MetadataListItem label="Reviewed head">
              <ExternalLink
                href={`https://github.com/${repository}/commit/${result.head_sha}`}
              >
                <Code>{result.head_sha.slice(0, 12)}</Code>
              </ExternalLink>
            </MetadataListItem>
          </MetadataList>
          {result.scope ? (
            <>
              <Heading level={4}>
                Selected documents · {result.scope.documents.length}
              </Heading>
              {result.scope.documents.length ? (
                <VStack as="ul" gap={2}>
                  {result.scope.documents.map((path) => (
                    <li key={path}>
                      <ExternalLink href={source(result.head_sha, path)}>
                        {path}
                      </ExternalLink>
                    </li>
                  ))}
                </VStack>
              ) : (
                <Text color="secondary">No documents selected.</Text>
              )}
              {result.scope.areas.map((area) => (
                <VStack key={area.id} gap={1}>
                  <Text weight="semibold">{area.id}</Text>
                  <Text as="p">{area.intent}</Text>
                  <Text type="supporting">
                    Matched changes: {area.matched_paths.join(", ")}
                  </Text>
                </VStack>
              ))}
              {result.scope.exclusions.length > 0 && (
                <>
                  <Heading level={4}>Excluded paths</Heading>
                  <VStack as="ul" gap={2}>
                    {result.scope.exclusions.map((item, index) => (
                      <li key={`${item.path}:${index}`}>
                        {item.path} · {item.reason}
                      </li>
                    ))}
                  </VStack>
                </>
              )}
              {result.scope.unmapped_paths.length > 0 && (
                <>
                  <Heading level={4}>Unmapped changes</Heading>
                  <Text>{result.scope.unmapped_paths.join(", ")}</Text>
                </>
              )}
            </>
          ) : (
            <Text color="secondary">
              A documentation scope was not established.
            </Text>
          )}
          <Heading level={4}>
            Recorded source reads · {result.evidence.length}
          </Heading>
          <Text as="p" color="secondary">
            These are the exact revisions and line ranges returned during this
            request, including unavailable evidence. Policy and ADR reads may
            differ from the repository's current default branch.
          </Text>
          <VStack as="ul" gap={2}>
            {result.evidence.map((entry, index) => (
              <li key={index}>
                <ExternalLink
                  href={`${source(entry.revision, entry.path)}${entry.start_line === null ? "" : `#L${entry.start_line}${entry.end_line === entry.start_line ? "" : `-L${entry.end_line}`}`}`}
                >
                  {entry.path}
                </ExternalLink>{" "}
                · {entry.role} · {entry.revision.slice(0, 12)}
                {entry.unavailable_reason
                  ? ` · ${entry.unavailable_reason.replaceAll("_", " ")}`
                  : entry.total_lines === 0
                    ? " · Empty file"
                    : ` · Lines ${entry.start_line}–${entry.end_line} of ${entry.total_lines}`}
              </li>
            ))}
          </VStack>
        </VStack>
      </Collapsible>
    </VStack>
  );
}
