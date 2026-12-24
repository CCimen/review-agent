import type { components } from "./api.generated";

export type Settings = components["schemas"]["DeploymentSettings"];
export type Page = components["schemas"]["DeploymentSettingsPage"];
export type Revision = components["schemas"]["SettingsRevision"];
export const numericFields = [
  [
    "active_job_limit",
    "Maximum active reviews",
    "Maximum queued and running reviews.",
  ],
  [
    "capacity_retry_seconds",
    "Queue recheck delay (seconds)",
    "Delay before checking a full queue again.",
  ],
  [
    "worker_concurrency",
    "Reviews per worker",
    "Simultaneous reviews per worker process.",
  ],
  [
    "job_max_attempts",
    "Maximum review attempts",
    "Attempt budget for newly admitted reviews.",
  ],
  [
    "job_lease_seconds",
    "Worker claim duration (seconds)",
    "Ownership duration renewed by the worker.",
  ],
  [
    "job_heartbeat_seconds",
    "Heartbeat interval (seconds)",
    "Must be less than half the lease duration.",
  ],
  [
    "hermes_timeout_seconds",
    "Review timeout (seconds)",
    "Maximum duration of one Hermes request.",
  ],
  [
    "publish_max_bytes",
    "Publication size limit (bytes)",
    "Between 1,000 and 65,000 bytes.",
  ],
  [
    "publication_max_attempts",
    "Maximum publication attempts",
    "Delivery attempt budget for new publications.",
  ],
] as const;

export const advancedGroups = [
  {
    title: "Queue scheduling and recovery",
    fields: [
      [
        "job_priority",
        "Default review priority",
        "Higher priorities run first. Applies to new reviews.",
      ],
      [
        "job_priority_aging_seconds",
        "Priority aging interval (seconds)",
        "Helps older queued reviews progress alongside newer work.",
      ],
      [
        "job_retry_seconds",
        "Review retry delay (seconds)",
        "Wait after a retryable review failure.",
      ],
      [
        "job_poll_seconds",
        "Review queue poll interval (seconds)",
        "How often idle workers look for reviews.",
      ],
      [
        "job_recovery_seconds",
        "Recovery interval (seconds)",
        "How often workers check expired claims.",
      ],
      [
        "job_recovery_batch_size",
        "Recovery batch size",
        "Maximum expired claims handled in one recovery pass.",
      ],
      [
        "admission_max_age_seconds",
        "Maximum admission age (seconds)",
        "How long an incoming review request may wait for admission.",
      ],
    ],
  },
  {
    title: "Publication delivery",
    fields: [
      [
        "publication_lease_seconds",
        "Publication claim duration (seconds)",
        "Ownership duration renewed by the publisher.",
      ],
      [
        "publication_heartbeat_seconds",
        "Publication heartbeat interval (seconds)",
        "Must be less than half the publication claim duration.",
      ],
      [
        "publication_retry_seconds",
        "Publication retry delay (seconds)",
        "Wait before retrying a failed delivery.",
      ],
      [
        "publication_poll_seconds",
        "Publication queue poll interval (seconds)",
        "How often the publisher looks for work.",
      ],
    ],
  },
  {
    title: "Incoming requests and GitHub capacity",
    fields: [
      [
        "github_app_max_body_bytes",
        "Maximum webhook size (bytes)",
        "Reject larger incoming payloads. Maximum 2,097,152 bytes.",
      ],
      [
        "admission_max_concurrent_requests",
        "Concurrent webhook requests",
        "Maximum incoming requests handled at once.",
      ],
      [
        "admission_request_timeout_seconds",
        "Webhook request timeout (seconds)",
        "Maximum time allowed for an incoming request.",
      ],
      [
        "github_gateway_max_concurrent_requests",
        "Concurrent GitHub gateway requests",
        "Maximum requests handled by each gateway process.",
      ],
    ],
  },
] as const;
export type NumericField =
  | (typeof numericFields)[number]
  | (typeof advancedGroups)[number]["fields"][number];
export type SettingsDraft = Omit<Settings, NumericField[0]> &
  Record<NumericField[0], number | null>;

export const fieldLabels = new Map<keyof Settings, string>([
  ["model_provider", "Provider"],
  ["model", "Model"],
  ["reasoning_effort", "Reasoning effort"],
  ["repository_concurrency", "Concurrent pull requests per repository"],
  ["documentation_review_enabled", "Documentation reviews"],
  ["feedback_enabled", "Feedback instructions"],
  ["code_graph_enabled", "Repository code relationships"],
  ["code_graph_embeddings", "Code graph embeddings"],
]);
for (const { fields } of [{ fields: numericFields }, ...advancedGroups]) {
  for (const [key, label] of fields) fieldLabels.set(key, label);
}

export function changes(saved: Settings, next: SettingsDraft, draft?: SettingsDraft) {
  return (Object.keys(saved) as (keyof Settings)[]).filter(
    key => saved[key] !== next[key] || (draft && draft[key] !== next[key]),
  );
}

export const disableDocumentation =
  "Saving with this option off immediately cancels queued and running documentation reviews across all teams. Team modes and repository rules are preserved.";
