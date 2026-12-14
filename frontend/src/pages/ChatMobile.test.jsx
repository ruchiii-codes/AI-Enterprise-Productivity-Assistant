/**
 * The chat page on a 375px screen, and the scroll position on any screen.
 *
 * Three failures from the tenth round of production testing.
 *
 * BUG-14. `.chat-sidebar` was `display: none` below 760px and nothing
 * replaced it -- no menu button, no drawer, no gesture. Every conversation,
 * the new chat button and the workspace link were unreachable on a phone held
 * upright.
 *
 * BUG-16. A wide Markdown table ran off the right of the viewport and could
 * not be scrolled back: it cannot shrink below the width its cells need, and
 * `.chat-messages` sets `overflow-x: hidden`, so the overflowing part was
 * clipped rather than scrollable. Both reported symptoms, one cause.
 *
 * BUG-17. Nothing ever scrolled the transcript, so a reload left the reader
 * at scrollTop 0 -- the first message -- and they scrolled down through the
 * whole history to find what they came back for.
 *
 * jsdom has no layout engine: it cannot tell us a table is 600px wide inside
 * a 343px column. What it can tell us is the structure that makes scrolling
 * possible -- that the table has a scroll container of its own rather than
 * relying on an ancestor that refuses to scroll -- and that is what these
 * assert. The CSS that container carries is asserted in chat.css by reading
 * it, not here.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";

import Chat from "./Chat";
import MessageList from "../components/chat/MessageList";
import { AuthProvider } from "../context/AuthContext";
import { setToken } from "../api/client";
import { MOBILE_BREAKPOINT } from "../hooks/useMobileSidebar";

const CONVERSATIONS = [
  { id: 1, title: "Hybrid search", message_count: 2, is_pinned: false, pinned_at: null },
];

const MESSAGES = [
  { role: "user", content: "What is hybrid search?" },
  { role: "assistant", content: "It combines semantic and keyword retrieval." },
];

/**
 * Install a matchMedia that answers for a given viewport width.
 *
 * jsdom does not implement it at all, which is why the hook guards for its
 * absence -- without this stub every test would look like a desktop.
 */
function setViewportWidth(width) {
  const listeners = new Set();

  window.matchMedia = vi.fn().mockImplementation((query) => {
    const limit = Number(/max-width:\s*(\d+)px/.exec(query)?.[1] ?? 0);

    return {
      matches: width <= limit,
      media: query,
      addEventListener: (_, handler) => listeners.add(handler),
      removeEventListener: (_, handler) => listeners.delete(handler),
      addListener: (handler) => listeners.add(handler),
      removeListener: (handler) => listeners.delete(handler),
      dispatchEvent: () => false,
    };
  });

  return listeners;
}

function mockApi() {
  globalThis.fetch.mockImplementation(async (url, options = {}) => {
    const method = options.method || "GET";
    const path = String(url).replace("http://localhost:8000", "");

    const body = (() => {
      if (path.startsWith("/conversations/")) return CONVERSATIONS;
      if (path.startsWith("/messages/")) return MESSAGES;
      if (path.startsWith("/documents/")) return [];
      if (path.startsWith("/auth/me")) {
        return { id: 1, username: "alex", email: "a@example.com" };
      }
      if (method === "POST" && path.startsWith("/conversations")) {
        return { id: 3, title: "New Conversation", message_count: 0 };
      }
      return {};
    })();

    return {
      ok: true,
      status: 200,
      json: async () => body,
      text: async () => JSON.stringify(body),
    };
  });
}

function renderChat() {
  return render(
    <MemoryRouter initialEntries={["/chat"]}>
      <AuthProvider>
        <Chat />
      </AuthProvider>
    </MemoryRouter>
  );
}

/** A touch at (x, y), in the shape the handlers read. */
function touchAt(x, y = 300) {
  return { clientX: x, clientY: y };
}

