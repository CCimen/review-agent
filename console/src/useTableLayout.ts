import { useCallback, useState } from "react";

// A collapsible rail changes the space available without a window resize.
export function useTableLayout(minWidth: number) {
  const [compact, setCompact] = useState(false);
  const ref = useCallback(
    (element: HTMLDivElement | null) => {
      if (!element) return;
      const observer = new ResizeObserver(([entry]) => {
        if (entry) setCompact(entry.contentRect.width < minWidth);
      });
      observer.observe(element);
      return () => observer.disconnect();
    },
    [minWidth],
  );
  return { ref, compact };
}
