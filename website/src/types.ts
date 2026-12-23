export type Page = {
  url: string;
  title: string;
  description: string;
  source?: string;
  label?: string;
  headings?: { id: string; title: string; level: number }[];
  html?: string;
};

export const base = "/review-agent";
