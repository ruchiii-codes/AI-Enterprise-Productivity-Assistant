/**
 * Markdown that is wider than the screen.
 *
 * BUG-16 was reported as tables overflowing, and fixing the table left the
 * prose under it still cut off at the right edge: paragraphs and bullets that
 * neither wrapped nor scrolled.
 *
 * Both symptoms came from one structural fact. `.message-row` is a flex
 * container, so `.message-content` is a flex item, and a flex item's
 * `min-width` defaults to `auto` -- it will not shrink below its content's
 * intrinsic minimum width. One long unbreakable token inside it (a bare URL,
 * a hostname in inline code, a long identifier) raised that minimum above the
 * 375px row, and `.chat-messages { overflow-x: hidden }` then clipped
 * everything past the edge. There was nothing to scroll, because the box had
 * already decided it was wider than the screen.
 *
 * The table escaped it only because `overflow-x: auto` had made its wrapper
 * its own scroll container, whose min-content contribution is zero. Prose had
 * no such box. That is precisely why the table scrolled correctly while the
 * section beneath it did not.
 *
 * The fix is `min-width: 0` on the flex item so the box narrows, plus
 * `overflow-wrap` so the token breaks once it does. Neither works alone.
 *
 * Two kinds of test here, because neither kind alone would have caught this:
 *
 *   The CSS contract. jsdom has no layout engine -- it cannot report that an
 *   element is 600px wide inside a 327px column, and it does not apply
 *   stylesheets at all. So the declarations are asserted by reading
 *   chat.css. That is a weaker test than a real browser, and it is honest
 *   about what it covers: that the rules exist, not that they render. It
 *   catches the regression that actually happens here -- a later edit
 *   dropping one of the two halves, which looks harmless in isolation.
 *
 *   The DOM shape. That prose renders as prose rather than being swept into
 *   the table's scroll container, and that code blocks and tables keep the
 *   scrolling they are supposed to have.
 */

import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import MessageList from "./MessageList";

/**
 * The stylesheet's text.
 *
 * Read from disk rather than imported. Vitest sets `css: false` by default
 * and stubs CSS imports to an empty string -- including `?raw` -- so an
 * import here would silently assert against nothing and pass. A path built
 * from `import.meta.url` is no good either: under Vite that is not a file://
 * URL. So: resolved from the working directory, which npm scripts and CI
 * both set to `frontend`, with the repo root accepted as well so the file
 * can be found when the suite is run from one level up.
 */
const CSS_SOURCE = (() => {
  // Reached through globalThis because the ESLint config declares browser
  // globals for src/, so a bare `process` is an undefined identifier there.
  const workingDirectory = globalThis.process.cwd();

  const candidates = [
    resolve(workingDirectory, "src/styles/chat.css"),
    resolve(workingDirectory, "frontend/src/styles/chat.css"),
  ];

  const found = candidates.find((candidate) => existsSync(candidate));

  if (!found) {
    throw new Error(
      `Could not find chat.css from ${workingDirectory}. Tried:\n` +
        candidates.join("\n")
    );
  }

  return readFileSync(found, "utf8");
})();

/**
 * Every rule in the stylesheet, as {selector, declarations, media}.
 *
 * A real CSS parser would be the right tool and is not worth a dependency for
 * this. The scanner tracks brace depth so that rules nested in an @media
 * block are recorded with the query they sit under -- which matters, because
 * "this rule exists" and "this rule exists only below 760px" are different
 * claims and the tests below assert the difference.
 */