function swipe(from, to, { y = 300, endY } = {}) {
  act(() => {
    document.dispatchEvent(
      Object.assign(new Event("touchstart"), { touches: [touchAt(from, y)] })
    );
    document.dispatchEvent(
      Object.assign(new Event("touchend"), {
        changedTouches: [touchAt(to, endY ?? y)],
      })
    );
  });
}

// ====================================================== BUG-14: the drawer

describe("mobile sidebar at 375px", () => {
  beforeEach(() => {
    setViewportWidth(375);
    setToken("test-token");
    mockApi();
  });

  it("shows a menu button", async () => {
    renderChat();

    expect(await screen.findByTestId("sidebar-toggle")).toBeInTheDocument();
  });

  it("labels the button for a screen reader", async () => {
    renderChat();

    expect(
      await screen.findByRole("button", { name: /open conversations/i })
    ).toBeInTheDocument();
  });

  it("starts closed", async () => {
    renderChat();

    const sidebar = await screen.findByTestId("chat-sidebar");

    expect(sidebar).not.toHaveClass("chat-sidebar-open");
    expect(screen.queryByTestId("sidebar-backdrop")).not.toBeInTheDocument();
  });

  it("opens when the menu button is pressed", async () => {
    renderChat();

    await userEvent.click(await screen.findByTestId("sidebar-toggle"));

    expect(screen.getByTestId("chat-sidebar")).toHaveClass(
      "chat-sidebar-open"
    );
  });

  it("reports its state through aria-expanded", async () => {
    renderChat();

    const toggle = await screen.findByTestId("sidebar-toggle");

    expect(toggle).toHaveAttribute("aria-expanded", "false");

    await userEvent.click(toggle);

    expect(screen.getByTestId("sidebar-toggle")).toHaveAttribute(
      "aria-expanded",
      "true"
    );
  });

  it("closes again on a second press", async () => {
    renderChat();

    const toggle = await screen.findByTestId("sidebar-toggle");

    await userEvent.click(toggle);
    await userEvent.click(screen.getByTestId("sidebar-toggle"));

    expect(screen.getByTestId("chat-sidebar")).not.toHaveClass(
      "chat-sidebar-open"
    );
  });

  it("closes when the backdrop is tapped", async () => {
    renderChat();

    await userEvent.click(await screen.findByTestId("sidebar-toggle"));
    await userEvent.click(screen.getByTestId("sidebar-backdrop"));

    expect(screen.getByTestId("chat-sidebar")).not.toHaveClass(
      "chat-sidebar-open"
    );
  });

  it("closes on Escape", async () => {
    renderChat();

    await userEvent.click(await screen.findByTestId("sidebar-toggle"));
    await userEvent.keyboard("{Escape}");

    expect(screen.getByTestId("chat-sidebar")).not.toHaveClass(
      "chat-sidebar-open"
    );
  });

  it("reaches the conversation list once open", async () => {
    renderChat();

    await userEvent.click(await screen.findByTestId("sidebar-toggle"));

    // The thing that was unreachable.
    expect(screen.getByText("Hybrid search")).toBeInTheDocument();
  });

  it("closes after a conversation is chosen", async () => {
    renderChat();

    await userEvent.click(await screen.findByTestId("sidebar-toggle"));
    await userEvent.click(screen.getByText("Hybrid search"));

    await waitFor(() => {
      expect(screen.getByTestId("chat-sidebar")).not.toHaveClass(
        "chat-sidebar-open"
      );
    });
  });
});

// ================================================== BUG-14: the gestures

