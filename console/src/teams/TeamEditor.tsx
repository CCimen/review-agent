import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Grid } from "@astryxdesign/core/Grid";
import { HStack } from "@astryxdesign/core/Layout";
import { Text } from "@astryxdesign/core/Text";
import { TextInput } from "@astryxdesign/core/TextInput";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { useMutation } from "@tanstack/react-query";
import { type InputHTMLAttributes, type RefObject, useLayoutEffect, useState } from "react";
import { type Team, APIError, isTemporaryFailure, write } from "../api";
import type { components } from "../api.generated";
import { useScope } from "../scope";
import { Form } from "../ui";
import { type DraftStatus, useDraftStatus } from "../unsavedChanges";
import { useTeamRefresh } from "./useTeamRefresh";

// TeamUpdate strips Unicode White_Space, which differs from JS trim().
function teamValue(value: string) {
  return value.replace(/^\p{White_Space}+|\p{White_Space}+$/gu, "");
}

function teamChange(original: string, saved: string) {
  const label = (value: string) => value ? `“${value}”` : "Empty";
  return original !== saved ? `Original: ${label(original)} · Saved: ${label(saved)}` : undefined;
}

export function teamUpdateKey(accountId: string, teamId: string | null) {
  return ["save-team-details", accountId, teamId];
}

export function teamAccessDenied(error: unknown) {
  return error instanceof APIError && [401, 403, 404].includes(error.status);
}

export function TeamEditor({
  team,
  tab,
  done,
  nameInput,
  reportDraft,
}: {
  team?: Team;
  tab?: string;
  done: (status: "saved") => void;
  nameInput?: RefObject<HTMLInputElement | null>;
  reportDraft?: (status: DraftStatus) => void;
}) {
  const refresh = useTeamRefresh();
  const { current, teamQuery, applyTeamUpdate } = useScope();
  const size = useMediaQuery("(pointer: coarse)") ? "lg" : "md";
  const [edit, setEdit] = useState<{
    tab?: string;
    base?: Team;
    name: string;
    description: string;
  } | null>(null);
  const base = edit?.base ?? team;
  const { name, description } = edit ?? team ?? { name: "", description: "" };
  const nameChanged = !base || teamValue(name) !== teamValue(base.name);
  const descriptionChanged = !base || teamValue(description) !== teamValue(base.description);
  const dirty = nameChanged || descriptionChanged;
  const conflict = team && base && team.revision !== base.revision;
  const save = useMutation({
    mutationKey: team ? teamUpdateKey(current.id, String(team.id)) : undefined,
    networkMode: team ? "always" : "online",
    retry: false,
    mutationFn: ({ base, name, description }: NonNullable<typeof edit>) =>
      base
        ? write<Team>(`/api/teams/${base.id}`, "PATCH", {
            name,
            description,
            reason: "Team updated",
            expected_revision: base.revision,
          } satisfies components["schemas"]["TeamUpdate"], AbortSignal.timeout(30_000))
        : write<Team>("/api/teams", "POST", {
            name,
            description,
            reason: "Team created",
          } satisfies components["schemas"]["NewTeam"]),
    onSuccess: (saved) => {
      if (!team) return refresh();
      applyTeamUpdate(saved);
      void refresh();
    },
    onError: (error) => {
      if (team && teamAccessDenied(error)) void refresh();
    },
  });
  useLayoutEffect(() => {
    if (!edit || edit.tab === tab) return;
    setEdit(null);
    // Discard the draft's rejection, but keep pending or unconfirmed saves visible.
    if (save.error && !isTemporaryFailure(save.error)) save.reset();
  }, [edit, tab, save.error, save.reset]);
  useDraftStatus(reportDraft, save.isPending ? "saving" : dirty ? "editing" : null);
  const canSave = dirty && !conflict && !save.isPending;
  const rejection =
    save.variables !== edit && save.error instanceof APIError && [409, 422].includes(save.error.status)
      ? "The previous team details were rejected."
      : save.error?.message;
  function reconcile(next: typeof edit) {
    setEdit(next);
    save.reset();
    nameInput?.current?.focus();
  }
  return (
    <Form
      onBlur={(event) => {
        // Do not accept a new revision between keystrokes while a field
        // briefly matches its original value.
        if (!dirty && !event.currentTarget.contains(event.relatedTarget)) setEdit(null);
      }}
      onSubmit={(event) => {
        event.preventDefault();
        if (!canSave || !edit) return;
        save.mutate(edit, {
          onSuccess: () => done("saved"),
          onError: (error) => {
            if (!team) return;
            if (isTemporaryFailure(error) || (error instanceof APIError && error.status === 409)) {
              void teamQuery.refetch();
            }
          },
        });
      }}
    >
      <Grid gap={4} columns={{ minWidth: 240, max: 4, repeat: "fit" }}>
        <TextInput
          label="Team name"
          size={size}
          description={
            conflict ? teamChange(base.name, team.name) : undefined
          }
          ref={nameInput}
          hasAutoFocus={!team}
          isRequired={true}
          isReadOnly={save.isPending}
          value={name}
          onChange={(value) => setEdit({ tab, base, name: value, description })}
          {...({
            required: true,
            maxLength: 80,
          } satisfies InputHTMLAttributes<HTMLInputElement>)}
        />

        <TextInput
          label="Description"
          size={size}
          description={
            conflict ? teamChange(base.description, team.description) : undefined
          }
          isReadOnly={save.isPending}
          value={description}
          onChange={(value) => setEdit({ tab, base, name, description: value })}
          {...({
            maxLength: 500,
          } satisfies InputHTMLAttributes<HTMLInputElement>)}
        />
      </Grid>

      {conflict && !save.isPending ? (
        <>
          <Banner
            status="warning"
            title="This team was updated"
            description="Keep the fields you edited or use the saved details. Review your choice before saving."
          />
          <HStack gap={3} wrap="wrap">
            <Button
              type="button"
              label="Keep my team edits"
              size={size}
              variant="secondary"
              isDisabled={!dirty}
              onClick={() =>
                reconcile({
                  tab,
                  base: team,
                  name: nameChanged ? name : team.name,
                  description: descriptionChanged ? description : team.description,
                })
              }
            />
            <Button
              type="button"
              label="Use saved details"
              size={size}
              variant="secondary"
              onClick={() => reconcile(null)}
            />
          </HStack>
        </>
      ) : team && save.error instanceof APIError && save.error.status === 409 ? (
        <Banner
          status="warning"
          title="Team details not saved"
          description={rejection}
        />
      ) : team && save.isError && isTemporaryFailure(save.error) ? (
        <Banner
          status="warning"
          title="Could not confirm the team update"
          description="It may still complete. Check the saved details before trying again."
        />
      ) : save.isError ? (
        <Text as="p" role="alert">
          {rejection}
        </Text>
      ) : null}
      <HStack gap={3} wrap="wrap" align="center">
        <Button
          label={save.isPending ? "Saving…" : team ? "Save team" : "Create team"}
          size={size}
          variant="primary"
          type="submit"
          isDisabled={!canSave}
        />
      </HStack>
    </Form>
  );
}
