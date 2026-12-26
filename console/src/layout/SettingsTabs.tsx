import { Tab, TabList } from "@astryxdesign/core/TabList";
import { useLocation } from "react-router-dom";
import { ScopedAnchor, useScope } from "../scope";

export function SettingsTabs() {
  const { current } = useScope();
  const { pathname } = useLocation();
  return (
    <TabList
      aria-label="Settings views"
      value={pathname}
      onChange={() => {}}
      hasDivider
    >
      {current.role === "owner" ? (
        <Tab
          value="/settings"
          href="/settings"
          as={ScopedAnchor}
          label="General"
        />
      ) : null}
      <Tab
        value="/users"
        href="/users"
        as={ScopedAnchor}
        label="Users & roles"
      />
      <Tab
        value="/integrations"
        href="/integrations"
        as={ScopedAnchor}
        label="Integrations"
      />
    </TabList>
  );
}
