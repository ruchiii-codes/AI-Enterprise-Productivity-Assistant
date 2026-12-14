import { useCallback, useEffect, useState } from "react";

/**
 * The mobile navigation drawer: open state, and the swipes that change it.
 *
 * On narrow screens `.chat-sidebar` was `display: none` and nothing replaced
 * it -- no menu button, no drawer, no gesture. Every conversation, the new
 * chat button and the workspace link were unreachable below 760px, which is
 * most phones held upright.
 *
 * The breakpoint matches the one in chat.css. Duplicated deliberately: a
 * media query cannot be read from JavaScript without restating it, and
 * matchMedia is the only way to stop the gesture listeners from running on a
 * desktop where the sidebar is permanently visible.
 */
export const MOBILE_BREAKPOINT = 760;

/** How far in from the left edge a swipe must begin to count as "open". */
const EDGE_ZONE_PX = 32;

/** How far it must travel before it is a swipe rather than a tap or a scroll. */
const SWIPE_DISTANCE_PX = 56;

/** Beyond this much vertical movement it is a scroll, not a swipe. */
const VERTICAL_TOLERANCE_PX = 48;

export function useMobileSidebar() {
  const [isOpen, setIsOpen] = useState(false);
  const [isMobile, setIsMobile] = useState(() => matchesMobile());

  const open = useCallback(() => setIsOpen(true), []);
  const close = useCallback(() => setIsOpen(false), []);
  const toggle = useCallback(() => setIsOpen((previous) => !previous), []);

  // Track the breakpoint so a rotation or a resized window does not leave the
  // drawer open over a layout that no longer has one.
  useEffect(() => {
    if (typeof window === "undefined" || !window.matchMedia) {
      return;
    }

    const query = window.matchMedia(`(max-width: ${MOBILE_BREAKPOINT}px)`);

    const handleChange = (event) => {
      setIsMobile(event.matches);

      if (!event.matches) {
        setIsOpen(false);
      }
    };

    // No setIsMobile here: the useState initializer above already read
    // matchMedia at mount, so setting it again would be a second render for
    // the same value. Everything after mount arrives through the listener.

    // addListener is the pre-2021 Safari spelling; still worth having, since
    // this is the code path that exists for phones.
    if (query.addEventListener) {
      query.addEventListener("change", handleChange);

      return () => query.removeEventListener("change", handleChange);
    }

    query.addListener(handleChange);

    return () => query.removeListener(handleChange);
  }, []);

  // Escape closes it, the same as the backdrop.
  useEffect(() => {
    if (!isOpen) {
      return;
    }

    const handleKeyDown = (event) => {
      if (event.key === "Escape") {
        setIsOpen(false);
      }
    };

    window.addEventListener("keydown", handleKeyDown);

    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [isOpen]);

  // The gestures. Bound to the document rather than to the drawer, because a
  // drawer that is closed occupies no area to swipe from.
  useEffect(() => {
    if (!isMobile || typeof document === "undefined") {
      return;
    }

    let startX = null;
    let startY = null;

    const handleTouchStart = (event) => {
      const touch = event.touches?.[0];

      if (!touch) {
        return;
      }

      startX = touch.clientX;
      startY = touch.clientY;
    };

    const handleTouchEnd = (event) => {
      if (startX === null) {
        return;
      }

      const touch = event.changedTouches?.[0];

      if (!touch) {
        startX = null;
        return;
      }

      const deltaX = touch.clientX - startX;
      const deltaY = Math.abs(touch.clientY - startY);

      startX = null;
      startY = null;

      // A diagonal drag is someone scrolling the transcript, not reaching for
      // the menu. Checked before distance, so a long vertical scroll with a
      // little sideways drift never opens the drawer.
      if (deltaY > VERTICAL_TOLERANCE_PX) {
        return;
      }

      if (Math.abs(deltaX) < SWIPE_DISTANCE_PX) {
        return;
      }

      if (deltaX > 0) {
        // Rightward. Only from the left edge, so that swiping right in the
        // middle of the screen -- over a scrollable table, for instance --
        // does not drag the menu out from under the reader's finger.
        if (touch.clientX - deltaX <= EDGE_ZONE_PX) {
          setIsOpen(true);
        }

        return;
      }

      // Leftward, anywhere, closes it.
      setIsOpen(false);
    };

    document.addEventListener("touchstart", handleTouchStart, {
      passive: true,
    });
    document.addEventListener("touchend", handleTouchEnd, { passive: true });

    return () => {
      document.removeEventListener("touchstart", handleTouchStart);
      document.removeEventListener("touchend", handleTouchEnd);
    };
  }, [isMobile]);

  return { isOpen, isMobile, open, close, toggle };
}

function matchesMobile() {
  if (typeof window === "undefined" || !window.matchMedia) {
    return false;
  }

  return window.matchMedia(`(max-width: ${MOBILE_BREAKPOINT}px)`).matches;
}

export default useMobileSidebar;
