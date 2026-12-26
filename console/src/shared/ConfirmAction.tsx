import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Text } from "@astryxdesign/core/Text";
import { TextArea } from "@astryxdesign/core/TextArea";
import { type MutationKey, useMutation } from "@tanstack/react-query";
import { useRef, useState, type ReactNode } from "react";
import { APIError, isTemporaryFailure, write } from "../api";
import { Form } from "../ui";

export function ConfirmAction({
  label,
  path,
  body,
  description,
  onConfirmed,
  method = "POST",
  mutationKey,
  danger = false,
  width,
  variant = "secondary",
  size,
  children,
  reasonLabel,
  onOpenChange,
  canConfirm = true,
  conflict,
  onError,
  recovery = "Check the current status before trying again.",
}: {
  label: string;
  path: string;
  body?: Record<string, unknown>;
  description: string;
  onConfirmed: () => Promise<unknown>;
  method?: "POST" | "PUT";
  mutationKey?: MutationKey;
  danger?: boolean;
  /** Set when the trigger shares a column with another button, so the two
   *  take the same width instead of each sizing to its own label. */
  width?: string;
  /** Quiet in a table row, where a filled button per row is louder than the
   *  rows it acts on; the confirmation step keeps its own weight. */
  variant?: "secondary" | "ghost";
  size?: "sm" | "md" | "lg";
  children?: ReactNode;
  /** Ask for a written explanation and record it as the reason, for a
   *  decision someone else reads, instead of the button label. */
  reasonLabel?: string;
  onOpenChange?: (open: boolean) => void;
  canConfirm?: boolean;
  conflict?: string;
  onError?: (error: Error) => void;
  recovery?: string;
}) {
  const trigger = useRef<HTMLButtonElement>(null);
  const [open, setVisible] = useState(false);
  function setOpen(value: boolean) {
    setVisible(value);
    onOpenChange?.(value);
  }
  const [reason, setReason] = useState("");
  const action = useMutation({
    mutationKey,
    // Never replay a confirmation when a connection or session returns.
    networkMode: "always",
    retry: false,
    onError,
    mutationFn: () =>
      write(
        path,
        method,
        { ...body, reason: reasonLabel ? reason.trim() : label },
        AbortSignal.timeout(30_000),
      ),
    onSuccess: () => {
      setOpen(false);
      return onConfirmed();
    },
  });
  const denied =
    action.error instanceof APIError &&
    [401, 403, 404].includes(action.error.status);
  const temporary = action.isError && isTemporaryFailure(action.error);
  const failure = action.error instanceof APIError ? action.error.writeFailure : undefined;
  const disabled =
    action.isPending ||
    !canConfirm ||
    !!conflict ||
    denied ||
    temporary ||
    (!!reasonLabel && !reason.trim());
  const actionSize = size === "lg" ? "lg" : "md";
  return (
    <VStack gap={3}>
      {/* Without a width the stack would stretch the trigger to the whole
          cell, so it is wrapped to size to its label instead. */}
      <HStack gap={3} wrap="wrap" align="center">
        <Button
          ref={trigger}
          label={label}
          variant={variant}
          size={size}
          type="button"
          width={width}
          aria-expanded={open}
          isDisabled={action.isPending}
          onClick={() => {
            setOpen(!open);
            action.reset();
          }}
        />
      </HStack>
      {open ? (
        <Form
          onSubmit={(event) => {
            event.preventDefault();
            if (!disabled) action.mutate();
          }}
        >
          <Text as="p">{description}</Text>
          {!denied && children}
          {reasonLabel ? (
            <TextArea
              label={reasonLabel}
              isRequired={true}
              maxLength={500}
              rows={3}
              value={reason}
              onChange={(value) => setReason(value.slice(0, 500))}
            />
          ) : null}

          {temporary ? (
            <Banner
              status="warning"
              title={failure?.detail ?? "Could not confirm the action."}
              description={failure?.notStarted
                ? "This attempt did not start. An earlier attempt may still complete. Check the current status before retrying."
                : `It may still complete. ${recovery}`}
            />
          ) : conflict && !denied && !action.isPending ? (
            <Banner
              status="warning"
              title={conflict}
              description="Cancel this confirmation to see which actions are available now."
            />
          ) : action.isError ? (
            <Text as="p" role="alert">
              {action.error.message}
            </Text>
          ) : null}
          <HStack gap={3} wrap="wrap" vAlign="center">
            <Button
              size={actionSize}
              label={action.isPending ? "Saving…" : label}
              variant={danger ? "destructive" : "primary"}
              type="submit"
              isDisabled={disabled}
            />
            <Button
              size={actionSize}
              label={temporary ? "Close" : "Cancel"}
              variant="secondary"
              type="button"
              isDisabled={action.isPending}
              onClick={() => {
                setOpen(false);
                trigger.current?.focus();
              }}
            />
          </HStack>
        </Form>
      ) : null}
    </VStack>
  );
}