describe("mobile sidebar gestures at 375px", () => {
  beforeEach(() => {
    setViewportWidth(375);
    setToken("test-token");
    mockApi();
  });

  it("opens on a rightward swipe from the left edge", async () => {
    renderChat();

    await screen.findByTestId("chat-sidebar");

    swipe(8, 140);

    expect(screen.getByTestId("chat-sidebar")).toHaveClass(
      "chat-sidebar-open"
    );
  });

  it("ignores a rightward swipe that starts away from the edge", async () => {
    renderChat();

    await screen.findByTestId("chat-sidebar");

    // Mid-screen: this is someone scrolling a wide table sideways.
    swipe(200, 330);

    expect(screen.getByTestId("chat-sidebar")).not.toHaveClass(
      "chat-sidebar-open"
    );
  });

  it("ignores a short drag from the edge", async () => {
    renderChat();

    await screen.findByTestId("chat-sidebar");

    swipe(5, 25);

    expect(screen.getByTestId("chat-sidebar")).not.toHaveClass(
      "chat-sidebar-open"
    );
  });

  it("ignores a mostly vertical drag from the edge", async () => {
    renderChat();

    await screen.findByTestId("chat-sidebar");

    // Scrolling the transcript with a thumb near the edge.
    swipe(6, 80, { y: 500, endY: 120 });

    expect(screen.getByTestId("chat-sidebar")).not.toHaveClass(
      "chat-sidebar-open"
    );
  });

  it("closes on a leftward swipe", async () => {
    renderChat();

    await userEvent.click(await screen.findByTestId("sidebar-toggle"));

    expect(screen.getByTestId("chat-sidebar")).toHaveClass(
      "chat-sidebar-open"
    );

    swipe(300, 100);

    expect(screen.getByTestId("chat-sidebar")).not.toHaveClass(
      "chat-sidebar-open"
    );
  });
});

// ============================================ BUG-14: desktop unaffected

describe("desktop sidebar at 1280px", () => {
  beforeEach(() => {
    setViewportWidth(1280);
    setToken("test-token");
    mockApi();
  });

  it("shows the conversation list without opening anything", async () => {
    renderChat();

    expect(await screen.findByText("Hybrid search")).toBeInTheDocument();
  });

  it("never puts the sidebar in its drawer state", async () => {
    renderChat();

    expect(await screen.findByTestId("chat-sidebar")).not.toHaveClass(
      "chat-sidebar-open"
    );
  });

  it("renders no backdrop over the layout", async () => {
    renderChat();

    await screen.findByTestId("chat-sidebar");

    expect(screen.queryByTestId("sidebar-backdrop")).not.toBeInTheDocument();
  });

  it("does not open on a swipe", async () => {
    renderChat();

    await screen.findByTestId("chat-sidebar");

    swipe(8, 200);

    expect(screen.getByTestId("chat-sidebar")).not.toHaveClass(
      "chat-sidebar-open"
    );
  });

  it("agrees with the stylesheet about the breakpoint", () => {
    expect(MOBILE_BREAKPOINT).toBe(760);
  });
});

// ================================================ BUG-16: table overflow

describe("markdown tables", () => {
  const TABLE = [
    "| Project | Stack | Status | Owner | Updated |",
    "| --- | --- | --- | --- | --- |",
    "| WorkMind | FastAPI, pgvector | live | Alex | December |",
  ].join("\n");

  function renderTranscript(content) {
    return render(
      <MessageList
        documents={[]}
        messages={[{ role: "assistant", content }]}
        error=""
        loadingConversation={false}
        sending={false}
        onSuggestionSelect={() => {}}
      />
    );
  }

  it("wraps a table in a scroll container", () => {
    const { container } = renderTranscript(TABLE);

    const table = container.querySelector("table");

    expect(table).not.toBeNull();
    expect(table.parentElement).toHaveClass("message-table-scroll");
  });

  it("still renders the table itself", () => {
    renderTranscript(TABLE);

    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getByText("pgvector", { exact: false })).toBeInTheDocument();
  });

  it("keeps every row and column", () => {
    const { container } = renderTranscript(TABLE);

    expect(container.querySelectorAll("thead th")).toHaveLength(5);
    expect(container.querySelectorAll("tbody tr")).toHaveLength(1);
  });

  it("wraps each table when an answer holds several", () => {
    const { container } = renderTranscript(`${TABLE}\n\nAnd:\n\n${TABLE}`);

    expect(container.querySelectorAll(".message-table-scroll")).toHaveLength(
      2
    );
    expect(container.querySelectorAll("table")).toHaveLength(2);
  });

  it("leaves other markdown alone", () => {
    const { container } = renderTranscript(
      "## Heading\n\n- one\n- two\n\n`code`\n\n```\nfenced\n```"
    );

    expect(container.querySelector("h2")).not.toBeNull();
    expect(container.querySelectorAll("li")).toHaveLength(2);
    expect(container.querySelector("pre")).not.toBeNull();
    expect(container.querySelector(".message-table-scroll")).toBeNull();
  });

  it("adds no wrapper to an answer with no table", () => {
    const { container } = renderTranscript("Just a sentence.");

    expect(container.querySelector(".message-table-scroll")).toBeNull();
  });
});

