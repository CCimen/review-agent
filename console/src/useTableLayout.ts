import { useCallback, useState } from "react";

// A collapsible rail changes the space available without a window resize.
export function useTableLayout(minWidth: number) {
  const [compact, setCompact] = useState(false);
  const [textScale, setTextScale] = useState(1);
  const ref = useCallback(
    (element: HTMLDivElement | null) => {
      if (!element) return;
      const observer = new ResizeObserver(([entry]) => {
        if (!entry) return;
        // Tables have pixel tracks, but their labels grow with the root font.
        const font = parseFloat(
          getComputedStyle(document.documentElement).fontSize,
        );
        const scale = Math.max(1, font / 16);
        setTextScale(scale);
        setCompact(entry.contentRect.width < minWidth * scale);
      });
      observer.observe(element);
      return () => observer.disconnect();
    },
    [minWidth],
  );
  return { ref, compact, textScale };
}
