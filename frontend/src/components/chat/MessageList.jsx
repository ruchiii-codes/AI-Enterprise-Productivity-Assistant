/**
 * The message transcript: uploaded document chips, error banner, empty state
 * and the rendered conversation.
 *
 * Presentational. onSuggestionSelect fills the composer from the empty-state
 * prompt chips.
 */
import { useEffect, useLayoutEffect, useRef } from "react";
import ReactMarkdown from "react-markdown";
// Tables are a GitHub extension, not part of CommonMark, so react-markdown
// renders them as literal pipe characters without this plugin. It also
// enables strikethrough, task lists and bare-URL autolinking. The table
// styling in styles/chat.css was already written for this.
import remarkGfm from "remark-gfm";

/**
 * Markdown component overrides.
 *
 * A table is wrapped in its own scroll container. Declared outside the
 * component so the object identity is stable -- a fresh object every render
 * makes react-markdown rebuild the whole tree on each keystroke.
 *
 * A wrapper rather than `overflow-x` on the table itself: an element cannot
 * scroll its own overflow and still be laid out by its parent's width, and
 * `.chat-messages` sets `overflow-x: hidden`, which was clipping the
 * overflowing table so there was nothing left to scroll. That is why the
 * table ran off the screen AND could not be scrolled back.
 */
const MARKDOWN_COMPONENTS = {
  table: ({ children, ...props }) => (
    <div className="message-table-scroll">
      <table {...props}>{children}</table>
    </div>
  ),
};

export function MessageList({
  documents,
  messages,
  error,
  loadingConversation,
  sending,
  onSuggestionSelect,
}) {
  // The extracted markup calls setMessage for the suggestion chips.
  const setMessage = onSuggestionSelect;

  const scrollRef = useRef(null);

  // Nothing ever scrolled this container, so a reload left the reader at
  // scrollTop 0 -- the first message of the conversation -- and they had to
  // scroll down through the whole history to find the answer they came back
  // for.
  //
  // useLayoutEffect, not useEffect: this runs before the browser paints, so
  // the transcript appears already at the bottom rather than appearing at the
  // top and visibly jumping. Assigning scrollTop directly rather than
  // scrollIntoView({behavior: "smooth"}) for the same reason -- a smooth
  // scroll through a long conversation is a long animation the reader has to
  // sit through.
  useLayoutEffect(() => {
    const container = scrollRef.current;

    if (!container || loadingConversation) {
      return;
    }

    container.scrollTop = container.scrollHeight;
  }, [messages, loadingConversation, sending]);

  // Images and fonts settle after the first paint and change the height, so a
  // long conversation can finish laying out below where it was just scrolled
  // to. One correction on the next frame covers it.
  useEffect(() => {
    const container = scrollRef.current;

    if (!container || loadingConversation) {
      return;
    }

    const frame = requestAnimationFrame(() => {
      container.scrollTop = container.scrollHeight;
    });

    return () => cancelAnimationFrame(frame);
  }, [loadingConversation, messages.length]);

  return (
    <div className="chat-messages" ref={scrollRef} data-testid="chat-messages">
          
          {documents.length > 0 && (
            <div className="uploaded-documents">
              {documents.map((document) => (
                <div
                  key={document.id}
                  className="uploaded-document"
                >
                  <span className="uploaded-document-icon">📄</span>
          
                  <div className="uploaded-document-info">
                    <span className="uploaded-document-name">
                      {document.filename}
                    </span>
          
                    <span className="uploaded-document-meta">
                      {document.page_count} pages
                    </span>
                  </div>
                </div>
              ))}
            </div>
          )}
          
            {loadingConversation && (
              <div className="chat-loading">
                <span className="chat-loading-icon">✦</span>
            
                <span>Preparing your workspace</span>
            
                <span className="loading-dots">
                  <i />
                  <i />
                  <i />
                </span>
              </div>
            )}

          {error && (
            <div className="chat-error">
              {error}
            </div>
          )}

          {messages.length === 0 ? (

            <div className="chat-empty">

              <div className="chat-empty-icon">
                ✦
              </div>

              <span className="chat-empty-kicker">
                WORKMIND AI
              </span>

              <h1>
                What can I help
                <br />
                <span>you accomplish?</span>
              </h1>

              <p>
                Ask questions about your knowledge, analyze
                information, or let WorkMind help with a task.
              </p>

              <div className="chat-suggestions">

                <button
                  onClick={() =>
                    setMessage("Explain my RAG architecture")
                  }
                >
                  Explain my RAG architecture
                </button>

                <button
                  onClick={() =>
                    setMessage("Summarize my recent documents")
                  }
                >
                  Summarize my recent documents
                </button>

                <button
                  onClick={() =>
                    setMessage("What should I work on today?")
                  }
                >
                  What should I work on today?
                </button>

              </div>

            </div>

          ) : (

            <div className="message-list">

              {messages.map((item, index) => (

                <div
                  key={index}
                  className={`message-row ${item.role}`}
                >

                  {item.role === "assistant" && (
                    <div className="message-avatar">
                      ✦
                    </div>
                  )}

                  <div className="message-content">

                    <span className="message-role">
                      {item.role === "user"
                        ? "You"
                        : "WorkMind"}
                    </span>

                    <div className="message-markdown">
                      <ReactMarkdown
                        remarkPlugins={[remarkGfm]}
                        components={MARKDOWN_COMPONENTS}
                      >
                        {item.content}
                      </ReactMarkdown>
                    </div>

                    {item.role === "assistant" && item.sources?.length > 0 && (
                      <div className="message-sources">
                        <div className="message-sources-title">
                          Sources
                        </div>
                    
                        <div className="message-sources-list">
                          {[
                            ...new Map(
                              item.sources.map((source) => [
                                source.filename || source.file_name,
                                source,
                              ])
                            ).values(),
                          ].map((source, sourceIndex) => (
                            <div
                              className="message-source"
                              key={source.filename || source.file_name || sourceIndex}
                            >
                              {source.filename || source.file_name || `Source ${sourceIndex + 1}`}
                            </div>
                          ))}
                        </div>
                      </div>
                    )}
                    
                  </div>

                  {item.role === "user" && (
                    <div className="message-user-avatar">
                      R
                    </div>
                  )}

                </div>

              ))}

              {sending && (
                <div className="message-row assistant">
                  <div className="message-avatar">
                    ✦
                  </div>
            
                  <div className="message-content">
                    <span className="message-role">
                      WorkMind
                    </span>
            
                    <div className="workmind-thinking">
                      <span>WorkMind is thinking</span>
                      <span className="thinking-dots">
                        <i />
                        <i />
                        <i />
                      </span>
                    </div>
                  </div>
                </div>
              )}

            </div>
          )}

    </div>
  );
}

export default MessageList;
