import { type RefObject, createContext } from "react";

// Sign out bypasses the router. A dirty editor can confirm this explicit
// action without intercepting permission changes or session expiry.
export type ConfirmSignOut = (signOut: () => void) => void;

export const SignOutGuard = createContext<RefObject<ConfirmSignOut | null> | null>(
  null,
);