function parseRules(source) {
  const withoutComments = source.replace(/\/\*[\s\S]*?\*\//g, "");
  const rules = [];

  let buffer = "";
  let media = null;
  let depth = 0;

  for (let index = 0; index < withoutComments.length; index += 1) {
    const character = withoutComments[index];

    if (character === "{") {
      const prelude = buffer.trim();
      buffer = "";
      depth += 1;

      if (prelude.startsWith("@")) {
        media = prelude;
        continue;
      }

      // Collect the declarations up to the matching close.
      let body = "";
      let bodyDepth = 1;

      index += 1;

      for (; index < withoutComments.length; index += 1) {
        const inner = withoutComments[index];

        if (inner === "{") bodyDepth += 1;

        if (inner === "}") {
          bodyDepth -= 1;

          if (bodyDepth === 0) break;
        }

        body += inner;
      }

      depth -= 1;

      for (const selector of prelude.split(",")) {
        rules.push({
          selector: selector.trim().replace(/\s+/g, " "),
          declarations: body,
          media,
        });
      }

      continue;
    }

    if (character === "}") {
      depth -= 1;
      buffer = "";

      if (depth === 0) {
        media = null;
      }

      continue;
    }

    buffer += character;
  }

  return rules;
}

const RULES = parseRules(CSS_SOURCE);

/** The declarations for a selector, from every rule that targets it. */
function declarationsFor(selector) {
  const matching = RULES.filter((rule) => rule.selector === selector);

  if (matching.length === 0) {
    throw new Error(
      `chat.css has no rule for "${selector}". The selector was renamed or ` +
        `removed; update this test deliberately rather than loosening it.`
    );
  }

  return matching.map((rule) => rule.declarations).join("\n");
}

/** Whether a selector is declared with a property set to a value. */
function declares(selector, property, value) {
  const pattern = new RegExp(
    `(^|;|\\n)\\s*${property}\\s*:\\s*${value}\\s*(;|$)`,
    "m"
  );

  return pattern.test(declarationsFor(selector));
}

function mediaQueriesFor(selector) {
  return RULES.filter((rule) => rule.selector === selector).map(
    (rule) => rule.media
  );
}

// ========================================== the two halves of the fix

describe("prose overflow: the flex item can narrow", () => {
  it("lets .message-content shrink below its content's intrinsic width", () => {
    // Without this the box never narrows and no wrap rule can take effect.
    expect(declares(".message-content", "min-width", "0")).toBe(true);
  });

  it("keeps the desktop column width", () => {
    expect(declares(".message-content", "max-width", "680px")).toBe(true);
  });

  it("applies the shrink at every width, not only on mobile", () => {
    // A 700px-wide URL overflows a 680px desktop column too. Scoping this to
    // the mobile breakpoint would fix the reported screen and leave the same
    // bug on the one it was reported from.
    expect(mediaQueriesFor(".message-content")).toContain(null);
  });
});

describe("prose overflow: long tokens break", () => {
  it("wraps markdown prose", () => {
    expect(
      declares(".message-markdown", "overflow-wrap", "break-word")
    ).toBe(true);
  });

  it("breaks inline code anywhere", () => {
    // A hostname or settings key in backticks: the token that was cutting
    // off the Example section.
    expect(declares(".message-markdown code", "overflow-wrap", "anywhere")).toBe(
      true
    );
  });

  it("breaks link text anywhere", () => {
    // remark-gfm autolinks bare URLs, so the link text is often the URL.
    expect(declares(".message-markdown a", "overflow-wrap", "anywhere")).toBe(
      true
    );
  });

  it("applies the wrap at every width, not only on mobile", () => {
    expect(mediaQueriesFor(".message-markdown")).toContain(null);
  });

  it("does not give prose a horizontal scrollbar", () => {
    // Prose wraps; it does not scroll. A scrollbar under a paragraph is a
    // sign the wrap rule stopped working.
    expect(declarationsFor(".message-markdown")).not.toMatch(/overflow-x/);
  });
});

// ============================================ what must keep scrolling

describe("code blocks still scroll rather than wrap", () => {
  it("keeps overflow-x on pre", () => {
    expect(declares(".message-markdown pre", "overflow-x", "auto")).toBe(true);
  });

  it("undoes the wrap rules inside a fenced block", () => {
    // A break inserted into a line of code changes what the line says.
    expect(
      declares(".message-markdown pre code", "overflow-wrap", "normal")
    ).toBe(true);
  });
});

describe("table scrolling is unaffected", () => {
  it("keeps the wrapper a scroll container", () => {
    expect(declares(".message-table-scroll", "overflow-x", "auto")).toBe(true);
  });

  it("keeps the table sized to its content", () => {
    expect(declares(".message-markdown table", "width", "max-content")).toBe(
      true
    );
    expect(declares(".message-markdown table", "min-width", "100%")).toBe(true);
  });

  it("still relies on the ancestor clipping, which is why a local scroll box is needed", () => {
    expect(declares(".chat-messages", "overflow-x", "hidden")).toBe(true);
  });
});

describe("citation chips", () => {
  it("breaks a long filename", () => {
    // Same clipping, same cause: a chip is a flex item holding one
    // unbreakable token.
    expect(declares(".message-source", "overflow-wrap", "anywhere")).toBe(true);
    expect(declares(".message-source", "min-width", "0")).toBe(true);
  });
});

// ==================================================== rendered output

describe("long content renders as the right kind of element", () => {
  const LONG_URL =
    "https://workmind-api.ap-south-1.elasticbeanstalk.com/documents/search?conversation_id=1234567890&query=retrieval";

  function renderAnswer(content) {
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

  it("keeps a paragraph a paragraph", () => {
    const { container } = renderAnswer(`See ${LONG_URL} for the details.`);

    expect(container.querySelector("p")).not.toBeNull();
    expect(container.querySelector(".message-table-scroll")).toBeNull();
  });

  it("keeps bullets a list", () => {
    const { container } = renderAnswer(
      [
        "### Example",
        "",
        `- Endpoint: \`${LONG_URL}\``,
        "- A second point that runs on long enough to need wrapping on a narrow screen",
        "- Third",
      ].join("\n")
    );

    expect(container.querySelectorAll("li")).toHaveLength(3);
    expect(container.querySelector("h3")).not.toBeNull();
    expect(container.querySelector(".message-table-scroll")).toBeNull();
  });

  it("renders a long inline code span as code", () => {
    const { container } = renderAnswer(
      "Set `DATABASE_URL=postgresql://workmind:password@workmind-db.ap-south-1.rds.amazonaws.com:5432/workmind` first."
    );

    const code = container.querySelector("code");

    expect(code).not.toBeNull();
    expect(code.closest("pre")).toBeNull();
  });

  it("renders a fenced block inside pre", () => {
    const { container } = renderAnswer("```\nnpm run build\n```");

    expect(container.querySelector("pre code")).not.toBeNull();
  });

  it("renders prose and a table together, each in its own box", () => {
    // The reported layout: a table, then an Example section under it.
    const { container } = renderAnswer(
      [
        "| Project | Stack |",
        "| --- | --- |",
        "| WorkMind | FastAPI |",
        "",
        "### Example",
        "",
        `Call \`${LONG_URL}\` to retrieve them.`,
        "",
        "- One",
        "- Two",
      ].join("\n")
    );

    const wrappers = container.querySelectorAll(".message-table-scroll");

    expect(wrappers).toHaveLength(1);
    expect(wrappers[0].querySelector("table")).not.toBeNull();

    // The Example section is a sibling of the table's scroll box, not inside
    // it -- prose must not inherit the table's horizontal scrolling.
    const heading = screen.getByText("Example");

    expect(heading.closest(".message-table-scroll")).toBeNull();
    expect(container.querySelectorAll("li")).toHaveLength(2);
  });
});
