import { Button } from "@astryxdesign/core/Button";
import { Dialog } from "@astryxdesign/core/Dialog";
import { Grid } from "@astryxdesign/core/Grid";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { VStack } from "@astryxdesign/core/Layout";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useContext, useLayoutEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useBeforeUnload, useBlocker, useParams } from "react-router-dom";
import { SignOutGuard } from "./shared/signOutGuard";
import { teamIdFromPath, teamTab, useScope } from "./scope";

// Two forms on the team page can be dirty together. Only the page may
// register the router blocker and sign-out guard. Keep field values local.
export type DraftStatus = "editing" | "saving" | null;
export function useDraftStatus(
  report: ((status: DraftStatus) => void) | undefined,
  status: DraftStatus,
) {
  useLayoutEffect(() => {
    report?.(status);
    return () => report?.(null);
  }, [report, status]);
}

export function UnsavedChanges({
  title,
  pending,
}: {
  title: string;
  pending: boolean;
}) {
  const size = useMediaQuery("(pointer: coarse)") ? "lg" : "md";
  const signOutGuard = useContext(SignOutGuard);
  const [signOut, setSignOut] = useState<(() => void) | null>(null);
  useLayoutEffect(() => {
    if (!signOutGuard) return;
    signOutGuard.current = (logout) => setSignOut(() => logout);
    return () => {
      signOutGuard.current = null;
    };
  }, [signOutGuard]);
  const { teamId } = useParams();
  const { role } = useScope().current;
  const blocker = useBlocker(({ currentLocation, nextLocation }) => {
    if (currentLocation.pathname !== nextLocation.pathname) return true;
    const current = new URLSearchParams(currentLocation.search);
    const next = new URLSearchParams(nextLocation.search);
    // The router also renders team tabs on /teams/1/, where scope uses team_id.
    if (teamId && teamTab(current, role) !== teamTab(next, role)) return true;
    return (
      !teamIdFromPath(currentLocation.pathname) &&
      current.get("team_id") !== next.get("team_id")
    );
  });
  useBeforeUnload((event) => {
    event.preventDefault();
    event.returnValue = true;
  });
  const leave = signOut ?? blocker.proceed;
  if (typeof document === "undefined") return null;
  function stay() {
    setSignOut(null);
    blocker.reset?.();
  }
  // A collapsed editor still owns its draft. Keep the dialog inside the
  // console theme but outside the hidden panel, including while it closes.
  return createPortal(
    <Dialog
      isOpen={Boolean(leave)}
      width={440}
      padding={5}
      aria-labelledby="discard-changes-title"
      onOpenChange={(open) => {
        if (!open) stay();
      }}
    >
      <VStack gap={4}>
        <Heading level={2} id="discard-changes-title">
          {pending ? "Leave while saving?" : title}
        </Heading>
        <Text>
          {pending
            ? "The save may still finish. Any unsaved changes will be lost if you leave."
            : "Leaving this page will discard your unsaved changes."}
        </Text>
        <Grid columns={{ minWidth: 156, max: 2, repeat: "fit" }} gap={3}>
          <Button
            type="button"
            size={size}
            width="100%"
            label={pending ? "Stay on page" : "Keep editing"}
            onClick={stay}
          />
          <Button
            type="button"
            size={size}
            width="100%"
            label={
              signOut ? "Sign out" : pending ? "Leave page" : "Discard and leave"
            }
            variant="destructive"
            onClick={() => {
              setSignOut(null);
              leave?.();
            }}
          />
        </Grid>
      </VStack>
    </Dialog>,
    document.body.querySelector("[data-astryx-theme]") ?? document.body,
  );
}