// ============================================ BUG-17: scroll to the latest

describe("scroll position", () => {
  /**
   * jsdom reports every element as zero-height, so scrollHeight has to be
   * stood in for. The assertion is that the component assigns scrollTop from
   * it -- which is what was missing entirely.
   */
  function transcriptWith(messages, { loading = false } = {}) {
    const result = render(
      <MessageList
        documents={[]}
        messages={messages}
        error=""
        loadingConversation={loading}
        sending={false}
        onSuggestionSelect={() => {}}
      />
    );

    return result;
  }

  function stubScrollHeight(element, height) {
    Object.defineProperty(element, "scrollHeight", {
      configurable: true,
      value: height,
    });
  }

  it("scrolls to the end once a conversation has loaded", async () => {
    // Rendered loading first, so the effect runs on the transition the way a
    // real refresh does.
    const { rerender } = render(
      <MessageList
        documents={[]}
        messages={[]}
        error=""
        loadingConversation={true}
        sending={false}
        onSuggestionSelect={() => {}}
      />
    );

    const container = screen.getByTestId("chat-messages");
    stubScrollHeight(container, 8400);

    rerender(
      <MessageList
        documents={[]}
        messages={MESSAGES}
        error=""
        loadingConversation={false}
        sending={false}
        onSuggestionSelect={() => {}}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId("chat-messages").scrollTop).toBe(8400);
    });
  });

  it("reaches the end of a long conversation, not the first screen of it", async () => {
    const long = Array.from({ length: 200 }, (_, index) => ({
      role: index % 2 === 0 ? "user" : "assistant",
      content: `Message number ${index}`,
    }));

    const { rerender } = render(
      <MessageList
        documents={[]}
        messages={[]}
        error=""
        loadingConversation={true}
        sending={false}
        onSuggestionSelect={() => {}}
      />
    );

    const container = screen.getByTestId("chat-messages");
    stubScrollHeight(container, 96000);

    rerender(
      <MessageList
        documents={[]}
        messages={long}
        error=""
        loadingConversation={false}
        sending={false}
        onSuggestionSelect={() => {}}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId("chat-messages").scrollTop).toBe(96000);
    });
  });

  it("does not scroll while the conversation is still loading", () => {
    transcriptWith([], { loading: true });

    const container = screen.getByTestId("chat-messages");
    stubScrollHeight(container, 5000);

    expect(container.scrollTop).toBe(0);
  });

  it("follows a new message in an open conversation", async () => {
    const { rerender } = transcriptWith(MESSAGES);

    const container = screen.getByTestId("chat-messages");
    stubScrollHeight(container, 1200);

    rerender(
      <MessageList
        documents={[]}
        messages={[...MESSAGES, { role: "user", content: "And then?" }]}
        error=""
        loadingConversation={false}
        sending={false}
        onSuggestionSelect={() => {}}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId("chat-messages").scrollTop).toBe(1200);
    });
  });

  it("exposes the transcript container it scrolls", () => {
    transcriptWith(MESSAGES);

    expect(screen.getByTestId("chat-messages")).toHaveClass("chat-messages");
  });
});
