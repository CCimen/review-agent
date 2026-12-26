import { Tab, TabList } from "@astryxdesign/core/TabList";
import { useLocation } from "react-router-dom";
import type { Account } from "../api";
import { ScopedAnchor, isAdmin } from "../scope";

export function RepositoryTabs({ role }: { role: Account["role"] }) {
  const { pathname } = useLocation();
  return (
    <TabList aria-label="Repository views" value={pathname} onChange={() => {}} hasDivider>
      <Tab value="/repositories" href="/repositories" as={ScopedAnchor} label="Activity" />
      {isAdmin(role) && (
        <Tab value="/access" href="/access" as={ScopedAnchor} label="Access management" />
      )}
    </TabList>
  );
}
